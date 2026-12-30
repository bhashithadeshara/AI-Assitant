"""Per-user token-bucket rate limiting.

Each user owns a bucket of `capacity` tokens that refills continuously at
`refill_per_s`. A request costs one token (expensive operations can cost
more). When the bucket is empty we raise `RateLimitExceeded` carrying the
exact number of seconds until a token is available, which the API turns
into a 429 with a `Retry-After` header.

Thresholds are configured per role (see `Settings.rate_*`). The store is
in-process; for multiple API replicas swap `_buckets` for Redis with the same
algorithm (a Lua script keeps the refill+take atomic).
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from app.config import get_settings
from app.errors import RateLimitExceeded


@dataclass
class TokenBucket:
    capacity: float
    refill_per_s: float
    tokens: float
    updated_at: float

    def _refill(self, now: float) -> None:
        elapsed = max(0.0, now - self.updated_at)
        self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_s)
        self.updated_at = now

    def try_take(self, cost: float, now: float) -> float:
        """Take `cost` tokens. Returns 0 on success, else seconds to wait."""
        self._refill(now)
        if self.tokens >= cost:
            self.tokens -= cost
            return 0.0
        if self.refill_per_s <= 0:
            return float("inf")
        return (cost - self.tokens) / self.refill_per_s


class RateLimiter:
    def __init__(self, clock=time.monotonic):
        self._buckets: dict[str, TokenBucket] = {}
        self._lock = asyncio.Lock()
        self._clock = clock

    async def check(self, user_id: str, role: str, cost: float = 1.0) -> None:
        async with self._lock:
            bucket = self._buckets.get(user_id)
            if bucket is None:
                capacity, refill = get_settings().rate_for(role)
                bucket = TokenBucket(capacity, refill, capacity, self._clock())
                self._buckets[user_id] = bucket
            wait = bucket.try_take(cost, self._clock())
        if wait > 0:
            raise RateLimitExceeded(
                f"Rate limit exceeded. Try again in {wait:.1f}s.", retry_after_s=wait
            )

    def status(self, user_id: str) -> dict:
        bucket = self._buckets.get(user_id)
        if bucket is None:
            return {"user_id": user_id, "tokens": None}
        bucket._refill(self._clock())
        return {
            "user_id": user_id,
            "tokens": round(bucket.tokens, 2),
            "capacity": bucket.capacity,
            "refill_per_s": bucket.refill_per_s,
        }


rate_limiter = RateLimiter()
