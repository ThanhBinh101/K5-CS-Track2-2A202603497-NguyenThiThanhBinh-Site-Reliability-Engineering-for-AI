"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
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
    "max_attempts": 3,               # total tries per model
    "request_timeout_s": 5.0,        # per provider call
    "max_inflight": 10,              # gateway concurrency cap (C)
    "tenant_rate_per_s": 10.0,       # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 10,              # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    Exponential backoff with full jitter, honouring retry-after up to a cap
    so a retry never blows the 800 ms TTFT SLO on its own.
    """
    cap_s = 0.4
    base_s = 0.05 * (2 ** max(0, attempt - 1))
    delay = rng.uniform(0.0, min(cap_s, base_s))
    if retry_after_s is not None:
        return min(0.6, max(delay, retry_after_s))
    return delay


def is_retryable(status: int) -> bool:
    """Retry transient 429 and 5xx provider errors; do not retry 4xx client errors."""
    return status == 429 or status >= 500


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """Three-state circuit breaker: closed -> open -> half-open -> closed."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_in_flight = False
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at >= self.reset_s:
                    self.state = "half-open"
                    self.probe_in_flight = True
                    return True
                return False
            # half-open: allow one probe at a time
            if not self.probe_in_flight:
                self.probe_in_flight = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state = "closed"
                self.failures = 0
                self.probe_in_flight = False
            else:
                self.failures += 1
                self.probe_in_flight = False
                if self.state == "half-open" or self.failures >= self.failure_threshold:
                    self.state = "open"
                    self.opened_at = now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Thread-safe per-tenant token bucket."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.tokens = float(burst)
        self.last = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            elapsed = max(0.0, t - self.last)
            self.last = t
            self.tokens = min(float(self.burst), self.tokens + elapsed * self.rate_per_s)
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Shed load early (503) when inflight capacity or latency budget is exceeded."""
    if inflight >= CONFIG["max_inflight"]:
        return True
    if recent_p95_ttft_ms is not None and recent_p95_ttft_ms > 750.0:
        return True
    return False


def now() -> float:
    return time.monotonic()
