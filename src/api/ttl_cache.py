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


class KeyedStore:
    """The most recent answers per key, each computed by one caller at a time."""

    def __init__(self, maxsize: int) -> None:
        self._maxsize = maxsize
        self._guard = threading.Lock()
        self._entries: OrderedDict = OrderedDict()   # key -> (at, value)
        self._inflight: dict = {}                     # key -> lock while computing

    def _hit(self, key, seconds: float):
        with self._guard:
            entry = self._entries.get(key)
            if entry and time.monotonic() - entry[0] < seconds:
                self._entries.move_to_end(key)
                return True, entry[1]
        return False, None

    def _put(self, key, value) -> None:
        with self._guard:
            self._entries[key] = (time.monotonic(), value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def get_or_compute(self, key, seconds: float, compute: Callable[[], Any],
                       keep: Callable[[Any], bool] | None = None):
        """The fresh answer for ``key``, computing it if there is none.

        ``keep`` decides whether a computed answer is worth holding; one it
        rejects is returned but not stored.
        """
        found, value = self._hit(key, seconds)
        if found:
            return value
        with self._guard:
            lock = self._inflight.setdefault(key, threading.Lock())
        with lock:
            found, value = self._hit(key, seconds)
            if found:
                return value
            try:
                value = compute()
                if keep is None or keep(value):
                    self._put(key, value)
                return value
            finally:
                with self._guard:
                    self._inflight.pop(key, None)

    def clear(self) -> None:
        with self._guard:
            self._entries.clear()


def cached_by_args(ttl: Callable[[], float], maxsize: int = 64,
                   keep: Callable[[Any], bool] | None = None):
    """``cached_for`` keyed by the call's arguments.

    For lookups that take a parameter — one Atlas dataset's slices, one
    series — and are asked for again and again with the same one. Keeps the
    ``maxsize`` most recently used answers; one computation per key at a
    time, so a page that asks for the same series twice at once runs one
    query, not two. A failure is not remembered, and nor is an answer
    ``keep`` rejects (too big to hold, say).
    """
    def decorate(fn):
        store = KeyedStore(maxsize)

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            seconds = ttl()
            if seconds <= 0:
                return fn(*args, **kwargs)
            key = (_frozen(args), _frozen(sorted(kwargs.items())))
            return store.get_or_compute(key, seconds, lambda: fn(*args, **kwargs), keep)

        wrapper.cache_clear = store.clear  # type: ignore[attr-defined]
        return wrapper
    return decorate
