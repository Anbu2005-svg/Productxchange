"""Bounded, thread-safe in-memory LRU TTL cache for anonymous public responses."""

from collections import OrderedDict
import json
import threading
import time
from typing import Any, Optional

DEFAULT_MAX_ENTRIES = 128
DEFAULT_TTL_SECONDS = 15.0


def build_cache_key(namespace: str, **params: Any) -> str:
    """Build a deterministic cache key from a namespace and keyword parameters."""
    encoded = json.dumps(params, sort_keys=True, separators=(",", ":"), default=str)
    return f"{namespace}:{encoded}"


class BoundedTTLCache:
    """Thread-safe LRU cache with per-entry TTL and generation-guarded writes."""

    def __init__(
        self,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        default_ttl: float = DEFAULT_TTL_SECONDS,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        if default_ttl <= 0:
            raise ValueError("default_ttl must be > 0")
        self.max_entries = max_entries
        self.default_ttl = float(default_ttl)
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._generation = 0
        self._hits = 0
        self._misses = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def get(self, key: str) -> tuple[bool, Any]:
        """Return (hit, value) for key, evicting expired entries lazily."""
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return False, None
            expires_at, value = entry
            if expires_at <= now:
                self._entries.pop(key, None)
                self._misses += 1
                return False, None
            self._entries.move_to_end(key)
            self._hits += 1
            return True, value

    def set(
        self,
        key: str,
        value: Any,
        ttl: Optional[float] = None,
        expected_generation: Optional[int] = None,
    ) -> bool:
        """Store key->value if cache generation matches; enforce max_entries LRU bound."""
        ttl_seconds = self.default_ttl if ttl is None else float(ttl)
        if ttl_seconds <= 0:
            return False
        now = time.monotonic()
        with self._lock:
            if expected_generation is not None and self._generation != expected_generation:
                return False
            if key in self._entries:
                self._entries.move_to_end(key)
            self._entries[key] = (now + ttl_seconds, value)
            if len(self._entries) > self.max_entries:
                expired_keys = [k for k, (exp, _) in self._entries.items() if exp <= now]
                for expired_key in expired_keys:
                    self._entries.pop(expired_key, None)
                while len(self._entries) > self.max_entries:
                    self._entries.popitem(last=False)
            return True

    def invalidate(self, prefix: Optional[str] = None) -> int:
        """Invalidate all entries or those matching prefix, advancing the write generation."""
        with self._lock:
            self._generation += 1
            if prefix is None:
                removed = len(self._entries)
                self._entries.clear()
                return removed
            matching = [k for k in self._entries if k.startswith(prefix)]
            for key in matching:
                self._entries.pop(key, None)
            return len(matching)

    def stats(self) -> dict[str, int]:
        """Return live cache metrics without mutating LRU order."""
        now = time.monotonic()
        with self._lock:
            expired_keys = [k for k, (exp, _) in self._entries.items() if exp <= now]
            for expired_key in expired_keys:
                self._entries.pop(expired_key, None)
            return {
                "size": len(self._entries),
                "max_entries": self.max_entries,
                "hits": self._hits,
                "misses": self._misses,
                "generation": self._generation,
            }

    def reset_stats(self) -> None:
        with self._lock:
            self._hits = 0
            self._misses = 0


public_catalog_cache = BoundedTTLCache(
    max_entries=DEFAULT_MAX_ENTRIES,
    default_ttl=DEFAULT_TTL_SECONDS,
)


def invalidate_public_catalog_cache(prefix: Optional[str] = None) -> int:
    """Clear cached anonymous public catalog/campus responses after visibility mutations."""
    return public_catalog_cache.invalidate(prefix=prefix)
