"""
Throttle for FAILED Adsun Reward URL calls
==========================================

Only calls rejected for a missing or wrong secret are counted.  A call
carrying a valid secret is never counted and never blocked, so bad calls
from outside cannot affect Adsun's genuine callbacks.

Deliberately NOT keyed by IP address: Waitress runs here without a
trusted proxy, so behind Nginx every caller is ``127.0.0.1``, and other
hosts differ.  One shared window is safe because valid calls bypass it.

This limits log noise and flags probing.  It is NOT brute-force
protection — a correct secret is accepted even while throttled.  A long
random secret is what makes guessing infeasible.

State is in-process (the single web process); a restart resets it.
"""

from __future__ import annotations

import logging
import math
import threading
import time

logger = logging.getLogger(__name__)

MAX_FAILURES_PER_WINDOW = 20
WINDOW_SECONDS = 60.0

_lock = threading.Lock()
_window_start: float | None = None
_failures = 0


def _now() -> float:
    """Monotonic clock seam (tests shift time through this hook)."""
    return time.monotonic()


def record_failure() -> int | None:
    """Count one call that failed the secret check.

    Returns ``None`` while under the limit (answer as usual), otherwise
    the whole seconds until the window resets (answer 429).  One warning
    is logged when a window first exceeds the limit.
    """
    global _window_start, _failures
    now = _now()
    with _lock:
        if _window_start is None or now - _window_start >= WINDOW_SECONDS:
            _window_start, _failures = now, 0
        _failures += 1
        if _failures <= MAX_FAILURES_PER_WINDOW:
            return None
        retry_after = max(1, math.ceil(WINDOW_SECONDS - (now - _window_start)))
        first_over = _failures == MAX_FAILURES_PER_WINDOW + 1
    if first_over:
        logger.warning(
            "Adsun reward: more than %d calls with a bad secret in %ds; "
            "throttling them",
            MAX_FAILURES_PER_WINDOW, int(WINDOW_SECONDS),
        )
    return retry_after


def reset() -> None:
    """Forget the window (test isolation)."""
    global _window_start, _failures
    with _lock:
        _window_start, _failures = None, 0
