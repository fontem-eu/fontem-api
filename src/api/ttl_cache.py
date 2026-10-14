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
import json
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Callable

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


def _frozen(value: Any) -> Any:
    """A hashable stand-in for an argument: lists and dicts included."""
    if isinstance(value, (list, tuple)):
        return tuple(_frozen(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True, default=str)
    return value


def cached_by_args(ttl: Callable[[], float], maxsize: int = 64):
    """``cached_for`` keyed by the call's arguments.

    For lookups that take a parameter — one Atlas dataset's slices, one
    series — and are asked for again and again with the same one. Keeps the
    ``maxsize`` most recently used answers; one computation per key at a
    time, so a page that asks for the same series twice at once runs one
    query, not two.
    """
    def decorate(fn):
        guard = threading.Lock()
        entries: OrderedDict = OrderedDict()   # key -> (at, value)
        inflight: dict = {}                    # key -> lock held while computing

        def hit(key, seconds: float):
            with guard:
                entry = entries.get(key)
                if entry and time.monotonic() - entry[0] < seconds:
                    entries.move_to_end(key)
                    return True, entry[1]
            return False, None

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            seconds = ttl()
            if seconds <= 0:
                return fn(*args, **kwargs)
            key = (_frozen(args), _frozen(sorted(kwargs.items())))
            found, value = hit(key, seconds)
            if found:
                return value
            with guard:
                lock = inflight.setdefault(key, threading.Lock())
            with lock:
                found, value = hit(key, seconds)
                if found:
                    return value
                try:
                    value = fn(*args, **kwargs)
                    with guard:
                        entries[key] = (time.monotonic(), value)
                        entries.move_to_end(key)
                        while len(entries) > maxsize:
                            entries.popitem(last=False)
                    return value
                finally:
                    with guard:
                        inflight.pop(key, None)

        def clear():
            with guard:
                entries.clear()

        wrapper.cache_clear = clear  # type: ignore[attr-defined]
        return wrapper
    return decorate
