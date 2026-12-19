"""The small shared pieces of the rule engine: what a handler receives (`Change`), how handlers and timers are
stored (`Sub`, `Timer`), the rules' persistent `w.state` (`RuleState`), and a few helpers."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, TypeVar

from ..errors import MatterError
from ..state_store import StateFile

log = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])
T = TypeVar("T")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
TRANSIENT = (MatterError, OSError)  # device unreachable / timeout: worth retrying (OSError includes TimeoutError)
STATE_SECTION = "rules"


@dataclass(frozen=True, slots=True)
class Change:
    """A tracked device attribute changed (`@w.on_change`). `field` is a state field name:

    thermostat: temperature, heating_setpoint, system_mode, heating_demand, abs_min, abs_max, min_limit, max_limit
    light:      on, level, mireds, color_mode, min_mireds, max_mireds
    plug:       on, power_w, voltage_v, current_a, energy_kwh

    `source` tells the daemon's own writes ("rule") from somebody at the dial or the app ("external").
    """

    node_id: int
    name: str
    kind: str  # "thermostat" | "light" | "plug"
    field: str
    old: Any
    new: Any
    source: str = "external"  # "rule": a command of this daemon caused it; "external": dial, button, app


@dataclass(slots=True)
class Sub:
    source: str  # rule file the handler comes from
    decorator: str  # e.g. "on_sensor"
    fn: Callable[..., Any]
    match: Callable[[Any], bool]

    @property
    def label(self) -> str:
        return f"{self.source}.{getattr(self.fn, '__name__', '?')}"


@dataclass(slots=True)
class Timer:
    sub: Sub
    seconds: float | None = None  # every
    times: tuple[time, ...] = ()  # daily_at
    weekdays: frozenset[int] | None = None


class RuleState:
    """A small persistent dict for one rule file (JSON values, stored in `state_file`; survives restarts)."""

    def __init__(self, store: StateFile, data: dict[str, dict[str, Any]], namespace: str) -> None:
        self._store, self._all, self._ns = store, data, namespace

    @property
    def _mine(self) -> dict[str, Any]:
        return self._all.setdefault(self._ns, {})

    def get(self, key: str, default: Any = None) -> Any:
        return self._mine.get(key, default)

    def set(self, key: str, value: Any) -> None:
        json.dumps(value)  # TypeError now, not when the file is written
        self._mine[key] = value
        self._store.update(STATE_SECTION, self._all)

    def pop(self, key: str, default: Any = None) -> Any:
        if key not in self._mine:
            return default
        value = self._mine.pop(key)
        self._store.update(STATE_SECTION, self._all)
        return value

    def keys(self) -> list[str]:
        return list(self._mine)

    def __contains__(self, key: object) -> bool:
        return key in self._mine

    def __getitem__(self, key: str) -> Any:
        return self._mine[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.set(key, value)

    def __delitem__(self, key: str) -> None:
        if key not in self._mine:
            raise KeyError(key)
        self.pop(key)


async def retry(operation: Callable[[], Awaitable[T]], *, interval: float = 30.0, attempts: int | None = None) -> T:
    """Await `operation()` until it succeeds, waiting `interval` seconds after each transient failure
    (device unreachable, timeout). `attempts=None` retries forever. A rejected command (out of range,
    unknown device) is raised at once: retrying cannot help.

        await retry(lambda: plug.turn_on(), interval=30)
    """
    tries = 0
    while True:
        tries += 1
        try:
            return await operation()
        except TRANSIENT as e:
            if attempts is not None and tries >= attempts:
                raise
            log.warning("Attempt %d failed (%s); retrying in %gs.", tries, e, interval)
            await asyncio.sleep(interval)


def parse_time(value: object) -> time:
    if not isinstance(value, str) or not _HHMM.match(value):
        raise ValueError(f'expected "HH:MM", got {value!r}')
    return time.fromisoformat(value)


def due_between(times: Iterable[time], weekdays: frozenset[int] | None, since: datetime, now: datetime) -> bool:
    """True if one of the daily `times` (local clock) fell in (since, now] on an allowed weekday (Mon=0)."""
    for day in (now.date(), now.date() - timedelta(days=1)):
        for at_time in times:
            at = datetime.combine(day, at_time, tzinfo=now.tzinfo)
            if since < at <= now and (weekdays is None or at.weekday() in weekdays):
                return True
    return False


