import os
import asyncio
from contextlib import asynccontextmanager, suppress

from app.core.websocket import manager
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import PlainTextResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import Base, engine, get_db, is_sqlite, init_db
from app.core.rate_limit import get_client_ip, check_rate_limit
from app.core.logging_config import StructuredLoggingMiddleware
from app.routers import auth, products, transactions, chat, trust, admin, ai, notifications, assistant
from app.routers import saved_searches
import app.models  # noqa: F401 - ensure all models are registered

@asynccontextmanager
async def lifespan(app):
    from app.services.reminders import run_reminders

    # Auto-initialize database tables and extensions on app startup (not at import time)
    init_db()
    manager.loop = asyncio.get_running_loop()
    tasks = [asyncio.create_task(manager.listen()), asyncio.create_task(run_reminders())]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        manager.loop = None


_is_dev_env = settings.is_dev_env
app = FastAPI(
    title=settings.PROJECT_NAME,
    lifespan=lifespan,
    docs_url="/docs" if _is_dev_env else None,
    redoc_url="/redoc" if _is_dev_env else None,
    openapi_url="/openapi.json" if _is_dev_env else None,
)


@app.middleware("http")
async def check_request_origin(request: Request, call_next):
    origin = request.headers.get("origin")
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        allowed_origins = {o.rstrip("/") for o in settings.CORS_ORIGINS}
        # Only trust loopback/testserver base URL in explicit dev/test mode (never arbitrary Host headers)
        if os.getenv("PYTEST_CURRENT_TEST") or (
            settings.is_dev_env and request.url.hostname in {"localhost", "127.0.0.1", "testserver"}
        ):
            allowed_origins.add(str(request.base_url).rstrip("/"))
        normalized_origin = origin.rstrip("/") if origin else None
        if normalized_origin and normalized_origin not in allowed_origins:
            return PlainTextResponse("Request origin is not allowed", status_code=403)
        if not origin:
            if request.headers.get("sec-fetch-site") == "cross-site":
                return PlainTextResponse("Request origin is not allowed", status_code=403)
            referer = request.headers.get("referer")
            ref_origin = ""
            if referer:
                from urllib.parse import urlsplit
                parts = urlsplit(referer)
                ref_origin = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""
                if ref_origin and ref_origin not in allowed_origins:
                    return PlainTextResponse("Request origin is not allowed", status_code=403)
            # Defense-in-depth CSRF check in production for cookie-authenticated mutations when Origin/Referer are stripped
            if (
                settings.is_prod_env
                and request.cookies.get("access_token")
                and not request.headers.get("authorization")
                and not ref_origin
                and request.headers.get("sec-fetch-site") != "same-origin"
                and (request.headers.get("x-requested-with") or "").lower() != "xmlhttprequest"
            ):
                return PlainTextResponse("Missing request origin or anti-CSRF header", status_code=403)
    return await call_next(request)


# Rate Limiting Middleware for Sensitive Routes
RATE_LIMIT_RULES = {
    "/auth/register/send-link": (5, 60), # 5 Supabase verification links / minute per IP
    "/auth/register/send-otp": (5, 60),  # 5 email verification codes / minute per IP
    "/auth/supabase": (15, 60),          # 15 Supabase token verifications / minute per IP
    "/auth/register": (10, 60),          # 10 registrations / minute per IP
    "/auth/login": (25, 60),             # 25 login requests / minute per IP
    "/auth/reset-password": (10, 600),   # 10 password reset attempts / 10 minutes per IP
    "/auth/otp/request": (5, 60),        # 5 OTP requests / minute per IP (prevents SMS toll fraud)
    "/auth/otp/verify": (15, 300),       # 15 OTP verification attempts / 5 minutes per IP
    "/auth/users/": (30, 60),            # 30 profile lookups / minute per IP (anti-scraping)
    "/ai/suggest-listing": (20, 60),     # 20 AI suggestions / minute per IP
    "/ai/parse-search": (20, 60),        # 20 smart search parses / minute per IP
    "/assistant/chat": (10, 60),         # 10 RAG assistant turns / minute per IP
    "/reports": (10, 60),                # 10 reports / minute per IP (prevents moderation spam)
    "/chat/conversations": (60, 60),     # 60 chat requests / minute per IP (anti-polling-DDoS)
}

