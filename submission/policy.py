"""Reliability hooks driven by provider responses, concurrency and tenant load.

Uses only the standard library. See REPORT.md for measured tradeoffs and limits.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",
    "max_attempts": 2,               # total attempts per model
    "request_timeout_s": 0.7,        # per socket operation, not a total deadline
    "max_inflight": 10,
    "tenant_rate_per_s": 9.0,        # sustained requests/s for each tenant
    "tenant_burst": 14,
    "breaker_failure_threshold": 5,
    "breaker_reset_s": 2.0,
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    `retry_after_s` is the provider's `retry-after` header when it sent a 429,
    else None. Full jitter caps our backoff, but never shortens retry-after.
    The final retry predicate excludes 429 to avoid waiting past the TTFT SLO.
    """
    ceiling = min(0.1, 0.025 * 2 ** min(max(attempt - 1, 0), 10))
    jitter = rng.uniform(0.0, ceiling)
    # A provider cooldown is a lower bound, never truncate it to our jitter cap.
    return max(0.0, retry_after_s or 0.0) + jitter


def is_retryable(status: int) -> bool:
    """Retry transient upstream failures on this read-only generation endpoint.

    Do not retry 429: model fallback shares the same per-key token quota, and
    the provider's cooldown can exceed the latency budget. Fail fast instead.
    """
    return status in (502, 503, 504)


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """Thread-safe breaker; one thread owns the half-open probe.

    Ignore late results while open and other threads' results during a probe.
    A breaker does not cancel calls already in flight inside the frozen gateway.
    """

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_thread = None
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open" and now() - self.opened_at >= self.reset_s:
                self.state = "half-open"
                self.probe_thread = threading.get_ident()
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if self.state == "open":
                return
            if self.state == "half-open":
                if self.probe_thread != threading.get_ident():
                    return
                self.probe_thread = None
                if success:
                    self.state = "closed"
                    self.failures = 0
                else:
                    self.state = "open"
                    self.opened_at = now()
                return
            self.failures = 0 if success else self.failures + 1
            if self.failures >= self.failure_threshold:
                self.state = "open"
                self.opened_at = now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Atomic per-tenant request bucket using monotonic elapsed time."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.lock = threading.Lock()
        self.tokens = float(burst)
        self.updated_at = now()

    def allow(self) -> bool:
        with self.lock:
            current = now()
            elapsed = max(0.0, current - self.updated_at)
            self.tokens = min(float(self.burst), self.tokens + elapsed * self.rate_per_s)
            self.updated_at = current
            if self.tokens < 1.0:
                return False
            self.tokens -= 1.0
            return True


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway.
    `inflight` = requests currently inside the gateway; `recent_p95_ttft_ms` =
    p95 TTFT of the last ~50 completed requests (None until enough data).
    Use a concurrency cap. Avoid a latency-only latch: rejected requests do not
    update the gateway's recent successful TTFT samples, so it could stick shut.
    The frozen gateway checks/increments separately; the cap is approximate.
    """
    return inflight >= CONFIG["max_inflight"]


def now() -> float:
    return time.monotonic()
