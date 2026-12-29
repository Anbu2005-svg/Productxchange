import base64
import hashlib
import json
import logging
import os
import uuid
import secrets
import time
from datetime import datetime, timezone, timedelta
from typing import Optional
from urllib.parse import quote, urlparse
import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Response, status, Request, UploadFile, File
from pydantic import BaseModel, Field, ConfigDict, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy import and_, func, or_
from geoalchemy2.functions import ST_MakePoint, ST_SetSRID
import jwt
from jwt.exceptions import InvalidTokenError as JWTError

from app.core.database import get_db
from app.core.config import settings
from app.core.media import strip_image_metadata, validate_image_bytes
from app.core.public_cache import invalidate_public_catalog_cache
from app.core.security import (
    hash_password, verify_password, create_access_token, get_current_user,
    get_optional_current_user, revoke_token, _extract_token, _signed_identity, oauth2_scheme,
    SessionIdentity, sanitize_text, is_safe_oauth_avatar_url,
)
from app.core.rate_limit import rate_limit_dependency, check_rate_limit, get_client_ip

from app.models.user import RevokedSession, User
from app.schemas.auth import (
    EmailLinkRequest, EmailOTPRequest, RegisterRequest, LoginRequest,
    SupabaseTokenRequest, TokenResponse, OTPVerifyRequest, LocationUpdateRequest,
)
from app.schemas.user import UserOut, UserUpdate
from app.services.email_service import (
    is_email_configured, send_email_verification_otp, send_password_reset_email,
)

ALLOWED_AVATAR_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_AVATAR_MIMES = {"image/jpeg", "image/png", "image/webp"}
MAX_AVATAR_SIZE = 3 * 1024 * 1024  # 3 MB


class ForgotPasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str


class ResetPasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str
    new_password: str = Field(..., min_length=8, max_length=72)

    @field_validator("new_password")
    @classmethod
    def check_password_complexity(cls, v: str) -> str:
        from app.core.security import validate_password_strength
        return validate_password_strength(v)


class SupabaseResetPasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    supabase_access_token: str = Field(..., min_length=20, max_length=4096)
    new_password: str = Field(..., min_length=8, max_length=72)

    @field_validator("new_password")
    @classmethod
    def check_password_complexity(cls, v: str) -> str:
        from app.core.security import validate_password_strength
        return validate_password_strength(v)


class LogoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    push_endpoint: Optional[str] = Field(default=None, max_length=1024)


SUPABASE_RECOVERY_MAX_AGE_SECONDS = 1800  # 30 minutes


def is_sms_configured() -> bool:
    """Return True only when an actual SMS delivery gateway is integrated and configured."""
    return False


def _assert_supabase_recovery_token(access_token: str, sb_user: dict) -> int:
    """Require a fresh Supabase recovery-authenticated JWT (amr includes method='recovery')."""
    parts = (access_token or "").split(".")
    if len(parts) != 3:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A fresh password recovery link is required to reset your password.",
        )
    try:
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
        if not isinstance(claims, dict):
            raise ValueError("Invalid JWT payload")
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A fresh password recovery link is required to reset your password.",
        ) from exc

    expected_sub = sb_user.get("id")
    if expected_sub and claims.get("sub") != expected_sub:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Recovery token subject mismatch.",
        )

    now = time.time()
    raw_exp = claims.get("exp")
    if isinstance(raw_exp, (int, float)) and raw_exp <= now:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Password recovery link has expired.",
        )

    amr = claims.get("amr")
    has_fresh_recovery = False
    if isinstance(amr, list):
        for entry in amr:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("method", "")).lower() != "recovery":
                continue
            ts = entry.get("timestamp")
            if isinstance(ts, (int, float)) and (now - SUPABASE_RECOVERY_MAX_AGE_SECONDS) <= ts <= (now + 60):
                has_fresh_recovery = True
                break

    if not has_fresh_recovery:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A fresh password recovery link is required to reset your password.",
        )

    return int(raw_exp) if isinstance(raw_exp, (int, float)) else int(now) + 3600


router = APIRouter(prefix="/auth", tags=["auth"])
logger = logging.getLogger("productxchange.auth")

# Precompute dummy bcrypt hash once at startup so unknown-email login avoids extra hashing cost per request
_DUMMY_PASSWORD_HASH = hash_password("dummy-constant-time-pad")

_EXT_TO_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

# Redis connection with lazy reconnect backoff and safe fallback to in-memory store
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


def _mark_redis_unavailable():
    global _redis_client, _redis_next_retry
    _redis_client = None
    _redis_next_retry = time.monotonic() + _REDIS_RETRY_BACKOFF_SECONDS


_connect_redis()

# Local fallback store for development: {phone: {"otp": str, "expires_at": float, "attempts": int, "window_start": float}}
_local_otp_store: dict[str, dict] = {}
_local_otp_failures: dict[str, dict] = {}  # {phone: {"count": int, "first_at": float}}
_local_login_attempts: dict[str, dict] = {}
_local_otp_cooldowns: dict[str, float] = {}  # {phone: last_request_timestamp}
_local_ws_tickets: dict[str, dict] = {}  # {ticket: {"user_id": int, "sv": int, "expires_at": float}}
_last_auth_cleanup: float = 0.0
MAX_AUTH_STORE_SIZE = 20000
WS_TICKET_TTL_SECONDS = 30


def _prune_auth_in_memory_stores(now: float):
    """Enforces bounded heap memory across in-memory auth caches under 5M user traffic."""
    global _last_auth_cleanup
    if (
        now - _last_auth_cleanup < 30.0
        and len(_local_login_attempts) < 5000
        and len(_local_otp_store) < 5000
        and len(_local_otp_cooldowns) < 5000
    ):
        return
    _last_auth_cleanup = now

    # 1. Prune expired login attempts
    stale_logins = [
        k for k, v in _local_login_attempts.items()
        if now > v.get("lockout_until", 0) and (now - v.get("first_failure", 0) > 1800)
    ]
    for k in stale_logins:
        _local_login_attempts.pop(k, None)
    if len(_local_login_attempts) > MAX_AUTH_STORE_SIZE:
        for k in list(_local_login_attempts.keys())[:len(_local_login_attempts) - MAX_AUTH_STORE_SIZE]:
            _local_login_attempts.pop(k, None)

    # 2. Prune expired OTP entries
    stale_otps = [
        k for k, v in _local_otp_store.items()
        if now > v.get("expires_at", 0) and (now - v.get("window_start", 0) > 1800)
    ]
    for k in stale_otps:
        _local_otp_store.pop(k, None)
    if len(_local_otp_store) > MAX_AUTH_STORE_SIZE:
        for k in list(_local_otp_store.keys())[:len(_local_otp_store) - MAX_AUTH_STORE_SIZE]:
            _local_otp_store.pop(k, None)

    # 3. Prune OTP cooldowns older than 5 minutes
    stale_cooldowns = [k for k, t in _local_otp_cooldowns.items() if now - t > 300]
    for k in stale_cooldowns:
        _local_otp_cooldowns.pop(k, None)
    if len(_local_otp_cooldowns) > MAX_AUTH_STORE_SIZE:
        for k in list(_local_otp_cooldowns.keys())[:len(_local_otp_cooldowns) - MAX_AUTH_STORE_SIZE]:
            _local_otp_cooldowns.pop(k, None)

    # 4. Prune OTP failure records older than 15 minutes
    stale_failures = [k for k, v in _local_otp_failures.items() if now - v.get("first_at", 0) > 900]
    for k in stale_failures:
        _local_otp_failures.pop(k, None)
    if len(_local_otp_failures) > MAX_AUTH_STORE_SIZE:
        for k in list(_local_otp_failures.keys())[:len(_local_otp_failures) - MAX_AUTH_STORE_SIZE]:
            _local_otp_failures.pop(k, None)

    # 5. Prune expired WebSocket tickets
    stale_tickets = [k for k, v in _local_ws_tickets.items() if now > v.get("expires_at", 0)]
    for k in stale_tickets:
        _local_ws_tickets.pop(k, None)
    if len(_local_ws_tickets) > MAX_AUTH_STORE_SIZE:
        for k in list(_local_ws_tickets.keys())[:len(_local_ws_tickets) - MAX_AUTH_STORE_SIZE]:
            _local_ws_tickets.pop(k, None)


