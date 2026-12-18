"""Daily schedules: thermostat setpoints, plug on/off, light on/off/colour/brightness.

Per device every entry means "at HH:MM, every day, do X". The wall clock is polled every `poll_interval`
seconds (not one long sleep), so DST changes and clock adjustments cannot make an entry fire late. Nothing is
applied at startup: a device keeps its state until the next entry is due. A failed command is retried every poll
until it succeeds or a newer entry becomes due.

Windows: if a window holds the device back (see window_control.py / plug_window_control.py), nothing is sent.
Thermostat: the scheduled setpoint replaces the remembered one, so it is restored when the window closes.
Plug: a scheduled "on" is remembered and happens when the windows close; a scheduled "off" cancels the restore.
(With `restore_state` off a scheduled "on" is skipped while a window is open: it would be switched off again.)
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Generic

from .config import Config
from .device_config import LightScheduleEntry, PlugConfig, PlugScheduleEntry
from .plug_window_control import PlugWindowController
from .errors import MatterError
from .lights import LightError, LightService
from .plugs import PlugError, PlugService
from .schedule import E, ScheduleEntry, last_due
from .state_store import PlugStateMemory, SetpointMemory
from .tasks import KeyedTasks
from .thermostat import ThermostatError, ThermostatService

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


def thermostat_scheduler(
    config: Config, service: ThermostatService, memory: SetpointMemory, **kwargs: Any
) -> DeviceScheduler[ScheduleEntry]:
    def applier(node_id: int, label: str) -> Callable[[ScheduleEntry], Awaitable[None]]:
        async def apply(entry: ScheduleEntry) -> None:
            if memory.get(node_id) is not None:  # window open: restored when it closes
                log.info("%s: window open - %g degC will be applied when it closes.", label, entry.setpoint)
                memory.set(node_id, entry.setpoint)
                return
            sent = await service.set_heating_setpoint(node_id, entry.setpoint)
            log.info("%s: scheduled setpoint %g degC applied.", label, sent)

        return apply

    return DeviceScheduler(
        [_Job(t.node_id, t.label, t.schedule, applier(t.node_id, t.label), ThermostatError)
         for t in config.thermostats.values()],
        **kwargs,
    )


def plug_scheduler(
    config: Config,
    service: PlugService,
    memory: PlugStateMemory,
    windows: PlugWindowController | None = None,
    **kwargs: Any,
) -> DeviceScheduler[PlugScheduleEntry]:
    def applier(plug: PlugConfig) -> Callable[[PlugScheduleEntry], Awaitable[None]]:
        node_id = plug.node_id

        async def apply(entry: PlugScheduleEntry) -> None:
            # Held off by a window, or waiting to be switched on again after one.
            if memory.was_on(node_id) or (windows is not None and windows.is_open(node_id)):
                if plug.window_restore:
                    memory.remember_on(node_id) if entry.on else memory.clear(node_id)
                    return
                if entry.on:  # would only be switched off again
                    return
            if entry.on:
                await service.on(node_id)
            else:
                await service.off(node_id)

        return apply

    return DeviceScheduler(
        [_Job(p.node_id, p.label, p.schedule, applier(p), PlugError) for p in config.plugs.values()],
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
