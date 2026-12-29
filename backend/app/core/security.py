from datetime import datetime, timedelta, timezone
from typing import NamedTuple, Optional
import hashlib
import html
import logging
import re
import secrets
import time

import bcrypt
from fastapi import Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordBearer
import jwt
from jwt.exceptions import InvalidTokenError as JWTError
from sqlalchemy import exists
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.models.user import RevokedSession, User

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)

# Positive caches for revoked tokens. The database is authoritative across workers.
_redis_client = None
_redis_next_retry: float = 0.0
_REDIS_RETRY_BACKOFF_SECONDS = 30.0


def _connect_redis():
    global _redis_client, _redis_next_retry
    try:
        import redis
        _r = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_connect_timeout=1, socket_timeout=1)
        _r.ping()
        _redis_client = _r
    except Exception:
        _redis_client = None
        _redis_next_retry = time.monotonic() + _REDIS_RETRY_BACKOFF_SECONDS
    return _redis_client


def _get_redis_client():
    if _redis_client is not None:
        return _redis_client
    if time.monotonic() >= _redis_next_retry:
        return _connect_redis()
    return None


_connect_redis()

_local_revoked_tokens: dict[str, float] = {}
_last_token_prune: float = 0.0
MAX_REVOKED_TOKENS_SIZE = 50000
_security_logger = logging.getLogger("productxchange.security")


