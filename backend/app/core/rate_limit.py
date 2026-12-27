import logging
import time
from uuid import uuid4
from fastapi import Request, HTTPException, status

from app.core.config import settings

logger = logging.getLogger("productxchange.rate_limit")

# Redis connection with fallback to in-memory store and lazy reconnect
_redis = None
_redis_next_retry: float = 0.0
_REDIS_RETRY_BACKOFF_SECONDS = 30.0


def _connect_redis():
    global _redis, _redis_next_retry
    try:
        import redis
        _r = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_connect_timeout=1)
        _r.ping()
        _redis = _r
    except Exception:
        _redis = None
        _redis_next_retry = time.monotonic() + _REDIS_RETRY_BACKOFF_SECONDS
    return _redis


def _get_redis():
    if _redis is not None:
        return _redis
    if time.monotonic() >= _redis_next_retry:
        return _connect_redis()
    return None


_connect_redis()

_local_rate_store: dict[str, list[float]] = {}
_last_cleanup: float = 0.0
MAX_RATE_STORE_SIZE = 50000

# Set of IPs considered trusted reverse proxies (override via TRUSTED_PROXIES env var)
TRUSTED_PROXIES = set(settings.TRUSTED_PROXIES)


def _prune_expired_rate_store(now: float):
    """Periodically prune expired keys and enforce hard memory bounds for 5M concurrent scale."""
    global _last_cleanup
    if now - _last_cleanup < 30.0 and len(_local_rate_store) < 10000:
        return
    _last_cleanup = now
    stale_keys = [
        k for k, timestamps in _local_rate_store.items()
        if not timestamps or timestamps[-1] < now - 3600
    ]
    for k in stale_keys:
        _local_rate_store.pop(k, None)

    # Hard ceiling defense against algorithmic memory exhaustion / OOM
    if len(_local_rate_store) > MAX_RATE_STORE_SIZE:
        excess = len(_local_rate_store) - int(MAX_RATE_STORE_SIZE * 0.8)
        # Evict keys with the oldest activity timestamps
        oldest_keys = sorted(
            _local_rate_store.keys(),
            key=lambda k: _local_rate_store[k][-1] if _local_rate_store[k] else 0.0,
        )[:excess]
        for k in oldest_keys:
            _local_rate_store.pop(k, None)


def get_client_ip(request: Request) -> str:
    """Extract client IP, honoring the rightmost untrusted X-Forwarded-For hop from a trusted proxy."""
    direct_ip = request.client.host if request.client else "unknown"
    # Only honor X-Forwarded-For if direct peer is trusted
    trusted = TRUSTED_PROXIES | set(settings.TRUSTED_PROXIES)
    if direct_ip in trusted:
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
            for hop in reversed(hops):
                if hop not in trusted:
                    return hop
            if hops:
                return hops[-1]
    return direct_ip


def check_rate_limit(
    key: str,
    max_requests: int,
    window_seconds: int
) -> tuple[bool, int]:
    """
    Sliding window rate limiter.
    Returns (is_allowed, retry_after_seconds).
    """
    now = time.time()
    cutoff = now - window_seconds

    redis_client = _get_redis()
    if redis_client:
        try:
            pipe = redis_client.pipeline()
            pipe.zremrangebyscore(key, 0, cutoff)
            # Unique member per request prevents same-timestamp collisions from undercounting bursts
            pipe.zadd(key, {f"{now}:{uuid4().hex}": now})
            pipe.zcard(key)
            pipe.expire(key, window_seconds)
            results = pipe.execute()
            count = results[2]
            if count > max_requests:
                return False, window_seconds
            return True, 0
        except Exception as exc:
            logger.debug("Redis rate limit fallback triggered: %s", type(exc).__name__)

    # In-memory store
    _prune_expired_rate_store(now)
    timestamps = _local_rate_store.setdefault(key, [])
    # Evict expired timestamps
    _local_rate_store[key] = [t for t in timestamps if t > cutoff]
    if len(_local_rate_store[key]) >= max_requests:
        oldest = _local_rate_store[key][0]
        retry_after = max(1, int(oldest + window_seconds - now))
        return False, retry_after

    _local_rate_store[key].append(now)
    return True, 0


def rate_limit_dependency(max_requests: int = 60, window_seconds: int = 60):
    """Dependency for route-level rate limiting."""
    async def dependency(request: Request):
        client_ip = get_client_ip(request)
        key = f"rl:{request.url.path}:{client_ip}"
        allowed, retry_after = check_rate_limit(key, max_requests, window_seconds)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many requests. Please slow down and try again in {retry_after} seconds.",
                headers={"Retry-After": str(retry_after)},
            )
    return dependency