@app.middleware("http")
async def rate_limiting_middleware(request: Request, call_next):
    path = request.url.path
    for prefix, (max_reqs, window) in RATE_LIMIT_RULES.items():
        if path.startswith(prefix):
            client_ip = get_client_ip(request)
            key = f"rl:{prefix}:{client_ip}"
            allowed, retry_after = check_rate_limit(key, max_reqs, window)
            if not allowed:
                return PlainTextResponse(
                    content=f"Too many requests. Please slow down and try again in {retry_after} seconds.",
                    status_code=429,
                    headers={"Retry-After": str(retry_after)},
                )
            break
    return await call_next(request)


_PRIVATE_CORP_PREFIXES = (
    "/auth",
    "/transactions",
    "/chat",
    "/admin",
    "/notifications",
    "/saved-searches",
    "/ai",
    "/assistant",
    "/reviews",
    "/reports",
    "/users",
)


# Security Headers Middleware (registered after rate limiter so 429/403 responses receive headers too)
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response: Response = await call_next(request)
    path = request.url.path
    if not path.startswith("/uploads/") and "cache-control" not in response.headers:
        response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(self), camera=(), microphone=()"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"
    if "cross-origin-resource-policy" not in response.headers:
        is_private_path = any(path == p or path.startswith(f"{p}/") for p in _PRIVATE_CORP_PREFIXES)
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin" if is_private_path else "cross-origin"

    # Dynamic connect-src including configured CORS origins and their WebSocket equivalents
    is_dev = settings.is_dev_env
    allowed_connect = ["'self'"]
    if is_dev:
        allowed_connect.extend(["http://localhost:8000", "http://127.0.0.1:8000", "ws://localhost:8000", "ws://127.0.0.1:8000"])
    for origin in settings.CORS_ORIGINS:
        if not is_dev and ("localhost" in origin or "127.0.0.1" in origin):
            continue
        if origin not in allowed_connect:
            allowed_connect.append(origin)
        ws_origin = origin.replace("https://", "wss://").replace("http://", "ws://")
        if ws_origin not in allowed_connect:
            allowed_connect.append(ws_origin)

    if "content-security-policy" not in response.headers:
        if is_dev and path in ("/docs", "/redoc"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "img-src 'self' data: https:; "
                "script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "font-src 'self' data:; "
                "object-src 'none'; "
                "base-uri 'self'; "
                "form-action 'self'; "
                f"connect-src {' '.join(allowed_connect)}; "
                "frame-ancestors 'none';"
            )
        else:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "img-src 'self' data: blob:; "
                "script-src 'none'; "
                "style-src 'none'; "
                "font-src 'self'; "
                "object-src 'none'; "
                "base-uri 'none'; "
                "form-action 'none'; "
                f"connect-src {' '.join(allowed_connect)}; "
                "frame-ancestors 'none';"
            )
    if settings.is_prod_env:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains; preload"
    return response


# 3. Structured Logging Middleware
app.add_middleware(StructuredLoggingMiddleware)

# 4. Secure CORS Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS if settings.is_dev_env else [o for o in settings.CORS_ORIGINS if "localhost" not in o and "127.0.0.1" not in o],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "Accept", "Origin", "X-Requested-With", "X-Request-ID"],
    expose_headers=["X-Total-Count", "X-Request-ID"],
)


# 4. Secure Static Files Handler (disallows script execution and non-image extensions)
ALLOWED_STATIC_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".glb", ".gltf"}

class SecureStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        ext = os.path.splitext(path)[1].lower()
        if ext not in ALLOWED_STATIC_EXTENSIONS:
            return PlainTextResponse("Forbidden: file type not permitted", status_code=403)
        return await super().get_response(path, scope)

os.makedirs(settings.LOCAL_STORAGE_DIR, exist_ok=True)
app.mount("/uploads", SecureStaticFiles(directory=settings.LOCAL_STORAGE_DIR, check_dir=False), name="uploads")


# 5. Application Routers
app.include_router(auth.router)
app.include_router(products.router)
app.include_router(transactions.router)
app.include_router(chat.router)
app.include_router(trust.router)
app.include_router(admin.router)
app.include_router(ai.router)
app.include_router(assistant.router)
app.include_router(notifications.router)
app.include_router(saved_searches.router)


@app.get("/health")
def health(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    return {"status": "ok", "service": settings.PROJECT_NAME, "database": "ok"}