def _read_bounded_upload(file_obj, max_size: int, chunk_size: int = 65536) -> bytes:
    """Streams file upload in bounded chunks to prevent heap exhaustion attacks."""
    chunks = []
    total = 0
    while True:
        chunk = file_obj.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_size:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded file exceeds maximum allowed limit of {max_size // (1024 * 1024)} MB.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _normalize_phone(phone: Optional[str]) -> Optional[str]:
    """Canonicalize phone numbers by stripping non-digits, whitespace, leading zeros, and +91/91 country prefix."""
    if not phone:
        return None
    digits = "".join(c for c in phone if c.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def _cookie_samesite() -> str:
    val = (settings.AUTH_COOKIE_SAMESITE or "lax").strip().lower()
    return val if val in {"lax", "strict", "none"} else "lax"


def _set_auth_cookie(response: Response, token: str):
    is_prod = settings.is_prod_env
    samesite = _cookie_samesite()
    # SameSite=None requires Secure=True in browsers; first-party /api proxy uses SameSite=Lax
    secure = is_prod or samesite == "none"
    response.set_cookie(
        key="access_token",
        value=token,
        httponly=True,
        samesite=samesite,
        secure=secure,
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )


def _clear_auth_cookie(response: Response):
    is_prod = settings.is_prod_env
    samesite = _cookie_samesite()
    secure = is_prod or samesite == "none"
    response.delete_cookie(
        key="access_token",
        path="/",
        samesite=samesite,
        secure=secure,
    )


def _check_otp_cooldown(phone: str):
    """Enforce 60-second cooldown between OTP requests to prevent brute-force cycling."""
    now = time.time()
    _prune_auth_in_memory_stores(now)
    redis_client = _get_redis_client()
    if redis_client:
        try:
            cooldown_key = f"otp_cooldown:{phone}"
            last_req = redis_client.get(cooldown_key)
            if last_req and now - float(last_req) < 60:
                wait = int(60 - (now - float(last_req)))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Please wait {wait} seconds before requesting another OTP.",
                )
            redis_client.setex(cooldown_key, 60, str(now))
            return
        except HTTPException:
            raise
        except Exception as exc:
            logger.debug("Redis OTP cooldown fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    last_req = _local_otp_cooldowns.get(phone, 0)
    if now - last_req < 60:
        wait = int(60 - (now - last_req))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Please wait {wait} seconds before requesting another OTP.",
        )
    _local_otp_cooldowns[phone] = now


def _check_rate_limit(phone: str):
    now = time.time()
    _prune_auth_in_memory_stores(now)
    redis_client = _get_redis_client()
    if redis_client:
        try:
            rate_key = f"otp_rate:{phone}"
            requests = redis_client.incr(rate_key)
            if requests == 1:
                redis_client.expire(rate_key, 600)  # 10 minute window
            if requests > 5:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many OTP requests for this phone number. Please wait a few minutes.",
                )
            return
        except HTTPException:
            raise
        except Exception as exc:
            logger.debug("Redis OTP rate-limit fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    entry = _local_otp_store.setdefault(phone, {})
    window_start = entry.get("window_start", 0)
    attempts = entry.get("attempts", 0)
    if now - window_start < 600:
        if attempts >= 5:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many OTP requests for this phone number. Please wait a few minutes.",
            )
        entry["attempts"] = attempts + 1
    else:
        entry["window_start"] = now
        entry["attempts"] = 1


def _login_attempt_key(email: str, client_ip: str = "unknown") -> str:
    return f"{email.strip().lower()}|{client_ip}"


def _check_login_rate_limit(email: str, client_ip: str = "unknown"):
    now = time.time()
    _prune_auth_in_memory_stores(now)
    key = _login_attempt_key(email, client_ip)
    redis_client = _get_redis_client()
    if redis_client:
        try:
            ttl = redis_client.ttl(f"login_lock:{key}")
            if ttl and ttl > 0:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Too many failed login attempts. Account temporarily locked. Please try again in {int(ttl)} seconds.",
                )
            return
        except HTTPException:
            raise
        except Exception as exc:
            logger.debug("Redis login lock check fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    entry = _local_login_attempts.get(key)
    if entry:
        lockout_until = entry.get("lockout_until", 0)
        if now < lockout_until:
            wait_seconds = int(lockout_until - now)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many failed login attempts. Account temporarily locked. Please try again in {wait_seconds} seconds.",
            )


