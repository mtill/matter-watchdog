"""`Guard`: "while any of these sensors has been open for `delay` seconds" as a debounced start/stop pair.

    w.guard("kitchen", [12, 13], delay=20, on_start=lower, on_stop=raise_again)

`on_start` runs once the sensors have been open (any of them) for `delay` seconds without a break. `on_stop` runs when
all are closed again, after a `settle` pause (right after a restart, sibling sensors may still report "open" for a
moment); it also runs after a restart in which the window was already closed, so it must be harmless when nothing is
going on (`Arbiter.release` is). Handlers may be plain functions or coroutines.
"""

import inspect
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .rules import Rules


class Guard:
    def __init__(self, w: "Rules", name: str, sensors: Iterable[int], *, delay: float,
                 on_start: Callable[[], Any], on_stop: Callable[[], Any], settle: float = 3.0) -> None:
        self.w, self.name, self.delay, self.settle = w, name, delay, settle
        self.sensors = [w.sensor(s) for s in sensors]
        if not self.sensors:
            raise ValueError(f"guard {name!r}: needs at least one sensor")
        self.on_start, self.on_stop, self.active = on_start, on_stop, False
        w.on_change(*self.sensors, fields=("closed",))(self.watch)

    def watch(self, change: Any) -> None:
        w, start, stop = self.w, ("guard", self.name, "start"), ("guard", self.name, "stop")
        if w.any_open(*self.sensors):
            w.cancel(stop)
            if not self.active and not w.is_running(start):
                w.task(start, self._run_start())
        else:
            w.cancel(start)
            w.task(stop, self._run_stop())

    async def _run_start(self) -> None:
        await self.w.sleep(self.delay)
        self.active = True
        await _call(self.on_start)

    async def _run_stop(self) -> None:
        await self.w.sleep(self.settle)
        if not self.w.any_open(*self.sensors):
            self.active = False
            await _call(self.on_stop)


async def _call(fn: Callable[[], Any]) -> None:
    if inspect.isawaitable(result := fn()):
        await result
