"""Runs schedules for the arbiters: "when an entry takes effect, make it the device's base value".

One `ScheduleRunner` per rule file serves any number of devices (thermostats, lights, plugs):

    runner = ScheduleRunner(w)
    runner.add(heater, w.arbiter(heater), schedule, catch_up=True, label=lambda v: f"{v:g} degC")

Every `poll` seconds (wall clock, so DST is no problem) it asks each schedule what is in force and applies
the entry if it has not been applied yet. What was applied is remembered in `w.state` by the entry's
identity, which gives:

* an entry missed while the daemon was down is applied once afterwards (`catch_up`; with `catch_up=False`
  only entries that start while it runs are applied),
* a value changed by hand stays until the next entry,
* nothing is written twice.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .arbiter import Arbiter
from .schedule import Effective, Schedule

if TYPE_CHECKING:
    from .api import Rules

POLL = 30.0  # seconds between looks at the clock


@dataclass(slots=True)
class _Item:
    node_id: int
    name: str
    arbiter: Arbiter
    schedule: Schedule
    catch_up: bool
    label: Callable[[Any], str]
    pending: str | None = None  # key of the entry being applied right now


class ScheduleRunner:
    def __init__(self, w: Rules, poll: float = POLL) -> None:
        self._w = w
        self._items: list[_Item] = []

        @w.every(poll)
        def schedule_tick() -> None:
            self.tick()

        w.report(self.status)

    def add(
        self,
        device: Any,
        arbiter: Arbiter,
        schedule: Schedule,
        *,
        catch_up: bool = True,
        label: Callable[[Any], str] = repr,
    ) -> None:
        if schedule:
            self._items.append(_Item(device.node_id, device.name, arbiter, schedule, catch_up, label))

    def tick(self) -> None:
        now = self._w.now()
        for item in self._items:
            entry = item.schedule.at(now)
            key = f"applied:{item.node_id}"
            if entry is None or self._w.state.get(key) == entry.key or item.pending == entry.key:
                continue
            if key not in self._w.state and not item.catch_up:
                self._w.state[key] = entry.key  # first start: note what is in force, change nothing
                continue
            self._apply(item, entry, key)

    def _apply(self, item: _Item, entry: Effective, key: str) -> None:
        def done() -> None:
            self._w.state[key] = entry.key
            item.pending = None

        item.pending = entry.key
        self._w.log.info("Schedule: %s -> %s (entry of %s).", item.name, item.label(entry.value), entry.when.isoformat())
        item.arbiter.set_base(entry.value, on_done=done)

    def status(self) -> dict[str, Any]:
        now = self._w.now()
        out: dict[str, Any] = {}
        for item in self._items:
            current, upcoming = item.schedule.at(now), item.schedule.next_after(now)
            out[f"schedule {item.node_id}"] = {
                "name": item.name,
                "in_force": None if current is None else {"since": current.when.isoformat(), "value": current.value},
                "applied": self._w.state.get(f"applied:{item.node_id}"),
                "next": None if upcoming is None else {"at": upcoming.when.isoformat(), "value": upcoming.value},
            }
        return out