def _record_login_failure(email: str, client_ip: str = "unknown"):
    now = time.time()
    _prune_auth_in_memory_stores(now)
    key = _login_attempt_key(email, client_ip)
    redis_client = _get_redis_client()
    if redis_client:
        try:
            fail_key = f"login_fail:{key}"
            count = redis_client.incr(fail_key)
            if count == 1:
                redis_client.expire(fail_key, 300)
            if count >= 5:
                redis_client.setex(f"login_lock:{key}", 300, "1")
            return
        except Exception as exc:
            logger.debug("Redis login failure record fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    entry = _local_login_attempts.setdefault(key, {"failures": 0, "first_failure": now, "lockout_until": 0})
    if now - entry.get("first_failure", 0) > 300:
        entry["failures"] = 1
        entry["first_failure"] = now
    else:
        entry["failures"] = entry.get("failures", 0) + 1

    if entry["failures"] >= 5:
        entry["lockout_until"] = now + 300  # 5-minute lockout


def _record_login_success(email: str, client_ip: str = "unknown"):
    key = _login_attempt_key(email, client_ip)
    redis_client = _get_redis_client()
    if redis_client:
        try:
            redis_client.delete(f"login_fail:{key}", f"login_lock:{key}")
        except Exception as exc:
            logger.debug("Redis login success clear fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    _local_login_attempts.pop(key, None)


def _get_otp_failures(otp_key: str, now: float) -> dict:
    redis_client = _get_redis_client()
    if redis_client:
        try:
            raw = redis_client.get(f"otp_fail:{otp_key}")
            return json.loads(raw) if raw else {"count": 0, "first_at": now}
        except Exception as exc:
            logger.debug("Redis OTP failures read fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    return _local_otp_failures.get(otp_key, {"count": 0, "first_at": now})


def _set_otp_failures(otp_key: str, entry: dict):
    redis_client = _get_redis_client()
    if redis_client:
        try:
            redis_client.setex(f"otp_fail:{otp_key}", 900, json.dumps(entry))
            return
        except Exception as exc:
            logger.debug("Redis OTP failures write fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    _local_otp_failures[otp_key] = entry


def _clear_otp_failures(otp_key: str):
    redis_client = _get_redis_client()
    if redis_client:
        try:
            redis_client.delete(f"otp_fail:{otp_key}")
        except Exception as exc:
            logger.debug("Redis OTP failures clear fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    _local_otp_failures.pop(otp_key, None)


def consume_ws_ticket(ticket: str) -> Optional[SessionIdentity]:
    """Preserve the originating session and its expiry through the WS handshake."""
    if not ticket or len(ticket) > 128:
        return None
    entry = None
    redis_client = _get_redis_client()
    if redis_client:
        try:
            key = f"ws_ticket:{ticket}"
            pipe = redis_client.pipeline()
            pipe.get(key)
            pipe.delete(key)
            raw, _ = pipe.execute()
            if raw:
                entry = json.loads(raw)
        except Exception as exc:
            logger.debug("Redis WS ticket consume fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    if entry is None:
        entry = _local_ws_tickets.pop(ticket, None)
    if not entry or time.time() >= entry.get("expires_at", 0) or not entry.get("identity"):
        return None
    return SessionIdentity(**entry["identity"])


def _store_otp(phone: str, otp: str):
    now = time.time()
    _prune_auth_in_memory_stores(now)
    redis_client = _get_redis_client()
    if redis_client:
        try:
            redis_client.setex(f"otp:{phone}", 300, otp)  # 5 min TTL
            return
        except Exception as exc:
            logger.debug("Redis OTP store fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    entry = _local_otp_store.setdefault(phone, {})
    entry["otp"] = otp
    entry["expires_at"] = now + 300


def _get_stored_otp(phone: str) -> Optional[str]:
    redis_client = _get_redis_client()
    if redis_client:
        try:
            return redis_client.get(f"otp:{phone}")
        except Exception as exc:
            logger.debug("Redis OTP read fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    entry = _local_otp_store.get(phone)
    if not entry:
        return None
    if time.time() > entry.get("expires_at", 0):
        _local_otp_store.pop(phone, None)
        return None
    return entry.get("otp")


def _delete_stored_otp(phone: str):
    redis_client = _get_redis_client()
    if redis_client:
        try:
            redis_client.delete(f"otp:{phone}")
            return
        except Exception as exc:
            logger.debug("Redis OTP delete fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    if phone in _local_otp_store:
        _local_otp_store[phone].pop("otp", None)
        _local_otp_store[phone].pop("expires_at", None)


def _mask_email(email: str) -> str:
    if not email or "@" not in email:
        return ""
    name, domain = email.split("@", 1)
    if len(name) <= 2:
        masked_name = name[0] + "*"
    else:
        masked_name = name[0] + "*" * (len(name) - 2) + name[-1]
    return f"{masked_name}@{domain}"


def _get_safe_redirect_url(redirect_to: Optional[str], fallback_path: str) -> str:
    default_origin = settings.CORS_ORIGINS[0] if settings.CORS_ORIGINS else "http://localhost:3000"
    fallback = f"{default_origin.rstrip('/')}{fallback_path}"
    if not redirect_to:
        return fallback
    try:
        parsed = urlparse(redirect_to)
        candidate_origin = f"{parsed.scheme}://{parsed.netloc}"
        allowed_origins = {o.rstrip("/") for o in settings.CORS_ORIGINS}
        if settings.is_dev_env:
            allowed_origins.update({"http://localhost:3000", "http://127.0.0.1:3000"})
        if candidate_origin.rstrip("/") in allowed_origins:
            return redirect_to
    except Exception as exc:
        logger.debug("Invalid redirect_to ignored: %s", type(exc).__name__)
    return fallback


def _verify_supabase_user_token(access_token: str) -> dict:
    auth_key = settings.supabase_auth_key
    if not (settings.SUPABASE_URL and auth_key):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase Auth is not configured on the server.",
        )
    url = f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/user"
    try:
        resp = httpx.get(
            url,
            headers={
                "apikey": auth_key,
                "Authorization": f"Bearer {access_token}",
            },
            timeout=10,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not reach Supabase Auth service.",
        ) from exc
    if resp.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired verification token.",
        )
    data = resp.json()
    if not data.get("email"):
        raise HTTPException(status_code=400, detail="Verified email missing from Supabase response.")
    if ("email_confirmed_at" in data or "confirmed_at" in data) and not (data.get("email_confirmed_at") or data.get("confirmed_at")):
        raise HTTPException(status_code=403, detail="Please confirm your email address before signing in.")
    meta = data.get("user_metadata") or {}
    if meta.get("email_verified") is False:
        raise HTTPException(status_code=403, detail="Please confirm your email address before signing in.")
    return data


@router.post("/register/send-link")
def send_register_verification_link(payload: EmailLinkRequest, db: Session = Depends(get_db)):
    clean_email = payload.email.strip().lower()
    generic_msg = "If this email is eligible, a verification link has been sent."

    # Run cooldown, rate limit, and configuration checks uniformly BEFORE checking user existence
    # so registered vs. unregistered emails never diverge via status codes or early-return timing.
    otp_key = f"email_link:{clean_email}"
    _check_otp_cooldown(otp_key)
    _check_rate_limit(otp_key)

    auth_key = settings.supabase_auth_key
    if not (settings.SUPABASE_URL and auth_key):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase Auth is not configured on the server.",
        )

    existing = db.query(User).filter(func.lower(User.email) == clean_email).first()
    if existing:
        return {"message": generic_msg}

    safe_redirect = _get_safe_redirect_url(payload.redirect_to, "/register")
    otp_url = f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/otp?redirect_to={quote(safe_redirect, safe='')}"
    try:
        resp = httpx.post(
            otp_url,
            headers={"apikey": auth_key, "Content-Type": "application/json"},
            json={
                "email": clean_email,
                "create_user": True,
                "email_redirect_to": safe_redirect,
            },
            timeout=10,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not reach Supabase email service.",
        ) from exc

    if resp.status_code == 429:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Email rate limit reached (Supabase free tier allows 2 emails/hour). Please wait or use Google Sign-In.",
        )
    if resp.status_code >= 400:
        detail = "Could not send verification link."
        try:
            err = resp.json()
            msg = err.get("msg") or err.get("error_description") or err.get("message") or ""
            # Avoid revealing whether an email already exists in Supabase Auth
            if "already" in msg.lower() or "registered" in msg.lower() or "exists" in msg.lower():
                return {"message": generic_msg}
            if msg:
                detail = msg
        except Exception as exc:
            logger.debug("Failed to parse Supabase error JSON: %s", type(exc).__name__)
        raise HTTPException(status_code=400, detail=detail)

    return {"message": generic_msg}


@router.post("/supabase/verify-email-token")
def verify_supabase_email_token(payload: SupabaseTokenRequest):
    sb_user = _verify_supabase_user_token(payload.supabase_access_token)
    meta = sb_user.get("user_metadata") or {}
    raw_name = meta.get("full_name") or meta.get("name")
    safe_name = sanitize_text(str(raw_name))[:100] if isinstance(raw_name, str) and raw_name.strip() else None
    return {
        "email": sb_user["email"].strip().lower(),
        "full_name": safe_name,
    }


@router.get("/oauth/google/url")
def get_google_oauth_url(redirect_to: Optional[str] = None):
    if not settings.SUPABASE_URL:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase Auth is not configured on the server.",
        )
    safe_redirect = _get_safe_redirect_url(redirect_to, "/login")
    base = settings.SUPABASE_URL.rstrip("/")
    return {"url": f"{base}/auth/v1/authorize?provider=google&redirect_to={quote(safe_redirect, safe='')}"}


@router.post("/supabase/oauth-login", response_model=TokenResponse)
def supabase_oauth_login(payload: SupabaseTokenRequest, response: Response, db: Session = Depends(get_db)):
    sb_user = _verify_supabase_user_token(payload.supabase_access_token)
    clean_email = sb_user["email"].strip().lower()
    meta = sb_user.get("user_metadata") or {}
    # user_metadata in Supabase is user-editable; strictly sanitize text and validate avatar URLs
    raw_name = meta.get("full_name") or meta.get("name")
    full_name = sanitize_text(str(raw_name))[:100] if isinstance(raw_name, str) and raw_name.strip() else None
    raw_avatar = meta.get("avatar_url") or meta.get("picture")
    avatar_url = raw_avatar.strip() if isinstance(raw_avatar, str) and is_safe_oauth_avatar_url(raw_avatar) else None

    user = db.query(User).filter(func.lower(User.email) == clean_email).first()
    if user:
        if user.is_blocked_flag:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account is suspended. Please contact administrator.",
            )
        if not user.is_verified:
            # Neutralize pre-authentication account takeover: invalidate any unverified pre-registered password/sessions
            user.password_hash = hash_password(secrets.token_urlsafe(32))
            user.session_version = (user.session_version or 0) + 1
            user.is_verified = True
            user.verification_method = user.verification_method or "google_oauth"
        if not user.full_name and full_name:
            user.full_name = full_name
        if not user.avatar_url and avatar_url:
            user.avatar_url = avatar_url
        db.commit()
    else:
        user = User(
            email=clean_email,
            password_hash=hash_password(secrets.token_urlsafe(32)),
            full_name=full_name,
            avatar_url=avatar_url,
            is_verified=True,
            verification_method="college_email" if clean_email.endswith((".edu", ".ac.in")) else "google_oauth",
        )
        db.add(user)
        try:
            db.commit()
            db.refresh(user)
        except IntegrityError:
            db.rollback()
            user = db.query(User).filter(func.lower(User.email) == clean_email).first()
            if not user or user.is_blocked_flag:
                raise HTTPException(status_code=403, detail="Account is unavailable.")
            if not user.is_verified:
                user.password_hash = hash_password(secrets.token_urlsafe(32))
                user.session_version = (user.session_version or 0) + 1
                user.is_verified = True
                user.verification_method = user.verification_method or "google_oauth"
                db.commit()

    token = create_access_token(subject=str(user.id), session_version=user.session_version)
    _set_auth_cookie(response, token)
    return TokenResponse(access_token=token)


@router.post("/register/send-otp")
def send_register_email_otp(payload: EmailOTPRequest, db: Session = Depends(get_db)):
    clean_email = payload.email.strip().lower()
    generic_msg = "If this email is eligible, a 6-digit verification code has been sent."

    # Run cooldown, rate limit, and service config checks BEFORE looking up the email
    # to eliminate status-code and cooldown-based account-enumeration oracles.
    otp_key = f"email:{clean_email}"
    _check_otp_cooldown(otp_key)
    _check_rate_limit(otp_key)

    if settings.is_prod_env and not is_email_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email verification service is not configured yet. Please contact administrator.",
        )

    existing = db.query(User).filter(func.lower(User.email) == clean_email).first()
    if existing:
        return {"message": generic_msg}

    otp = f"{secrets.randbelow(1000000):06d}"
    _store_otp(otp_key, otp)
    sent = send_email_verification_otp(clean_email, otp)
    if settings.is_prod_env and not sent:
        _delete_stored_otp(otp_key)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not send verification email right now. Please try again later.",
        )

    resp: dict[str, str] = {"message": generic_msg}
    if settings.is_dev_env and not is_email_configured():
        resp["dev_otp"] = otp
    return resp


@router.post("/register", response_model=TokenResponse)
def register(payload: RegisterRequest, response: Response, db: Session = Depends(get_db)):
    clean_email = payload.email.strip().lower()
    existing = db.query(User).filter(func.lower(User.email) == clean_email).first()
    if existing:
        # Constant-time response: hash the password even when rejecting to prevent timing leak
        hash_password(payload.password)
        raise HTTPException(status_code=400, detail="Registration failed. Please try a different email or login.")

    email_verified = False
    verification_method = None
    if payload.supabase_access_token:
        sb_user = _verify_supabase_user_token(payload.supabase_access_token)
        if sb_user["email"].strip().lower() != clean_email:
            raise HTTPException(status_code=400, detail="Verified email does not match registration email.")
        email_verified = True
        verification_method = "college_email" if clean_email.endswith((".edu", ".ac.in")) else "supabase_email"
    elif settings.is_prod_env or payload.email_otp is not None:
        if not payload.email_otp:
            raise HTTPException(status_code=400, detail="Please verify your email via verification link before creating an account.")
        otp_key = f"email:{clean_email}"
        now = time.time()
        failure_entry = _get_otp_failures(otp_key, now)
        if failure_entry.get("count", 0) >= 10:
            _delete_stored_otp(otp_key)
            if now - failure_entry.get("first_at", 0) < 900:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many failed verification attempts. Please try again in 15 minutes.",
                )
            _clear_otp_failures(otp_key)
            failure_entry = {"count": 0, "first_at": now}

        expected = _get_stored_otp(otp_key)
        if expected is None or not secrets.compare_digest(expected, payload.email_otp):
            failure_entry["count"] = failure_entry.get("count", 0) + 1
            failure_entry.setdefault("first_at", now)
            _set_otp_failures(otp_key, failure_entry)
            raise HTTPException(status_code=400, detail="Invalid or expired email verification code.")

        _clear_otp_failures(otp_key)
        _delete_stored_otp(otp_key)
        email_verified = True
        verification_method = "college_email" if clean_email.endswith((".edu", ".ac.in")) else "email_otp"

    clean_phone = _normalize_phone(payload.phone) if payload.phone else None
    if payload.phone and (not clean_phone or len(clean_phone) < 10 or len(clean_phone) > 15):
        raise HTTPException(
            status_code=400,
            detail="Invalid phone number format. Please provide a valid 10-15 digit phone number.",
        )
    if clean_phone:
        existing_phone = db.query(User).filter(User.phone == clean_phone).first()
        if existing_phone:
            raise HTTPException(status_code=400, detail="Registration failed. Please try a different phone or email.")

    user = User(
        email=clean_email,
        password_hash=hash_password(payload.password),
        full_name=payload.full_name,
        phone=clean_phone,
        college=payload.college,
        is_verified=email_verified,
        verification_method=verification_method,
    )
    db.add(user)
    try:
        db.commit()
        db.refresh(user)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Registration failed. Please try a different email or phone.") from exc

    token = create_access_token(subject=str(user.id), session_version=user.session_version)
    _set_auth_cookie(response, token)
    return TokenResponse(access_token=token)


