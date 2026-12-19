"""A weekly schedule: "from this time on the value is X". Pure data, no clock, no device.

    s = Schedule.parse([{"at": "20:00", "setpoint": 5.5}, {"at": "06:00", "setpoint": 18, "weekdays": [0, 1, 2, 3, 4]}],
                       value_key="setpoint")
    s.at(datetime.now())      # -> Effective(when=<the entry's time>, value=...) : what is in force *now*

Asking "what is in force now" (instead of "did a time just pass") is what makes a schedule survive a daemon
that was down at 20:00: the rule can see that an entry became effective that it has not applied yet.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from .settings import check_keys

_DAYS = {name: i for i, name in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))}


@dataclass(frozen=True, slots=True)
class Entry:
    at: time
    value: Any
    weekdays: frozenset[int] | None = None  # Mon=0 ... Sun=6; None = every day


@dataclass(frozen=True, slots=True)
class Effective:
    when: datetime  # the moment the entry took effect (a past or the current minute)
    value: Any

    @property
    def key(self) -> str:
        """Identity of this switch-over, time *and* value ("2026-12-19T20:00:00#5.5"): store it to know it was
        applied. Editing a value in the settings therefore makes it apply again; an unchanged entry never does."""
        return f"{self.when.isoformat()}#{self.value!r}"


class Schedule:
    def __init__(self, entries: Iterable[Entry] = ()) -> None:
        self.entries = tuple(entries)

    def __bool__(self) -> bool:
        return bool(self.entries)

    def __len__(self) -> int:
        return len(self.entries)

    def at(self, now: datetime) -> Effective | None:
        """The entry in force at `now`: the latest one that started at or before it (looks back a week)."""
        for back in range(8):
            day = now.date() - timedelta(days=back)
            started = [
                (datetime.combine(day, e.at, tzinfo=now.tzinfo), i, e)
                for i, e in enumerate(self.entries)
                if (e.weekdays is None or day.weekday() in e.weekdays)
            ]
            started = [s for s in started if s[0] <= now]
            if started:
                when, _, entry = max(started, key=lambda s: (s[0], s[1]))  # same minute: the later entry wins
                return Effective(when, entry.value)
        return None

    def next_after(self, now: datetime) -> Effective | None:
        """The next entry that will take effect after `now` (looks ahead a week)."""
        for ahead in range(8):
            day = now.date() + timedelta(days=ahead)
            coming = [
                (datetime.combine(day, e.at, tzinfo=now.tzinfo), i, e)
                for i, e in enumerate(self.entries)
                if (e.weekdays is None or day.weekday() in e.weekdays)
            ]
            coming = [c for c in coming if c[0] > now]
            if coming:
                when, _, entry = min(coming, key=lambda c: (c[0], -c[1]))
                return Effective(when, entry.value)
        return None

    @classmethod
    def parse(
        cls, raw: Any, *, value_key: str, convert: Callable[[Any], Any] = lambda v: v, where: str = "schedule"
    ) -> Schedule:
        """From JSON: a list of `{ "at": "HH:MM", <value_key>: ..., "weekdays": [0..6 | "mon".."sun"] }`.
        Each entry's value is `convert(entry[value_key])`."""
        return cls._parse(raw, (value_key,), lambda item: convert(item[value_key]), where, value_key)

    @classmethod
    def parse_dicts(
        cls,
        raw: Any,
        *,
        keys: tuple[str, ...],
        check: Callable[[dict[str, Any]], dict[str, Any]] = lambda d: d,
        where: str = "schedule",
    ) -> Schedule:
        """Entries with several values (a light's `on`, `brightness`, `kelvin`, `rgb`): the value is the dict
        of those present (at least one), passed through `check`, which validates / converts it (ValueError)."""
        return cls._parse(raw, keys, lambda item: check({k: item[k] for k in keys if k in item}), where, None)

    @classmethod
    def _parse(
        cls, raw: Any, keys: tuple[str, ...], make_value: Callable[[Mapping[str, Any]], Any], where: str, label: str | None
    ) -> Schedule:
        if raw is None:
            return cls()
        if not isinstance(raw, list):
            raise ValueError(f"{where}: expected a list of entries.")
        entries = []
        for i, item in enumerate(raw):
            here = f"{where}[{i}]"
            if not isinstance(item, Mapping):
                raise ValueError(f'{here}: expected an object like {{"at": "20:00", "{keys[0]}": ...}}.')
            check_keys(item, ("at", "weekdays", *keys), here)
            if "at" not in item:
                raise ValueError(f"{here}: needs 'at'.")
            if not any(k in item for k in keys):
                raise ValueError(f"{here}: needs {' or '.join(repr(k) for k in keys)}.")
            try:
                value = make_value(item)
            except (TypeError, ValueError) as e:
                raise ValueError(f"{here}.{label}: {e}" if label else f"{here}: {e}") from e
            entries.append(Entry(_parse_time(item["at"], f"{here}.at"), value, _parse_weekdays(item.get("weekdays"), here)))
        return cls(entries)


def _parse_time(value: Any, where: str) -> time:
    try:
        hours, minutes = str(value).split(":")
        return time(int(hours), int(minutes))
    except (ValueError, TypeError):
        raise ValueError(f'{where}: expected "HH:MM", got {value!r}.') from None


def _parse_weekdays(raw: Any, where: str) -> frozenset[int] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{where}.weekdays: expected a non-empty list (0-6 or mon..sun).")
    days = set()
    for item in raw:
        day = _DAYS.get(item[:3].lower()) if isinstance(item, str) else item
        if isinstance(day, bool) or not isinstance(day, int) or not 0 <= day <= 6:
            raise ValueError(f"{where}.weekdays: {item!r} is not a weekday (0 = Monday ... 6 = Sunday, or mon..sun).")
        days.add(day)
    return frozenset(days)
