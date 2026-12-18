"""Daily on/off schedules for plugs and on/off/colour/brightness schedules for lights.

Works like thermostat_schedule.py: per device every entry means "at HH:MM, every day, do X". The wall clock
is polled every `poll_interval` seconds, nothing is applied at startup, and a failed command is retried
every poll until it succeeds or a newer entry becomes due.

Plugs and windows: if a window has switched the plug off (see plug_window_control.py), a scheduled "on" is
remembered and happens when the windows close; a scheduled "off" cancels that restore.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Generic

from .config import Config
from .device_config import LightScheduleEntry, PlugScheduleEntry
from .errors import MatterError
from .lights import LightError, LightService
from .plugs import PlugError, PlugService
from .schedule import E, last_due
from .state_store import PlugStateMemory
from .tasks import KeyedTasks

log = logging.getLogger(__name__)

_TRANSIENT = (MatterError, OSError)  # OSError includes TimeoutError


@dataclass(frozen=True, slots=True)
class _Job(Generic[E]):
    node_id: int
    label: str
    entries: Sequence[E]
    apply: Callable[[E], Awaitable[None]]
    hopeless: type[Exception]  # a rejection that retrying cannot fix


class DeviceScheduler(Generic[E]):
    def __init__(self, jobs: Sequence[_Job[E]], *, now: Callable[[], datetime] = datetime.now,
                 poll_interval: float = 30.0) -> None:
        self._jobs = [j for j in jobs if j.entries]
        self._now = now
        self._poll_interval = poll_interval
        self._tasks: KeyedTasks[int] = KeyedTasks()

    @property
    def enabled(self) -> bool:
        return bool(self._jobs)

    def start(self) -> None:
        for job in self._jobs:
            self._tasks.start(job.node_id, self._run(job))

    async def aclose(self) -> None:
        await self._tasks.aclose()

    async def _run(self, job: _Job[E]) -> None:
        last = self._now()
        pending: E | None = None
        while True:
            await asyncio.sleep(self._poll_interval)
            now = self._now()
            if (due := last_due(job.entries, last, now)) is not None:
                log.info("%s: %s is due.", job.label, due.time.strftime("%H:%M"))
                pending = due
            last = now
            if pending is not None and await self._apply(job, pending):
                pending = None

    async def _apply(self, job: _Job[E], entry: E) -> bool:
        """True when finished (done, or hopeless); False to retry on the next poll."""
        try:
            await job.apply(entry)
        except job.hopeless as e:
            log.error("%s: cannot apply scheduled entry: %s - giving up.", job.label, e)
        except _TRANSIENT as e:
            log.error("%s: could not apply scheduled entry (will retry): %s", job.label, e)
            return False
        except Exception:
            log.exception("%s: unexpected error applying scheduled entry (will retry)", job.label)
            return False
        else:
            log.info("%s: scheduled entry applied.", job.label)
        return True


def plug_scheduler(
    config: Config, service: PlugService, memory: PlugStateMemory, **kwargs: Any
) -> DeviceScheduler[PlugScheduleEntry]:
    def applier(node_id: int) -> Callable[[PlugScheduleEntry], Awaitable[None]]:
        async def apply(entry: PlugScheduleEntry) -> None:
            if memory.was_on(node_id):  # a window switched it off and will switch it on again
                if entry.on:
                    return
                memory.clear(node_id)
            if entry.on:
                await service.on(node_id)
            else:
                await service.off(node_id)

        return apply

    return DeviceScheduler(
        [_Job(p.node_id, p.label, p.schedule, applier(p.node_id), PlugError) for p in config.plugs.values()],
        **kwargs,
    )


def light_scheduler(config: Config, service: LightService, **kwargs: Any) -> DeviceScheduler[LightScheduleEntry]:
    def applier(node_id: int) -> Callable[[LightScheduleEntry], Awaitable[None]]:
        async def apply(entry: LightScheduleEntry) -> None:
            setting = entry.setting
            if not entry.on:
                await service.off(node_id)
            elif setting is None:
                await service.on(node_id)
            else:  # one command after the other; each turns the light on
                if setting.color is not None:
                    await service.apply_preset(node_id, setting.color)
                if setting.brightness_percent is not None:
                    await service.set_brightness(node_id, setting.brightness_percent)

        return apply

    return DeviceScheduler(
        [_Job(light.node_id, light.label, light.schedule, applier(light.node_id), LightError)
         for light in config.lights.values()],
        **kwargs,
    )
