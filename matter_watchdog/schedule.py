"""Daily thermostat schedule: pure time logic, independent of everything else."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, time, timedelta

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@dataclass(frozen=True, slots=True)
class ScheduleEntry:
    """Every day at `time` (local clock) the heating setpoint is set to `setpoint` degC."""

    time: time
    setpoint: float


def parse_time(value: object) -> time:
    if not isinstance(value, str) or not _HHMM.match(value):
        raise ValueError(f'expected "HH:MM", got {value!r}')
    return time.fromisoformat(value)


def last_due(entries: Iterable[ScheduleEntry], since: datetime, now: datetime) -> ScheduleEntry | None:
    """The most recent entry that became due after `since` up to and including `now`, if any."""
    best: ScheduleEntry | None = None
    best_at: datetime | None = None
    for entry in entries:
        at = datetime.combine(now.date(), entry.time, tzinfo=now.tzinfo)
        if at > now:
            at -= timedelta(days=1)
        if since < at <= now and (best_at is None or at > best_at):
            best, best_at = entry, at
    return best