@router.post("/login", response_model=TokenResponse)
def login(request: Request, payload: LoginRequest, response: Response, db: Session = Depends(get_db)):
    from app.core.rate_limit import get_client_ip
    clean_email = payload.email.strip().lower()
    client_ip = get_client_ip(request)
    _check_login_rate_limit(clean_email, client_ip)

    user = db.query(User).filter(func.lower(User.email) == clean_email).first()
    if not user:
        # Constant-time: verify against a precomputed dummy bcrypt hash to avoid timing enumeration and DoS cost
        verify_password(payload.password, _DUMMY_PASSWORD_HASH)
        _record_login_failure(clean_email, client_ip)
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if not verify_password(payload.password, user.password_hash):
        _record_login_failure(clean_email, client_ip)
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if user.is_blocked_flag:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is suspended. Please contact administrator.",
        )

    _record_login_success(clean_email, client_ip)
    token = create_access_token(subject=str(user.id), session_version=user.session_version)
    _set_auth_cookie(response, token)
    return TokenResponse(access_token=token)


@router.post("/ws-ticket")
def issue_ws_ticket(request: Request, user: User = Depends(get_current_user)):
    """Issues a short-lived, single-use ticket for WebSocket auth so JWTs are not placed in URL query strings."""
    now = time.time()
    _prune_auth_in_memory_stores(now)
    ticket = secrets.token_urlsafe(24)
    payload = {"identity": request.state.session_identity._asdict(), "expires_at": now + WS_TICKET_TTL_SECONDS}
    redis_client = _get_redis_client()
    if redis_client:
        try:
            redis_client.setex(f"ws_ticket:{ticket}", WS_TICKET_TTL_SECONDS, json.dumps(payload))
            return {"ticket": ticket, "expires_in": WS_TICKET_TTL_SECONDS}
        except Exception as exc:
            logger.debug("Redis WS ticket store fallback: %s", type(exc).__name__)
            _mark_redis_unavailable()
    _local_ws_tickets[ticket] = payload
    return {"ticket": ticket, "expires_in": WS_TICKET_TTL_SECONDS}


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    payload: Optional[LogoutRequest] = Body(default=None),
    token: Optional[str] = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
):
    raw_token = _extract_token(request, token)
    if raw_token:
        identity = None
        try:
            identity = _signed_identity(raw_token)
        except HTTPException:
            identity = None
        revoke_token(raw_token, db)
        if identity is not None:
            from app.routers.notifications import remove_user_push_subscriptions
            push_endpoint = payload.push_endpoint.strip() if (payload and payload.push_endpoint) else None
            remove_user_push_subscriptions(db, identity.user_id, endpoint=push_endpoint)
            db.commit()
    _clear_auth_cookie(response)
    return {"message": "Logged out successfully"}


