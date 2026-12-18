"""Set thermostats to configured temperatures at configured times of day.

Per thermostat (see ThermostatConfig.schedule) every entry means "at HH:MM, every day, set the heating
setpoint to X". The wall clock is polled every `poll_interval` seconds (not one long sleep), so DST
changes and clock adjustments cannot make an entry fire late. Nothing is applied at startup: the
thermostat keeps its setpoint until the next entry is due. A failed write is retried every poll until
it succeeds or a newer entry becomes due.

Windows: if a window has lowered the thermostat at that moment (see window_control.py), the scheduled
value is not written; it replaces the remembered setpoint instead, so it is what gets restored when the
window closes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime

from .config import Config, ThermostatConfig
from .errors import MatterError
from .schedule import ScheduleEntry, last_due
from .state_store import SetpointMemory
from .tasks import KeyedTasks
from .thermostat import ThermostatError, ThermostatService

log = logging.getLogger(__name__)

_TRANSIENT = (MatterError, OSError)  # OSError includes TimeoutError


class ThermostatScheduler:
    def __init__(
        self,
        config: Config,
        service: ThermostatService,
        memory: SetpointMemory,
        *,
        now: Callable[[], datetime] = datetime.now,
        poll_interval: float = 30.0,
    ) -> None:
        self._service = service
        self._memory = memory
        self._now = now
        self._poll_interval = poll_interval
        self._thermostats = [t for t in config.thermostats.values() if t.schedule]
        self._tasks: KeyedTasks[int] = KeyedTasks()

    @property
    def enabled(self) -> bool:
        return bool(self._thermostats)

    def start(self) -> None:
        for thermostat in self._thermostats:
            self._tasks.start(thermostat.node_id, self._run(thermostat))

    async def aclose(self) -> None:
        await self._tasks.aclose()

    async def _run(self, thermostat: ThermostatConfig) -> None:
        last = self._now()
        pending: ScheduleEntry | None = None
        while True:
            await asyncio.sleep(self._poll_interval)
            now = self._now()
            if (due := last_due(thermostat.schedule, last, now)) is not None:
                log.info("%s: %s is due -> %g degC.", thermostat.label, due.time.strftime("%H:%M"), due.setpoint)
                pending = due
            last = now
            if pending is not None and await self._apply(thermostat, pending):
                pending = None

    async def _apply(self, thermostat: ThermostatConfig, entry: ScheduleEntry) -> bool:
        """True when finished (done, or hopeless); False to retry on the next poll."""
        if self._memory.get(thermostat.node_id) is not None:
            log.info("%s: window open - %g degC will be applied when it closes.", thermostat.label, entry.setpoint)
            self._memory.set(thermostat.node_id, entry.setpoint)
            return True
        try:
            sent = await self._service.set_heating_setpoint(thermostat.node_id, entry.setpoint)
        except ThermostatError as e:  # e.g. outside the device's range: retrying cannot help
            log.error("%s: cannot apply %g degC: %s - giving up.", thermostat.label, entry.setpoint, e)
            return True
        except _TRANSIENT as e:
            log.error("%s: could not apply %g degC (will retry): %s", thermostat.label, entry.setpoint, e)
            return False
        except Exception:
            log.exception("%s: unexpected error applying %g degC (will retry)", thermostat.label, entry.setpoint)
            return False
        log.info("%s: scheduled setpoint %g degC applied.", thermostat.label, sent)
        return True
