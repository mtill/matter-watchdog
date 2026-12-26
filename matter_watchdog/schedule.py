"""A weekly schedule - "from this time on the value is X" - and the runner that applies it to arbiters.

Asking "what is in force *now*" (instead of "did a time just pass") is what lets a schedule survive a daemon
that was down at 20:00: the runner sees an entry became effective that it has not applied yet.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .arbiter import Arbiter
    from .rules import Rules

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass(frozen=True, slots=True)
class Effective:
    when: datetime
    value: Any

    @property
    def key(self) -> str:
        """Identity of this switch-over, time *and* value: store it to know it was applied. Editing a value in the
        settings makes it apply again; an unchanged entry never does."""
        return f"{self.when.isoformat()}#{self.value!r}"


def parse_time(text: Any) -> time:
    try:
        hours, minutes = str(text).split(":")
        return time(int(hours), int(minutes))
    except ValueError:
        raise ValueError(f'expected "HH:MM", got {text!r}') from None


def parse_weekdays(raw: Any) -> frozenset[int] | None:
    if raw is None:
        return None
    days = {DAYS.index(d[:3].lower()) if isinstance(d, str) and d[:3].lower() in DAYS else d for d in raw or [None]}
    if not all(isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6 for d in days):
        raise ValueError(f"weekdays: a non-empty list of mon..sun or 0-6, got {raw!r}")
    return frozenset(days)


class Schedule:
    """Entries `(time, value, weekdays)`. Pure data: no clock, no device."""

    def __init__(self, entries: Iterable[tuple[time, Any, frozenset[int] | None]] = ()) -> None:
        self.entries = list(entries)

    def __bool__(self) -> bool:
        return bool(self.entries)

    @classmethod
    def parse(cls, raw: Any, *keys: str, convert: Callable[[Any], Any] = lambda v: v) -> "Schedule":
        """From `[{"time": "20:00", "<key>": value, "weekdays": ["mon", ...]}, ...]`. One key: the value is that
        entry's `convert`ed value; several keys: a dict of those present (a light's on / brightness / kelvin), passed through `convert`."""
        entries = []
        for i, item in enumerate(raw or []):
            try:
                if not isinstance(item, Mapping) or "time" not in item:
                    raise ValueError('expected an object with "time"')
                if unknown := set(item) - {"time", "weekdays", *keys}:
                    raise ValueError(f"unknown option {sorted(unknown)[0]!r} (allowed: time, weekdays, {', '.join(keys)})")
                present = {k: item[k] for k in keys if k in item}
                if not present:
                    raise ValueError(f"needs {' or '.join(map(repr, keys))}")
                value = convert(present[keys[0]] if len(keys) == 1 else present)
                entries.append((parse_time(item["time"]), value, parse_weekdays(item.get("weekdays"))))
            except (TypeError, ValueError) as e:
                raise ValueError(f"[{i}]: {e}") from None
        return cls(entries)

    def _occurrences(self, now: datetime) -> list[Effective]:
        """Every entry within a week either side of `now`, in time order (a later entry wins a tie)."""
        found = []
        for offset in range(-7, 8):
            day = now.date() + timedelta(days=offset)
            for index, (at, value, weekdays) in enumerate(self.entries):
                if weekdays is None or day.weekday() in weekdays:
                    found.append((datetime.combine(day, at, tzinfo=now.tzinfo), index, value))
        return [Effective(when, value) for when, _, value in sorted(found, key=lambda f: f[:2])]

    def at(self, now: datetime) -> Effective | None:
        """The entry in force at `now`: the latest one that started at or before it."""
        return next((e for e in reversed(self._occurrences(now)) if e.when <= now), None)

    def next_after(self, now: datetime) -> Effective | None:
        return next((e for e in self._occurrences(now) if e.when > now), None)


class ScheduleRunner:
    """Makes the entry in force the base value of a device's arbiter; one runner serves any number of devices.

    What was applied is remembered in `w.state`, which gives: an entry missed while the daemon was down is applied
    once afterwards (`catch_up`; false: only entries that start while it runs), a value changed by hand stays
    until the next entry, nothing is written twice."""

    POLL = 30.0  # seconds between looks at the wall clock (DST-proof)

    def __init__(self, w: "Rules") -> None:
        self.w, self.items = w, []
        w.every(self.POLL)(self.tick)
        w.report(self.status)

    def add(self, device: Any, arbiter: "Arbiter", schedule: Schedule, *, catch_up: bool = True,
            label: Callable[[Any], str] = repr, on_apply: Callable[[], None] | None = None) -> None:
        if schedule:
            self.items.append({"device": device, "arbiter": arbiter, "schedule": schedule, "catch_up": catch_up,
                               "label": label, "pending": None,
                               "on_apply": on_apply})

    def tick(self) -> None:
        now = self.w.now()
        for item in self.items:
            entry, key = item["schedule"].at(now), f"applied:{item['device'].node}"
            if entry is None or self.w.state.get(key) == entry.key or item["pending"] == entry.key:
                continue
            if key not in self.w.state and not item["catch_up"]:
                self.w.state[key] = entry.key  # first start: note what is in force, change nothing
                continue
            item["pending"] = entry.key
            if item["on_apply"]:
                item["on_apply"]()
            self.w.log.info("Schedule: %s -> %s (entry of %s).", item["device"].name, item["label"](entry.value), entry.when.isoformat())
            item["arbiter"].set_base(entry.value, on_done=lambda e=entry, i=item, k=key: self._applied(i, k, e))

    def _applied(self, item: dict[str, Any], key: str, entry: Effective) -> None:
        self.w.state[key] = entry.key
        item["pending"] = None

    def status(self) -> dict[str, Any]:
        now, out = self.w.now(), {}
        for item in self.items:
            current, upcoming = item["schedule"].at(now), item["schedule"].next_after(now)
            out[f"schedule {item['device'].node}"] = {
                "name": item["device"].name,
                "in_force": current and {"since": current.when.isoformat(), "value": current.value},
                "next": upcoming and {"at": upcoming.when.isoformat(), "value": upcoming.value},
            }
        return out