@router.post("/otp/request")
def request_otp(
    phone: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Request OTP for phone verification. Requires authentication to prevent abuse."""
    clean_phone = _normalize_phone(phone) or ""
    if len(clean_phone) < 10 or len(clean_phone) > 15:
        raise HTTPException(
            status_code=400,
            detail="Invalid phone number format. Please provide a valid 10-15 digit phone number.",
        )

    # Check if this phone is already bound to a different user
    existing_user = db.query(User).filter(User.phone == clean_phone, User.id != user.id).first()
    if existing_user:
        raise HTTPException(
            status_code=400,
            detail="This phone number is already associated with another account.",
        )

    # Canonicalize phone number for rate-limiting, storage, and binding
    _check_otp_cooldown(clean_phone)  # 60-second cooldown between requests
    _check_rate_limit(clean_phone)    # 5 requests per 10-minute window

    if settings.is_prod_env and not is_sms_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SMS phone verification is not configured on this server. Please verify using your college email.",
        )

    # Cryptographically secure 6-digit OTP
    otp = f"{secrets.randbelow(1000000):06d}"
    _store_otp(clean_phone, otp)
    # Do NOT reset failure counter on re-request (prevents brute-force cycling)
    # Keep local verification usable without writing phone numbers or OTPs to logs.
    if settings.is_dev_env:
        return {"message": "OTP sent", "dev_otp": otp}
    return {"message": "OTP sent"}


@router.post("/otp/verify")
def verify_otp(request: Request, payload: OTPVerifyRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    client_ip = get_client_ip(request)
    allowed, retry_after = check_rate_limit(f"otp_verify:{user.id}:{client_ip}", 15, 300)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many verification attempts. Please wait {retry_after} seconds.",
        )
    clean_phone = _normalize_phone(payload.phone) or ""
    now = time.time()
    failure_entry = _get_otp_failures(clean_phone, now)
    total_failures = failure_entry.get("count", 0)

    # Global failure cap: 10 total attempts per phone across all OTP generations (15-min window)
    if total_failures >= 10:
        _delete_stored_otp(clean_phone)
        if now - failure_entry.get("first_at", 0) < 900:  # 15-minute lockout
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed verification attempts. This phone is temporarily locked. Please try again in 15 minutes.",
            )
        # Window expired — reset
        _clear_otp_failures(clean_phone)
        failure_entry = {"count": 0, "first_at": now}

    expected = _get_stored_otp(clean_phone)
    if expected is None or not secrets.compare_digest(expected, payload.otp):
        failure_entry["count"] = failure_entry.get("count", 0) + 1
        failure_entry.setdefault("first_at", now)
        _set_otp_failures(clean_phone, failure_entry)
        raise HTTPException(status_code=400, detail="Invalid or expired OTP")

    # Verify ownership: only the requesting user can bind this phone
    existing_user = db.query(User).filter(User.phone == clean_phone, User.id != user.id).first()
    if existing_user:
        raise HTTPException(
            status_code=400,
            detail="This phone number is already associated with another account.",
        )

    _clear_otp_failures(clean_phone)
    user.phone = clean_phone
    user.is_verified = True
    user.verification_method = "phone_otp"
    db.commit()
    _delete_stored_otp(clean_phone)
    return {"message": "Phone verified successfully"}


@router.patch("/me/location", response_model=UserOut)
def update_location(payload: LocationUpdateRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    user.latitude = payload.latitude
    user.longitude = payload.longitude
    user.location_radius_pref_km = payload.location_radius_pref_km or user.location_radius_pref_km
    user.location = ST_SetSRID(ST_MakePoint(payload.longitude, payload.latitude), 4326)
    db.commit()
    db.refresh(user)
    return user


def _validate_image_bytes(data: bytes, ext: str) -> bool:
    return validate_image_bytes(data, ext)


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return user


@router.patch("/me", response_model=UserOut)
def update_profile(payload: UserUpdate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    college_changed = False
    if payload.full_name is not None:
        user.full_name = payload.full_name.strip() or None
    if payload.college is not None:
        new_college = payload.college.strip() or None
        college_changed = new_college != user.college
        user.college = new_college
    if payload.upi_id is not None:
        user.upi_id = payload.upi_id or None
    # Security: Phone numbers CANNOT be updated via PATCH /auth/me.
    # All phone updates and bindings must go through /auth/otp/request and /auth/otp/verify.
    db.commit()
    if college_changed:
        invalidate_public_catalog_cache()
    db.refresh(user)
    return user


@router.post("/me/avatar")
def upload_avatar(file: UploadFile = File(...), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    # Rate limit: max 10 avatar uploads per minute per user to prevent storage flood/DoS
    allowed, retry_after = check_rate_limit(f"avatar_upload:{user.id}", 10, 60)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many avatar upload attempts. Please wait {retry_after} seconds.",
        )

    filename = file.filename or "avatar.jpg"
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_AVATAR_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid file extension '{ext}'. Allowed: {', '.join(sorted(ALLOWED_AVATAR_EXTENSIONS))}",
        )

    if file.content_type and file.content_type.lower() not in ALLOWED_AVATAR_MIMES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid MIME type '{file.content_type}'. Allowed: image/jpeg, image/png, image/webp",
        )

    content = _read_bounded_upload(file.file, MAX_AVATAR_SIZE)
    if not _validate_image_bytes(content, ext):
        raise HTTPException(status_code=400, detail="Corrupt or invalid image format.")
    # Strip EXIF GPS / camera serial / text metadata server-side
    content = strip_image_metadata(content, ext)

    key = f"avatar_{user.id}_{uuid.uuid4().hex[:8]}{ext}"

    storage_key = settings.supabase_storage_key
    if settings.STORAGE_BACKEND == "supabase" and settings.SUPABASE_URL and storage_key:
        base_url = settings.SUPABASE_URL.rstrip("/")
        supabase_upload_url = f"{base_url}/storage/v1/object/{settings.SUPABASE_BUCKET}/{key}"
        headers = {
            "Authorization": f"Bearer {storage_key}",
            "apikey": storage_key,
            "Content-Type": _EXT_TO_MIME[ext],
        }
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(supabase_upload_url, headers=headers, content=content)
            if resp.status_code not in (200, 201):
                raise HTTPException(status_code=500, detail="Failed to upload avatar to cloud storage.")
        url = f"{base_url}/storage/v1/object/public/{settings.SUPABASE_BUCKET}/{key}"
    else:
        os.makedirs(settings.LOCAL_STORAGE_DIR, exist_ok=True)
        file_path = os.path.join(settings.LOCAL_STORAGE_DIR, key)
        with open(file_path, "wb") as f:
            f.write(content)
        url = f"/uploads/{key}"

    old_avatar_url = user.avatar_url
    user.avatar_url = url
    db.commit()
    if old_avatar_url and old_avatar_url != url:
        from app.routers.products import _delete_storage_file
        if not _delete_storage_file(old_avatar_url, owner_user_id=user.id, db=db, exclude_user_id=user.id):
            logger.warning("Previous avatar cleanup failed or was retained for user %s", user.id)
    return {"avatar_url": url}



@router.get("/me/export")
def export_user_data(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """GDPR Compliance: complete personal data export in structured JSON format."""
    from app.models.message import Message, VoiceNote
    from app.models.notification import Notification, SavedSearch
    from app.models.product import Product
    from app.models.report import Report
    from app.models.transaction import Transaction
    from app.models.review import Review
    from sqlalchemy.orm import load_only

    products = db.query(Product).filter(Product.seller_id == user.id).all()
    transactions = db.query(Transaction).filter((Transaction.buyer_id == user.id) | (Transaction.seller_id == user.id)).all()
    reviews_written = db.query(Review).filter(Review.reviewer_id == user.id).all()
    reviews_received = db.query(Review).filter(Review.reviewee_id == user.id).all()
    messages_sent = db.query(Message).filter(Message.sender_id == user.id).order_by(Message.created_at.desc()).limit(1000).all()
    voice_notes_sent = (
        db.query(VoiceNote)
        .options(
            load_only(
                VoiceNote.id,
                VoiceNote.conversation_id,
                VoiceNote.duration_seconds,
                VoiceNote.content_type,
                VoiceNote.size_bytes,
                VoiceNote.created_at,
            )
        )
        .filter(VoiceNote.sender_id == user.id)
        .order_by(VoiceNote.created_at.desc())
        .limit(500)
        .all()
    )
    notifications = db.query(Notification).filter(Notification.user_id == user.id).order_by(Notification.created_at.desc()).limit(200).all()
    saved_searches = db.query(SavedSearch).filter(SavedSearch.user_id == user.id).all()
    reports_submitted = db.query(Report).filter(Report.reporter_id == user.id).all()

    return {
        "user_profile": {
            "id": user.id,
            "email": user.email,
            "full_name": user.full_name,
            "phone": user.phone,
            "upi_id": user.upi_id,
            "college": user.college,
            "is_verified": user.is_verified,
            "avg_rating": user.avg_rating,
            "rating_count": user.rating_count,
            "created_at": str(user.created_at) if user.created_at else None,
        },
        "listings": [
            {
                "id": p.id,
                "title": p.title,
                "description": p.description,
                "price": p.price,
                "category": p.category,
                "status": str(p.status),
                "created_at": str(p.created_at),
            }
            for p in products
        ],
        "transactions": [
            {
                "id": t.id,
                "product_id": t.product_id,
                "role": "seller" if t.seller_id == user.id else "buyer",
                "state": str(t.state),
                "agreed_price": t.agreed_price,
                "created_at": str(t.created_at),
            }
            for t in transactions
        ],
        "reviews_written": [
            {"id": r.id, "rating": r.rating, "comment": r.comment, "created_at": str(r.created_at)}
            for r in reviews_written
        ],
        "reviews_received": [
            {"id": r.id, "rating": r.rating, "comment": r.comment, "created_at": str(r.created_at)}
            for r in reviews_received
        ],
        "messages_sent": [
            {
                "id": m.id,
                "conversation_id": m.conversation_id,
                "content": m.content,
                "image_url": m.image_url,
                "created_at": str(m.created_at),
            }
            for m in messages_sent
        ],
        "voice_notes_sent": [
            {
                "id": v.id,
                "conversation_id": v.conversation_id,
                "duration_seconds": v.duration_seconds,
                "content_type": v.content_type,
                "size_bytes": v.size_bytes,
                "created_at": str(v.created_at),
            }
            for v in voice_notes_sent
        ],
        "notifications": [
            {"id": n.id, "type": n.type, "title": n.title, "message": n.message, "created_at": str(n.created_at)}
            for n in notifications
        ],
        "saved_searches": [
            {"id": s.id, "q": s.q, "category": s.category, "college": s.college}
            for s in saved_searches
        ],
        "reports_submitted": [
            {"id": r.id, "reason": r.reason, "details": r.details, "resolved": r.resolved, "created_at": str(r.created_at)}
            for r in reports_submitted
        ],
    }


@router.delete("/me")
def delete_account(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """GDPR Compliance: permanently anonymize user account and clean up personal media & PII."""
    from app.models.message import Conversation, Message, VoiceNote
    from app.models.notification import MutedNotification, Notification, SavedSearch
    from app.models.product import Product, ProductStatus, SavedProduct
    from app.models.transaction import Transaction, TransactionState
    from app.routers.notifications import remove_user_push_subscriptions

    # Check for active deals
    active_tx = db.query(Transaction).filter(
        ((Transaction.buyer_id == user.id) | (Transaction.seller_id == user.id)),
        Transaction.state.in_([TransactionState.ACCEPTED, TransactionState.CONFIRMED]),
    ).first()
    if active_tx:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete account with active in-progress deals. Please complete or cancel them first.",
        )

    # Cancel any pending / countered negotiations cleanly so neither party is stuck
    db.query(Transaction).filter(
        ((Transaction.buyer_id == user.id) | (Transaction.seller_id == user.id)),
        Transaction.state.in_([TransactionState.PENDING, TransactionState.COUNTERED]),
    ).update({"state": TransactionState.CANCELLED}, synchronize_session=False)

    # Clear user's uploaded rental condition photos
    db.query(Transaction).filter(Transaction.buyer_id == user.id).update(
        {Transaction.buyer_condition_photo: None}, synchronize_session=False
    )
    db.query(Transaction).filter(Transaction.seller_id == user.id).update(
        {Transaction.seller_condition_photo: None}, synchronize_session=False
    )

    # Collect uploaded media URLs across avatar, products (images + 3D angles), and sent chat messages
    urls_to_delete: set[str] = set()
    if user.avatar_url:
        urls_to_delete.add(user.avatar_url)

    user_products = db.query(Product).filter(Product.seller_id == user.id).all()
    for p in user_products:
        if p.image_urls:
            urls = p.image_urls if isinstance(p.image_urls, list) else []
            if isinstance(p.image_urls, str):
                try:
                    parsed = json.loads(p.image_urls)
                    urls = parsed if isinstance(parsed, list) else [p.image_urls]
                except Exception:
                    urls = [p.image_urls]
            urls_to_delete.update(u for u in urls if isinstance(u, str))
        if p.image_angles:
            try:
                angles = json.loads(p.image_angles) if isinstance(p.image_angles, str) else dict(p.image_angles)
                if isinstance(angles, dict):
                    urls_to_delete.update(v for v in angles.values() if isinstance(v, str))
            except Exception:
                pass
        p.status = ProductStatus.REMOVED
        p.pickup_area = None
        p.latitude = None
        p.longitude = None
        p.location = None
        p.image_urls = []
        p.image_angles = None
        p.has_3d = False

    # Permanently delete user's private voice note audio blobs
    db.query(VoiceNote).filter(VoiceNote.sender_id == user.id).delete(synchronize_session=False)

    sent_msgs = db.query(Message).filter(Message.sender_id == user.id).all()
    for m in sent_msgs:
        if m.image_url:
            urls_to_delete.add(m.image_url)
        m.content = "[Message removed — account deleted]"
        m.image_url = None

    # Scrub deleted sender's message previews & caller-name notifications in recipients' inboxes
    convo_rows = (
        db.query(Conversation.id)
        .filter(or_(Conversation.user_a_id == user.id, Conversation.user_b_id == user.id))
        .all()
    )
    convo_links = [f"/chat/{cid}" for (cid,) in convo_rows]
    if convo_links:
        recipient_notifs = (
            db.query(Notification)
            .filter(
                Notification.user_id != user.id,
                Notification.type == "NEW_MESSAGE",
                Notification.link.in_(convo_links),
            )
            .all()
        )
        for rn in recipient_notifs:
            rn.message = "[Message removed — account deleted]"
            if rn.title and rn.title.startswith("Incoming voice call from "):
                rn.title = "Incoming voice call"

    # Remove user-owned preference, alert, watchlist, notification, and push subscription rows (DB + cache)
    db.query(SavedSearch).filter_by(user_id=user.id).delete()
    db.query(SavedProduct).filter_by(user_id=user.id).delete()
    db.query(MutedNotification).filter_by(user_id=user.id).delete()
    remove_user_push_subscriptions(db, user.id)
    db.query(Notification).filter_by(user_id=user.id).delete()

    # Anonymize profile PII, replace password hash with unusable sentinel, and revoke all active sessions
    user.is_blocked_flag = True
    user.session_version = (user.session_version or 0) + 1
    user.password_hash = f"!deleted:{secrets.token_hex(32)}"
    user.email = f"deleted_{user.id}_{uuid.uuid4().hex[:6]}@deleted.local"
    user.phone = None
    user.upi_id = None
    user.full_name = "Deleted Student"
    user.college = None
    user.avatar_url = None
    user.latitude = None
    user.longitude = None
    user.location = None
    db.commit()
    invalidate_public_catalog_cache()
    if urls_to_delete:
        from app.routers.products import _delete_storage_file
        failed_deletes = 0
        for media_url in urls_to_delete:
            if not _delete_storage_file(media_url, owner_user_id=user.id, db=db, exclude_user_id=user.id):
                failed_deletes += 1
        if failed_deletes:
            logger.warning(
                "Account %s deleted, but %d media file(s) could not be deleted or were retained.",
                user.id,
                failed_deletes,
            )
    return {"message": "Account successfully closed and data anonymized."}


@router.post("/forgot-password")
def forgot_password(request: Request, payload: ForgotPasswordRequest, db: Session = Depends(get_db)):
    # Rate limit password resets: max 5 requests per 10 minutes per IP/client
    client_ip = get_client_ip(request)
    allowed, retry_after = check_rate_limit(f"forgot_pw:{client_ip}", 5, 600)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many password reset requests. Please try again in {retry_after} seconds.",
        )

    clean_email = payload.email.strip().lower()
    email_allowed, email_retry = check_rate_limit(f"forgot_pw_email:{clean_email}", 5, 600)
    if not email_allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many password reset requests. Please try again in {email_retry} seconds.",
        )
    user = db.query(User).filter(func.lower(User.email) == clean_email).first()
    # Anti-enumeration: return standard response even if email is not found
    if not user:
        return {"message": "If this email is registered, a password reset link has been dispatched."}

    token_payload = {
        "sub": str(user.id),
        "purpose": "password_reset",
        "h": user.password_hash[-10:],
        "exp": datetime.now(timezone.utc) + timedelta(minutes=30),
    }
    reset_token = jwt.encode(token_payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    # Use URL fragment (#reset_token=...) so tokens are never sent in HTTP requests, proxy logs, or Referer headers.
    # ?reset=1 is a non-sensitive flag letting signed-in users bypass the /login redirect in proxy.ts.
    reset_url = settings.frontend_link(f"/login?reset=1#reset_token={reset_token}")
    sent = send_password_reset_email(user.email, user.full_name or "Student", reset_url)

    # Fallback to Supabase Auth recovery email when SMTP is disabled in live environments
    if not sent and not os.getenv("PYTEST_CURRENT_TEST") and settings.SUPABASE_URL and settings.supabase_auth_key:
        try:
            safe_redirect = _get_safe_redirect_url(settings.frontend_link("/login?reset=1"), "/login?reset=1")
            recover_url = f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/recover?redirect_to={quote(safe_redirect, safe='')}"
            recover_resp = httpx.post(
                recover_url,
                headers={"apikey": settings.supabase_auth_key, "Content-Type": "application/json"},
                json={"email": clean_email},
                timeout=10,
            )
            if recover_resp.status_code not in (200, 204):
                logger.warning(
                    "Supabase password recovery dispatch returned HTTP %s",
                    recover_resp.status_code,
                )
        except Exception as exc:
            logger.warning("Supabase password recovery dispatch failed: %s", type(exc).__name__)

    # Security: Never return reset tokens in HTTP API responses in production environments.
    # Output to automated test runner in development/test only.
    response_data = {"message": "If this email is registered, a password reset link has been dispatched."}
    if settings.is_dev_env and os.getenv("PYTEST_CURRENT_TEST"):
        response_data["dev_reset_token"] = reset_token
    return response_data


@router.post("/reset-password")
def reset_password(request: Request, payload: ResetPasswordRequest, db: Session = Depends(get_db)):
    client_ip = get_client_ip(request)
    allowed, retry_after = check_rate_limit(f"reset_pw:{client_ip}", 10, 600)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many password reset attempts. Please try again in {retry_after} seconds.",
        )

    try:
        decoded = jwt.decode(payload.token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except JWTError as exc:
        raise HTTPException(status_code=400, detail="Invalid or expired password reset link.") from exc

    if decoded.get("purpose") != "password_reset":
        raise HTTPException(status_code=400, detail="Invalid reset token.")

    try:
        user_id = int(decoded.get("sub"))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid reset token.") from exc
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User account not found.")

    if decoded.get("h") != user.password_hash[-10:]:
        raise HTTPException(status_code=400, detail="This reset link has already been used.")

    updated = db.query(User).filter(User.id == user.id, User.password_hash == user.password_hash).update({
        User.password_hash: hash_password(payload.new_password),
        User.session_version: User.session_version + 1,
    })
    if updated != 1:
        raise HTTPException(status_code=400, detail="This reset link has already been used.")
    db.commit()
    return {"message": "Password reset successfully. You may now log in with your new password."}


@router.post("/supabase/reset-password")
def supabase_reset_password(request: Request, payload: SupabaseResetPasswordRequest, db: Session = Depends(get_db)):
    client_ip = get_client_ip(request)
    allowed, retry_after = check_rate_limit(f"reset_pw:{client_ip}", 10, 600)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many password reset attempts. Please try again in {retry_after} seconds.",
        )

    sb_user = _verify_supabase_user_token(payload.supabase_access_token)
    token_exp = _assert_supabase_recovery_token(payload.supabase_access_token, sb_user)

    replay_key = f"sbr:{hashlib.sha256(payload.supabase_access_token.encode('utf-8')).hexdigest()[:48]}"
    if db.query(RevokedSession.jti).filter(RevokedSession.jti == replay_key).first() is not None:
        raise HTTPException(status_code=400, detail="This recovery link has already been used.")

    clean_email = sb_user["email"].strip().lower()
    user = db.query(User).filter(func.lower(User.email) == clean_email).first()
    if not user:
        raise HTTPException(status_code=404, detail="User account not found.")
    if user.is_blocked_flag:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is suspended. Please contact administrator.",
        )

    db.add(RevokedSession(jti=replay_key, expires_at=max(int(time.time()) + 3600, token_exp)))
    user.password_hash = hash_password(payload.new_password)
    user.session_version = (user.session_version or 0) + 1
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="This recovery link has already been used.") from exc
    return {"message": "Password reset successfully. You may now log in with your new password."}


@router.get(
    "/users/{user_id}/public-profile",
    dependencies=[Depends(rate_limit_dependency(max_requests=30, window_seconds=60))],
)
def public_profile(
    user_id: int,
    current_user: Optional[User] = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
):
    from app.models.product import Product, ProductStatus
    from app.models.report import Block
    from app.models.review import Review

    target = db.query(User).filter(User.id == user_id).first()
    if not target or target.is_blocked_flag:
        raise HTTPException(status_code=404, detail="User not found")

    if current_user and current_user.id != user_id:
        is_blocked = db.query(Block).filter(
            or_(
                and_(Block.blocker_id == current_user.id, Block.blocked_id == user_id),
                and_(Block.blocker_id == user_id, Block.blocked_id == current_user.id),
            )
        ).first()
        if is_blocked:
            raise HTTPException(status_code=404, detail="User not found")

    listings = (
        db.query(Product)
        .filter(
            Product.seller_id == user_id,
            Product.status == ProductStatus.ACTIVE,
        )
        .order_by(Product.created_at.desc())
        .limit(20)
        .all()
    )

    reviews = (
        db.query(Review)
        .filter(Review.reviewee_id == user_id)
        .order_by(Review.created_at.desc())
        .limit(20)
        .all()
    )

    # Resolve reviewer names
    reviewer_ids = [r.reviewer_id for r in reviews]
    reviewers = {u.id: u for u in db.query(User).filter(User.id.in_(reviewer_ids)).all()} if reviewer_ids else {}

    return {
        "user": {
            "id": target.id,
            "full_name": target.full_name,
            "avatar_url": target.avatar_url,
            "email": _mask_email(target.email),  # PII masked for privacy
            "college": target.college,
            "is_verified": target.is_verified,
            "avg_rating": target.avg_rating,
            "rating_count": target.rating_count,
            "created_at": str(target.created_at) if target.created_at else None,
        },
        "listings": [
            {
                "id": p.id,
                "title": p.title,
                "price": p.price,
                "transaction_type": p.transaction_type.value if hasattr(p.transaction_type, "value") else str(p.transaction_type),
                "category": p.category,
                "condition": p.condition,
                "image_urls": p.image_urls or [],
                "status": p.status.value if hasattr(p.status, "value") else str(p.status),
                "created_at": str(p.created_at) if p.created_at else None,
            }
            for p in listings
        ],
        "reviews": [
            {
                "id": r.id,
                "rating": r.rating,
                "comment": r.comment,
                "reviewer_name": reviewers.get(r.reviewer_id, None) and reviewers[r.reviewer_id].full_name or "Anonymous",
                "created_at": str(r.created_at) if r.created_at else None,
            }
            for r in reviews
        ],
    }