def _token_blacklist_id(token: str) -> str:
    """Derives an irreversible SHA-256 digest so raw JWTs are never stored in Redis or memory."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


ALLOWED_OAUTH_AVATAR_HOSTS = {
    "lh3.googleusercontent.com",
    "lh4.googleusercontent.com",
    "lh5.googleusercontent.com",
    "lh6.googleusercontent.com",
    "avatars.githubusercontent.com",
}


def is_safe_image_url(url: str) -> bool:
    """Allows only local /uploads/ filenames or the configured Supabase Storage project & bucket public URLs."""
    if not url or not isinstance(url, str) or len(url) > 512:
        return False
    u = url.strip()
    if "\n" in u or "\r" in u or "\x00" in u or "\\" in u:
        return False
    if u.startswith("/uploads/"):
        filename = u[len("/uploads/"):]
        return bool(re.match(r"^[a-zA-Z0-9_-]+\.(jpg|jpeg|png|webp)$", filename))
    if u.startswith("https://"):
        from urllib.parse import urlparse
        parsed = urlparse(u)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            return False
        hostname = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if ".." in path.split("/"):
            return False
        configured_host = (urlparse(settings.SUPABASE_URL).hostname or "").lower() if settings.SUPABASE_URL else ""
        # Pin strictly to the configured Supabase project host (never allow arbitrary third-party *.supabase.co tenants)
        if not configured_host or hostname != configured_host:
            return False
        bucket = (settings.SUPABASE_BUCKET or "products").strip("/")
        expected_prefix = f"/storage/v1/object/public/{bucket}/"
        if path.startswith(expected_prefix):
            object_key = path[len(expected_prefix):]
            return bool(re.match(r"^[a-zA-Z0-9/_-]+\.(jpg|jpeg|png|webp)$", object_key))
    return False


def is_safe_oauth_avatar_url(url: Optional[str]) -> bool:
    """Validate OAuth-provided avatar URLs against configured image storage or trusted IdP photo hosts."""
    if not url or not isinstance(url, str) or len(url) > 512:
        return False
    u = url.strip()
    if "\n" in u or "\r" in u or "\x00" in u or "\\" in u:
        return False
    if is_safe_image_url(u):
        return True
    if u.startswith("https://"):
        from urllib.parse import urlparse
        parsed = urlparse(u)
        if parsed.username or parsed.password:
            return False
        hostname = (parsed.hostname or "").lower()
        if hostname in ALLOWED_OAUTH_AVATAR_HOSTS and parsed.path and ".." not in parsed.path.split("/"):
            return True
    return False


def _prune_expired_revoked_tokens(now: float):
    """Periodically purge expired revoked tokens from in-memory blacklist with hard memory caps."""
    global _last_token_prune
    if now - _last_token_prune < 60.0 and len(_local_revoked_tokens) < 5000:
        return
    _last_token_prune = now
    expired = [t for t, exp in _local_revoked_tokens.items() if now > exp]
    for t in expired:
        _local_revoked_tokens.pop(t, None)

    # Hard ceiling defense against token flooding attacks
    if len(_local_revoked_tokens) > MAX_REVOKED_TOKENS_SIZE:
        excess = len(_local_revoked_tokens) - int(MAX_REVOKED_TOKENS_SIZE * 0.8)
        # Evict earliest expiring tokens
        oldest_tokens = sorted(_local_revoked_tokens.items(), key=lambda item: item[1])[:excess]
        for t, _ in oldest_tokens:
            _local_revoked_tokens.pop(t, None)


class SessionIdentity(NamedTuple):
    user_id: int
    version: int
    jti: str
    expires_at: int


def revoke_token(token: str, db: Session):
    """Persist logout before reporting success, even if Redis is unavailable."""
    try:
        identity = _signed_identity(token)
    except HTTPException:
        # Always allow clearing an invalid or expired cookie.
        return

    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert

    now = int(time.time())
    db.query(RevokedSession).filter(RevokedSession.expires_at <= now).delete(synchronize_session=False)
    statement = insert(RevokedSession).values(jti=identity.jti, expires_at=identity.expires_at)
    db.execute(statement.on_conflict_do_nothing(index_elements=["jti"]))
    db.commit()

    token_id = _token_blacklist_id(token)
    _prune_expired_revoked_tokens(now)
    _local_revoked_tokens[token_id] = identity.expires_at
    redis_client = _get_redis_client()
    if redis_client:
        try:
            redis_client.setex(f"blacklist:{token_id}", max(1, identity.expires_at - now), "1")
        except Exception as exc:
            _security_logger.warning("Redis revocation cache write failed: %s", type(exc).__name__)


def _cached_revocation(token: str) -> bool:
    token_id = _token_blacklist_id(token)
    now = time.time()
    _prune_expired_revoked_tokens(now)
    if _local_revoked_tokens.get(token_id, 0) > now:
        return True
    redis_client = _get_redis_client()
    if redis_client:
        try:
            return bool(redis_client.get(f"blacklist:{token_id}"))
        except Exception as exc:
            _security_logger.warning("Redis revocation cache read failed: %s", type(exc).__name__)
    return False


def sanitize_text(text: Optional[str]) -> Optional[str]:
    """Sanitize user input to prevent stored XSS attacks."""
    if text is None:
        return None
    cleaned = text.replace("\x00", "").strip()
    return html.escape(cleaned)


def _password_bytes(password: str) -> bytes:
    encoded = password.encode("utf-8")
    if len(encoded) > 72:
        raise ValueError("Password must not exceed 72 UTF-8 bytes")
    return encoded


def validate_password_strength(password: str) -> str:
    """Validate password length and basic character diversity."""
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters long")
    _password_bytes(password)
    if not any(c.isalpha() for c in password):
        raise ValueError("Password must contain at least one letter")
    if not any(c.isdigit() for c in password):
        raise ValueError("Password must contain at least one digit")
    return password


def hash_password(password: str) -> str:
    pwd_bytes = _password_bytes(password)
    return bcrypt.hashpw(pwd_bytes, bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(_password_bytes(plain), hashed.encode("utf-8"))
    except Exception:
        return False


def create_access_token(subject: str, expires_delta: Optional[timedelta] = None, session_version: int = 0) -> str:
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    payload = {"sub": subject, "exp": expire, "jti": secrets.token_hex(16), "sv": session_version}
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def _signed_identity(token: str) -> SessionIdentity:
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM],
                             options={"require": ["sub", "exp", "jti"]})
        if payload.get("purpose") or not payload["jti"] or type(payload.get("sv", 0)) is not int:
            raise JWTError("Invalid token payload")
        return SessionIdentity(int(payload["sub"]), payload.get("sv", 0), payload["jti"], int(payload["exp"]))
    except (JWTError, ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


def decode_session(token: str) -> SessionIdentity:
    identity = _signed_identity(token)
    if _cached_revocation(token):
        raise HTTPException(status_code=401, detail="Token has been revoked or logged out")
    return identity


def session_user_query(db: Session, identity: SessionIdentity):
    """Check durable revocation and account state in the same user lookup."""
    if identity.expires_at <= time.time():
        raise HTTPException(status_code=401, detail="Session expired")
    return db.query(User).filter(
        User.id == identity.user_id,
        User.session_version == identity.version,
        ~exists().where(RevokedSession.jti == identity.jti),
    )


def _extract_token(request: Request, header_token: Optional[str]) -> Optional[str]:
    if header_token:
        return header_token
    cookie_token = request.cookies.get("access_token")
    if cookie_token:
        if cookie_token.startswith("Bearer "):
            return cookie_token[7:]
        return cookie_token
    return None



def get_current_user(
    request: Request,
    token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db)
) -> User:
    raw_token = _extract_token(request, token)
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    identity = decode_session(raw_token)
    user = session_user_query(db, identity).first()
    if user is None:
        raise HTTPException(status_code=401, detail="Session revoked or user not found")
    request.state.session_identity = identity
    if user.is_blocked_flag:
        raise HTTPException(status_code=403, detail="User account is suspended")
    return user


def get_optional_current_user(
    request: Request,
    token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db)
) -> Optional[User]:
    raw_token = _extract_token(request, token)
    if not raw_token:
        return None
    try:
        user = session_user_query(db, decode_session(raw_token)).first()
        if user and not user.is_blocked_flag:
            return user
    except Exception:
        return None
    return None


def get_current_admin(user: User = Depends(get_current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return user
