"""Remember a parameterless endpoint's answer for a while.

The data-quality dashboard is public, and each of its endpoints counts
across the whole graph — the overview page alone runs full scans of the
3.6M companies. Those figures move when an ETL run lands, a few times a
day, so working them out again for every visitor buys nothing, and under
load it costs everything: on 2026-10-13, 100 simulated users opening the
data-quality page now and then drove its p95 to 26 s and took the rest of
fontem-api down with it (one Python process, its threads all waiting on
Neo4j).

One computation at a time: while one request works the answer out, the
others wait for it instead of starting the same scans beside it.
"""
from __future__ import annotations

import functools
import os
import threading
import time
from typing import Callable

#: How long a data-quality answer is reused, in seconds. 0 turns caching
#: off (the tests do, so one test's fake source cannot answer for another).
TTL_ENV = "DATA_QUALITY_CACHE_SECONDS"
DEFAULT_TTL = 300.0


def _ttl() -> float:
    try:
        return float(os.environ.get(TTL_ENV, DEFAULT_TTL))
    except ValueError:
        return DEFAULT_TTL


def cached_for(ttl: Callable[[], float] = _ttl):
    """Cache a parameterless endpoint (dependencies aside) for ``ttl()`` s."""
    def decorate(fn):
        lock = threading.Lock()
        slot: dict = {}

        def fresh(seconds: float) -> bool:
            return "value" in slot and time.monotonic() - slot["at"] < seconds

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            seconds = ttl()
            if seconds <= 0:
                return fn(*args, **kwargs)
            if fresh(seconds):
                return slot["value"]
            with lock:
                if fresh(seconds):
                    return slot["value"]
                value = fn(*args, **kwargs)
                slot.update(value=value, at=time.monotonic())
                return value

        wrapper.cache_clear = slot.clear  # type: ignore[attr-defined]
        return wrapper
    return decorate
