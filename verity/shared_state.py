"""State that every instance has to agree on: rate-limit counters and model cooldowns.

These used to live in module-level dicts. With 2 workers x 5 instances that meant a "30 per minute" limit
really allowed 300, and every process had to hit a rate-limited model before learning to avoid it.

    memory - one process (local development, tests, a single instance)
    mongo  - shared by all instances through the database that is already there
A Redis implementation would only need the same three methods.
"""
from __future__ import annotations

import hashlib
import math
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Protocol

from . import db
from .config import settings

WINDOW_S = 60.0


class SharedState(Protocol):
    def take(self, key: str, limit_per_minute: int) -> float:
        """Count one request. Returns 0 when allowed, otherwise seconds until the caller may retry."""

    def cooldown_until(self, name: str) -> float:
        """Unix time until which a model must not be called (0 = available)."""

    def set_cooldown(self, name: str, until: float) -> None: ...


class TokenBucket:
    """Per-key token bucket with LRU eviction, so spraying random keys cannot grow memory or evict active ones."""

    def __init__(self, rate_per_minute: int, burst: int | None = None, max_keys: int = 10_000):
        self.rate = rate_per_minute / 60.0
        self.capacity = float(burst or max(1, rate_per_minute))
        self.max_keys = max_keys
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self._lock = threading.Lock()

    def take(self, key: str, now: float | None = None) -> float:
        """Consume one token. Returns 0 if allowed, else seconds until a token is available."""
        now = time.monotonic() if now is None else now
        with self._lock:
            tokens, last = self._buckets.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.rate)
            allowed = tokens >= 1
            self._buckets[key] = (tokens - 1 if allowed else tokens, now)
            self._buckets.move_to_end(key)
            while len(self._buckets) > self.max_keys:
                self._buckets.popitem(last=False)
            return 0.0 if allowed else (1 - tokens) / self.rate


class MemoryState:
    def __init__(self) -> None:
        self._buckets: dict[int, TokenBucket] = {}
        self._cooldowns: dict[str, float] = {}
        self._lock = threading.Lock()

    def take(self, key: str, limit_per_minute: int) -> float:
        with self._lock:
            bucket = self._buckets.setdefault(limit_per_minute, TokenBucket(limit_per_minute))
        return bucket.take(key)

    def cooldown_until(self, name: str) -> float:
        return self._cooldowns.get(name, 0.0)

    def set_cooldown(self, name: str, until: float) -> None:
        with self._lock:
            self._cooldowns[name] = max(until, self._cooldowns.get(name, 0.0))


class MongoState:
    """Sliding-window counter: the current minute's count plus the previous minute's, weighted by how much of it
    is still inside the window. One atomic $inc and one read per request, two small documents per active caller,
    and no double burst at window boundaries (the weakness of plain fixed windows). Rows expire by TTL index."""

    def take(self, key: str, limit_per_minute: int, now: float | None = None) -> float:
        now = time.time() if now is None else now
        window = math.floor(now / WINDOW_S)
        elapsed = now - window * WINDOW_S
        digest = hashlib.sha256(key.encode()).hexdigest()[:32]
        col = db.rate_limits()
        cur_id, prev_id = f"{digest}:{window}", f"{digest}:{window - 1}"
        expires = datetime.fromtimestamp(now, timezone.utc) + timedelta(seconds=2 * WINDOW_S)
        cur = col.find_one_and_update({"_id": cur_id}, {"$inc": {"n": 1}, "$setOnInsert": {"expires_at": expires}},
                                      upsert=True, return_document=True)["n"]
        prev = (col.find_one({"_id": prev_id}, {"n": 1}) or {"n": 0})["n"]
        estimate = prev * (1 - elapsed / WINDOW_S) + cur
        if estimate <= limit_per_minute:
            return 0.0
        col.update_one({"_id": cur_id}, {"$inc": {"n": -1}})  # a rejected request does not use up budget
        if prev and cur - 1 < limit_per_minute:  # wait until enough of the previous window has slid out
            return max(1.0, WINDOW_S * (1 - (limit_per_minute - cur) / prev) - elapsed)
        return max(1.0, WINDOW_S - elapsed)

    def cooldown_until(self, name: str) -> float:
        doc = db.model_cooldowns().find_one({"_id": name}, {"until": 1})
        return doc["until"] if doc else 0.0

    def set_cooldown(self, name: str, until: float) -> None:
        # $max: two instances hitting the same limit keep the later deadline
        db.model_cooldowns().update_one(
            {"_id": name}, {"$max": {"until": until},
                            "$set": {"expires_at": datetime.fromtimestamp(until, timezone.utc) + timedelta(hours=1)}},
            upsert=True)


@lru_cache(maxsize=1)
def _state(backend: str) -> SharedState:
    return MongoState() if backend == "mongo" else MemoryState()


def shared_state() -> SharedState:
    return _state(settings.shared_state)


def reset() -> None:
    """Forget in-memory state (tests)."""
    _state.cache_clear()
