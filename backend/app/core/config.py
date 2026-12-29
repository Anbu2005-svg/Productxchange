import base64
import json
import logging
import os
from typing import Union
from pydantic import AnyHttpUrl, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_config_logger = logging.getLogger("productxchange.config")

_INSECURE_JWT_SECRETS = {
    "CHANGE_ME_IN_PRODUCTION",
    "anbu-productxchange-secret-key-2026",
    "change-this-to-a-secure-random-32-character-secret-key-in-production",
    "secret",
    "dev-secret",
}


def is_supabase_public_key(key: str) -> bool:
    """Detect whether a Supabase API key is a public client key (legacy JWT `anon` or modern `sb_publishable_*`)."""
    cleaned = (key or "").strip()
    if not cleaned:
        return False
    if cleaned.lower().startswith("sb_publishable_"):
        return True
    if cleaned.count(".") != 2:
        return False
    try:
        payload_b64 = cleaned.split(".")[1]
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        return str(payload.get("role", "")).lower() == "anon"
    except Exception:
        return False


def is_supabase_anon_key(key: str) -> bool:
    """Backwards-compatible alias detecting legacy `anon` JWTs and modern `sb_publishable_*` public keys."""
    return is_supabase_public_key(key)

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
DEFAULT_SQLITE_PATH = os.path.join(BACKEND_DIR, "productxchange.db").replace("\\", "/")


class Settings(BaseSettings):
    # Core
    PROJECT_NAME: str = "ProductXchange"
    ENV: str = "development"
    PUBLIC_FRONTEND_URL: AnyHttpUrl | None = None
    CORS_ORIGINS: Union[list[str], str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, v):
        if isinstance(v, list):
            return v
        if not v or not isinstance(v, str) or not v.strip():
            return ["http://localhost:3000", "http://127.0.0.1:3000"]
        s = v.strip()
        if s.startswith("["):
            return json.loads(s)
        return [origin.strip() for origin in s.split(",") if origin.strip()]

    def frontend_link(self, path: str) -> str:
        if self.PUBLIC_FRONTEND_URL:
            origin = str(self.PUBLIC_FRONTEND_URL)
        else:
            # Existing deployments already configure trusted frontend origins for CORS.
            origins = [url for url in self.CORS_ORIGINS if url.startswith(("https://", "http://"))]
            origin = next((url for url in origins if url.startswith("https://")), origins[0] if origins else "http://localhost:3000")
        return f"{origin.rstrip('/')}/{path.lstrip('/')}"

    # Database (defaults to local SQLite file in backend/productxchange.db if not overridden)
    DATABASE_URL: str = f"sqlite:///{DEFAULT_SQLITE_PATH}"
    # Pool tuned for Supabase Free pooler (~15 session clients); override via env when scaling up.
    DB_POOL_SIZE: int = 8
    DB_MAX_OVERFLOW: int = 4
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 300

    # Redis
    REDIS_URL: str = "redis://redis:6379/0"

    # Auth
    JWT_SECRET: str = "CHANGE_ME_IN_PRODUCTION"
    HANDSHAKE_SECRET: str = ""
    VOICE_ENCRYPTION_KEY: str = ""
    VOICE_ENCRYPTION_OLD_KEYS: Union[list[str], str] = []
    JWT_ALGORITHM: str = "HS256"

    @field_validator("VOICE_ENCRYPTION_OLD_KEYS", mode="before")
    @classmethod
    def parse_voice_encryption_old_keys(cls, v):
        if isinstance(v, list):
            return [str(k).strip() for k in v if str(k).strip()]
        if not v or not isinstance(v, str) or not v.strip():
            return []
        s = v.strip()
        if s.startswith("["):
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [str(k).strip() for k in parsed if str(k).strip()]
        return [k.strip() for k in s.split(",") if k.strip()]
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days
    AUTH_COOKIE_SAMESITE: str = "lax"  # First-party /api proxy uses Lax; override to "none" only for deliberate cross-site deployments
    TRUSTED_PROXIES: Union[list[str], str] = ["127.0.0.1", "::1", "localhost", "testclient"]

    @field_validator("TRUSTED_PROXIES", mode="before")
    @classmethod
    def parse_trusted_proxies(cls, v):
        if isinstance(v, list):
            return v
        if not v or not isinstance(v, str) or not v.strip():
            return ["127.0.0.1", "::1", "localhost", "testclient"]
        s = v.strip()
        if s.startswith("["):
            return json.loads(s)
        return [ip.strip() for ip in s.split(",") if ip.strip()]

    @property
    def is_dev_env(self) -> bool:
        return self.ENV.strip().lower() in ("development", "dev", "test", "testing")

    @property
    def is_prod_env(self) -> bool:
        # Only explicitly named development/test environments may relax security.
        return not self.is_dev_env

    # Storage (Standardized exclusively on Supabase BaaS Cloud Storage with Local Fallback)
    STORAGE_BACKEND: str = "supabase"  # "supabase" or "local"
    LOCAL_STORAGE_DIR: str = os.path.join(BACKEND_DIR, "uploads")

    # Supabase BaaS Integration (Primary Cloud Storage & Database)
    # Separate public anon key (Auth endpoints) from server-only service_role key (Storage writes/deletes).
    # Legacy SUPABASE_KEY remains supported as fallback for existing deployments.
    SUPABASE_URL: str = ""
    SUPABASE_KEY: str = ""
    SUPABASE_ANON_KEY: str = ""
    SUPABASE_SERVICE_ROLE_KEY: str = ""
    SUPABASE_BUCKET: str = "products"

    @property
    def supabase_auth_key(self) -> str:
        return (self.SUPABASE_ANON_KEY or self.SUPABASE_KEY or "").strip()

    @property
    def supabase_storage_key(self) -> str:
        return (self.SUPABASE_SERVICE_ROLE_KEY or self.SUPABASE_KEY or "").strip()

    VAPID_PUBLIC_KEY: str = ""
    VAPID_PRIVATE_KEY: str = ""
    VAPID_SUBJECT: str = ""

    # Optional AI listing assist (Gemini -> OpenRouter -> Groq fallback chain, or custom OpenAI-compatible URL)
    GEMINI_API_KEY: str = ""
    OPENROUTER_API_KEY: str = ""
    OPENROUTER_MODEL: str = ""
    GROQ_API_KEY: str = ""
    GROQ_MODEL: str = ""
    OPENAI_API_KEY: str = ""
    VISION_API_URL: str = ""
    VISION_API_KEY: str = ""
    VISION_MODEL: str = ""
    LLM_API_URL: str = ""
    LLM_API_KEY: str = ""
    LLM_MODEL: str = ""

    # Discovery defaults
    DEFAULT_SEARCH_RADIUS_KM: int = 10
    MAX_SEARCH_RADIUS_KM: int = 100

    model_config = SettingsConfigDict(
        env_file=(os.path.join(BACKEND_DIR, ".env"), ".env"),
        extra="ignore"
    )


