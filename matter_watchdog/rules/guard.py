""""While one of these sensors is open (for `delay` seconds)": a debounced on/off trigger.

    guard = w.guard("kitchen", [12, 13], delay=20, on_start=lower, on_stop=raise_again)

* `on_start` runs once the sensors have been open (any of them) for `delay` seconds without a break.
* `on_stop` runs when all of them are closed again, after a `settle` pause: right after a restart sibling
  sensors may still report "open" for a moment. It also runs after a restart in which the window was
  already closed, so it must be harmless to call when nothing is going on (`Arbiter.release` is).
* Handlers may be plain functions or coroutines.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .api import Rules
    from .devices import SensorHandle


class Guard:
    def __init__(
        self,
        w: Rules,
        name: str,
        sensors: Iterable[int | SensorHandle],
        *,
        delay: float,
        on_start: Callable[[], Any],
        on_stop: Callable[[], Any],
        settle: float = 3.0,
    ) -> None:
        self._w, self.name = w, name
        self.sensors = tuple(w.sensor(s) if isinstance(s, int) else s for s in sensors)
        if not self.sensors:
            raise ValueError(f"guard {name!r}: needs at least one sensor.")
        self.delay, self.settle = delay, settle
        self._on_start, self._on_stop = on_start, on_stop
        self.active = False
        self._start_key, self._stop_key = ("guard", name, "start"), ("guard", name, "stop")

        def changed(event: Any) -> None:
            self._changed()

        changed.__name__ = f"guard[{name}]"
        w.on_sensor(*self.sensors)(changed)

    def _changed(self) -> None:
        w = self._w
        if w.any_open(*self.sensors):
            w.cancel(self._stop_key)
            if not self.active and not w.is_running(self._start_key):
                w.task(self._start_key, self._start())
        else:
            w.cancel(self._start_key)
            w.task(self._stop_key, self._stop())

    async def _start(self) -> None:
        await self._w.sleep(self.delay)
        self.active = True
        await _call(self._on_start)

    async def _stop(self) -> None:
        await self._w.sleep(self.settle)
        if self._w.any_open(*self.sensors):
            return
        self.active = False
        await _call(self._on_stop)


async def _call(fn: Callable[[], Any]) -> None:
    result = fn()
    if inspect.isawaitable(result):
        await result
