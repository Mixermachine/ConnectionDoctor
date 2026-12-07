"""Token-bucket rate limiting for registration and per-stream pps.

Kept tiny and dependency-free so the receive path can call it without allocation surprises. Two
separate buckets matter (plan §8.3): a per-stream pps bucket stops one stream from starving the
process, and a per-source bucket stops one address from registering or echoing without limit.
"""

from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass(slots=True)
class TokenBucket:
    rate: float          # tokens per second
    burst: float         # bucket capacity
    tokens: float = -1.0
    last: float = -1.0

    def __post_init__(self) -> None:
        if self.rate <= 0:
            raise ValueError("rate must be positive")
        if self.burst < 1:
            raise ValueError("burst must be >= 1")
        if self.tokens < 0:
            self.tokens = self.burst
        if self.last < 0:
            self.last = time.monotonic()

    def _refill(self, now: float) -> None:
        elapsed = now - self.last
        if elapsed <= 0:
            return
        self.tokens = min(self.burst, self.tokens + elapsed * self.rate)
        self.last = now

    def allow(self, amount: float = 1.0, *, now: float | None = None) -> bool:
        now = now if now is not None else time.monotonic()
        self._refill(now)
        if self.tokens >= amount:
            self.tokens -= amount
            return True
        return False

    def retry_after_s(self, amount: float = 1.0) -> float:
        deficit = amount - self.tokens
        return max(0.0, deficit / self.rate)

    @property
    def available(self) -> float:
        return self.tokens


class BucketRegistry:
    """Named buckets with lazy creation, used for per-source quotas."""

    def __init__(self, *, rate: float, burst: float, max_buckets: int = 4096) -> None:
        self.rate = rate
        self.burst = burst
        self.max_buckets = max_buckets
        self._buckets: dict[str, TokenBucket] = {}

    def allow(self, key: str, amount: float = 1.0) -> bool:
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= self.max_buckets:
                # Bounded memory: an address flood must not grow this dict without limit.
                self._prune()
            bucket = self._buckets[key] = TokenBucket(rate=self.rate, burst=self.burst)
        return bucket.allow(amount)

    def _prune(self) -> None:
        now = time.monotonic()
        stale = [k for k, b in self._buckets.items() if now - b.last > 60 and b.tokens >= b.burst]
        for key in stale:
            del self._buckets[key]
        if len(self._buckets) >= self.max_buckets:
            # Still full: drop the oldest half by last-touch rather than refuse all traffic.
            ordered = sorted(self._buckets.items(), key=lambda kv: kv[1].last)
            for key, _ in ordered[: self.max_buckets // 2]:
                del self._buckets[key]

    def __len__(self) -> int:
        return len(self._buckets)
