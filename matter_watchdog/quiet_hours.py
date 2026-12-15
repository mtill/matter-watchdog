"""Pure time-window logic, independent of everything else."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@dataclass(frozen=True, slots=True)
class QuietHours:
    """A daily window [start, end) in which alarms must stay silent.

    The window may cross midnight (e.g. 22:00 -> 07:00).
    """

    start: time
    end: time

    @classmethod
    def parse(cls, value: Any) -> QuietHours:
        if (
            not isinstance(value, (list, tuple))
            or len(value) != 2
            or not all(isinstance(v, str) and _HHMM.match(v) for v in value)
        ):
            raise ValueError('expected ["HH:MM", "HH:MM"]')
        start, end = (time.fromisoformat(v) for v in value)
        if start == end:
            raise ValueError("start and end times must be different")
        return cls(start, end)

    def contains(self, clock: time) -> bool:
        if self.start < self.end:
            return self.start <= clock < self.end
        return clock >= self.start or clock < self.end

    def seconds_until_end(self, now: datetime) -> float:
        """Seconds until the window ends; 0 if `now` is outside the window."""
        if not self.contains(now.time()):
            return 0.0
        end = datetime.combine(now.date(), self.end, tzinfo=now.tzinfo)
        if end <= now:
            end += timedelta(days=1)
        return (end - now).total_seconds()
