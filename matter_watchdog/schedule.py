"""Daily schedule: pure time logic, independent of everything else (any entry with a `time` works)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Protocol, TypeVar

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class _Timed(Protocol):
    @property
    def time(self) -> time: ...


E = TypeVar("E", bound=_Timed)


@dataclass(frozen=True, slots=True)
class ScheduleEntry:
    """Every day at `time` (local clock) the heating setpoint is set to `setpoint` degC."""

    time: time
    setpoint: float


@dataclass(frozen=True, slots=True)
class DailyTime:
    """Every day at `time` (local clock): a bare trigger time, usable with `last_due`."""

    time: time


def parse_time(value: object) -> time:
    if not isinstance(value, str) or not _HHMM.match(value):
        raise ValueError(f'expected "HH:MM", got {value!r}')
    return time.fromisoformat(value)


def last_due(entries: Iterable[E], since: datetime, now: datetime) -> E | None:
    """The most recent entry that became due after `since` up to and including `now`, if any."""
    best: E | None = None
    best_at: datetime | None = None
    for entry in entries:
        at = datetime.combine(now.date(), entry.time, tzinfo=now.tzinfo)
        if at > now:
            at -= timedelta(days=1)
        if since < at <= now and (best_at is None or at > best_at):
            best, best_at = entry, at
    return best
