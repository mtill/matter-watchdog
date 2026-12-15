"""Writes readings to a history store, throttling the ones that change constantly.

Setpoint and mode changes are always recorded. Readings that drift all the time
(temperature, heating demand) are recorded at most once per `min_interval` per node;
the newest reading held back is still written when the interval ends (and on `flush()`),
so a steady value is never shown stale.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from time import monotonic

from .history import HistoryEntry, HistoryStore

THROTTLED_METRICS = frozenset({"temperature", "heating_demand"})

_Key = tuple[int, str]  # (node_id, metric)


class ThrottledRecorder:
    def __init__(
        self,
        store: HistoryStore,
        min_interval: float,
        *,
        throttled: frozenset[str] = THROTTLED_METRICS,
        clock: Callable[[], float] = monotonic,
        now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
    ) -> None:
        self._store = store
        self._min_interval = min_interval
        self._throttled = throttled
        self._clock = clock
        self._now = now
        self._last_time: dict[_Key, float] = {}
        self._last_value: dict[_Key, float | int] = {}
        self._pending: dict[_Key, HistoryEntry] = {}
        self._timers: dict[_Key, asyncio.TimerHandle] = {}

    def record(self, node_id: int, name: str, metric: str, value: float | int) -> None:
        key = (node_id, metric)
        entry = HistoryEntry(self._now(), node_id, name, metric, value)
        if metric in self._throttled:
            last = self._last_time.get(key)
            if last is not None and (elapsed := self._clock() - last) < self._min_interval:
                self._pending[key] = entry  # newest wins; written when the interval ends
                self._schedule_flush(key, self._min_interval - elapsed)
                return
            self._drop_pending(key)
        self._write(key, entry)

    def flush(self) -> None:
        """Write held-back readings now (call on shutdown)."""
        for key in list(self._pending):
            if (timer := self._timers.pop(key, None)) is not None:
                timer.cancel()
            self._flush(key)

    # -- internals -----------------------------------------------------------

    def _write(self, key: _Key, entry: HistoryEntry) -> None:
        self._last_time[key] = self._clock()
        self._last_value[key] = entry.value
        self._store.record(entry)

    def _schedule_flush(self, key: _Key, delay: float) -> None:
        if key in self._timers:
            return  # one timer per key; it writes whatever is newest when it fires
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no event loop (synchronous use): flush() or the next reading handles it
        self._timers[key] = loop.call_later(max(delay, 0.0), self._flush, key)

    def _drop_pending(self, key: _Key) -> None:
        self._pending.pop(key, None)
        if (timer := self._timers.pop(key, None)) is not None:
            timer.cancel()

    def _flush(self, key: _Key) -> None:
        self._timers.pop(key, None)
        entry = self._pending.pop(key, None)
        if entry is None or self._last_value.get(key) == entry.value:
            return  # nothing held back, or it drifted and came back: nothing new to record
        self._write(key, entry)