settings = Settings()

# Seamless fallback to local storage in dev/test; fail fast in production if Supabase credentials are missing
if settings.STORAGE_BACKEND == "supabase" and not (settings.SUPABASE_URL and settings.supabase_storage_key):
    if settings.is_prod_env:
        raise ValueError("CRITICAL CONFIG ERROR: SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (or SUPABASE_KEY) are required in production when STORAGE_BACKEND='supabase'.")
    settings.STORAGE_BACKEND = "local"

if settings.STORAGE_BACKEND == "supabase" and is_supabase_public_key(settings.supabase_storage_key):
    if settings.is_prod_env:
        raise ValueError(
            "CRITICAL SECURITY ERROR: Supabase Storage backend must use SUPABASE_SERVICE_ROLE_KEY "
            "(not a public anon or sb_publishable_ key) in production."
        )
    _config_logger.warning(
        "SECURITY WARNING: Storage key appears to be a public Supabase key (anon or sb_publishable_). "
        "Configure SUPABASE_SERVICE_ROLE_KEY for server-side Storage writes/deletes and restrict bucket RLS."
    )

# Security check: fail-fast if default/weak JWT secret is used outside local development/tests
if settings.is_prod_env and (
    settings.JWT_SECRET in _INSECURE_JWT_SECRETS
    or len(settings.JWT_SECRET) < 32
    or len(set(settings.JWT_SECRET)) < 8
):
    raise ValueError("CRITICAL SECURITY ERROR: Insecure or default JWT_SECRET detected! Set a random 32+ character secret.")

# Validate dedicated VOICE_ENCRYPTION_KEY when supplied; otherwise warn that voice notes fall back to HKDF(JWT_SECRET)
if settings.VOICE_ENCRYPTION_KEY.strip():
    if settings.is_prod_env and (
        settings.VOICE_ENCRYPTION_KEY.strip() in _INSECURE_JWT_SECRETS
        or len(settings.VOICE_ENCRYPTION_KEY.strip()) < 32
        or len(set(settings.VOICE_ENCRYPTION_KEY.strip())) < 8
    ):
        raise ValueError(
            "CRITICAL SECURITY ERROR: Insecure VOICE_ENCRYPTION_KEY detected! Set a random 32+ character secret."
        )
elif settings.is_prod_env:
    _config_logger.warning(
        "SECURITY WARNING: VOICE_ENCRYPTION_KEY is not set; voice messages use an HKDF-derived fallback from JWT_SECRET. "
        "Set a dedicated VOICE_ENCRYPTION_KEY so JWT_SECRET rotation never prevents decrypting older voice notes."
    )

# Normalize relative sqlite paths to always point to backend/productxchange.db
if settings.DATABASE_URL in ("sqlite:///./productxchange.db", "sqlite:///productxchange.db"):
    settings.DATABASE_URL = f"sqlite:///{DEFAULT_SQLITE_PATH}"

# Automatic Supabase / PostgreSQL URL normalizer for SQLAlchemy psycopg2
# Supabase dashboards provide URLs starting with "postgres://" or "postgresql://"
if settings.DATABASE_URL.startswith("postgres://"):
    settings.DATABASE_URL = settings.DATABASE_URL.replace("postgres://", "postgresql+psycopg2://", 1)
elif settings.DATABASE_URL.startswith("postgresql://") and not settings.DATABASE_URL.startswith("postgresql+"):
    settings.DATABASE_URL = settings.DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)

# Ensure SSL requirement for cloud-hosted PostgreSQL (Supabase, Neon, AWS)
if (
    "supabase" in settings.DATABASE_URL
    or "neon.tech" in settings.DATABASE_URL
    or "rds.amazonaws.com" in settings.DATABASE_URL
) and "sslmode=" not in settings.DATABASE_URL:
    delimiter = "&" if "?" in settings.DATABASE_URL else "?"
    settings.DATABASE_URL = f"{settings.DATABASE_URL}{delimiter}sslmode=require"

