"""Lower a thermostat while its window(s) are open, then restore it.

Per thermostat (see ThermostatConfig.window_sensors):

* a window counts as open if ANY assigned sensor is open;
* once open for `window_open_delay` seconds, the previous heating setpoint is
  remembered and the setpoint is set to the minimum temperature; that command
  is repeated every `window_repeat_interval` seconds;
* as soon as ALL assigned sensors are closed, the repetition stops and - if
  `window_restore` is enabled for the thermostat - the remembered setpoint is
  written back (retried every `window_repeat_interval` seconds until it
  succeeds, or until a window opens again). With `window_restore` disabled the
  thermostat simply stays at the minimum.

The remembered setpoint is persisted (see state_store.py), so a daemon restart
while a window is open does not lose it. At most one task runs per thermostat:
either the lowering loop or the restore.
"""

from __future__ import annotations

import asyncio
import logging

from .config import Config, ThermostatConfig
from .errors import MatterError
from .protocol import SensorEvent
from .state_store import SetpointMemory
from .tasks import KeyedTasks
from .thermostat import ThermostatError, ThermostatService

log = logging.getLogger(__name__)

_TRANSIENT = (MatterError, OSError)  # OSError includes TimeoutError


class WindowController:
    def __init__(
        self,
        config: Config,
        service: ThermostatService,
        memory: SetpointMemory | None = None,
        *,
        startup_grace: float = 3.0,
    ) -> None:
        self._service = service
        self._memory = memory if memory is not None else SetpointMemory()
        self._startup_grace = startup_grace
        self._thermostats = {t.node_id: t for t in config.thermostats.values() if t.window_sensors}
        self._by_sensor: dict[int, list[int]] = {}
        for thermostat in self._thermostats.values():
            for sensor_id in thermostat.window_sensors:
                self._by_sensor.setdefault(sensor_id, []).append(thermostat.node_id)

        self._open_sensors: dict[int, set[int]] = {tid: set() for tid in self._thermostats}
        self._tasks: KeyedTasks[int] = KeyedTasks()

        # A setpoint saved by an earlier run must not be restored once restoring is switched off.
        for thermostat in self._thermostats.values():
            if not thermostat.window_restore and self._memory.get(thermostat.node_id) is not None:
                log.info("Restore disabled for %s: dropping its saved setpoint.", thermostat.label)
                self._memory.clear(thermostat.node_id)

    @property
    def enabled(self) -> bool:
        return bool(self._thermostats)

    def handle_event(self, event: SensorEvent) -> None:
        for thermostat_id in self._by_sensor.get(event.node_id, ()):
            thermostat = self._thermostats[thermostat_id]
            was_open, is_open = self._track(thermostat_id, event)
            if is_open and not was_open:
                log.info("Window opened for %s (sensor %d).", thermostat.label, event.node_id)
                self._tasks.start(thermostat_id, self._lower_while_open(thermostat))
            elif was_open and not is_open:
                log.info("All windows closed for %s.", thermostat.label)
                self._on_all_closed(thermostat)
            elif self._restore_is_pending(thermostat_id, is_open):
                # Closed (e.g. reported after a restart) but a setpoint is still waiting to be
                # restored. Wait briefly: sibling sensors may still report "open" in the same sync.
                log.info("Restoring pending setpoint of %s.", thermostat.label)
                self._tasks.start(thermostat_id, self._restore(thermostat, grace=self._startup_grace))

    async def aclose(self) -> None:
        await self._tasks.aclose()

    # -- window state --------------------------------------------------------

    def _track(self, thermostat_id: int, event: SensorEvent) -> tuple[bool, bool]:
        """Record the sensor's state; returns (window was open, window is open)."""
        open_sensors = self._open_sensors[thermostat_id]
        was_open = bool(open_sensors)
        if event.is_closed:
            open_sensors.discard(event.node_id)
        else:
            open_sensors.add(event.node_id)
        return was_open, bool(open_sensors)

    def _restore_is_pending(self, thermostat_id: int, window_is_open: bool) -> bool:
        return (
            not window_is_open
            and thermostat_id not in self._tasks
            and self._memory.get(thermostat_id) is not None
        )

    def _on_all_closed(self, thermostat: ThermostatConfig) -> None:
        if thermostat.window_restore:
            self._tasks.start(thermostat.node_id, self._restore(thermostat, grace=0))
        else:
            log.info("Restore disabled for %s; leaving it at its current setpoint.", thermostat.label)
            self._tasks.cancel(thermostat.node_id)

    # -- window open: lower --------------------------------------------------

    async def _lower_while_open(self, thermostat: ThermostatConfig) -> None:
        await asyncio.sleep(thermostat.window_open_delay)
        if thermostat.window_restore:
            self._remember_previous(thermostat)
        log.warning(
            "Window open for %gs -> lowering %s to its minimum temperature.",
            thermostat.window_open_delay,
            thermostat.label,
        )
        while True:
            await self._lower(thermostat)
            await asyncio.sleep(thermostat.window_repeat_interval)

    def _remember_previous(self, thermostat: ThermostatConfig) -> None:
        if self._memory.get(thermostat.node_id) is not None:
            return  # already lowered earlier (or before a restart): keep the original value
        current = self._service.current_setpoint(thermostat.node_id)
        if current is None:
            log.warning(
                "Previous setpoint of %s is unknown; it cannot be restored when the window closes.",
                thermostat.label,
            )
            return
        self._memory.set(thermostat.node_id, current)
        log.info("Remembering previous setpoint of %s: %g degC.", thermostat.label, current)

    async def _lower(self, thermostat: ThermostatConfig) -> None:
        """One attempt; failures are logged and retried on the next interval."""
        try:
            minimum, _ = self._service.allowed_range(thermostat.node_id)
            await self._service.set_heating_setpoint(thermostat.node_id, minimum)
        except (ThermostatError, *_TRANSIENT) as e:
            log.error("Could not lower %s: %s", thermostat.label, e)
        except Exception:
            log.exception("Unexpected error lowering %s", thermostat.label)

    # -- window closed: restore ----------------------------------------------

    async def _restore(self, thermostat: ThermostatConfig, *, grace: float) -> None:
        if grace:
            await asyncio.sleep(grace)
        while (previous := self._memory.get(thermostat.node_id)) is not None:
            if await self._try_restore(thermostat, previous):
                return
            if self._memory.get(thermostat.node_id) == previous:  # failed: retry later
                await asyncio.sleep(thermostat.window_repeat_interval)
            # else: a newer value was remembered meanwhile (e.g. by the schedule): write it right away

    async def _try_restore(self, thermostat: ThermostatConfig, previous: float) -> bool:
        """True when finished (restored, or hopeless); False to retry (later, or at once if the value changed).

        The remembered value is only cleared if it is still `previous`: a schedule entry may have replaced
        it while the write was in flight, and that newer value must not be lost.
        """
        try:
            sent = await self._service.set_heating_setpoint(thermostat.node_id, previous)
        except ThermostatError as e:  # e.g. outside the configured range: retrying cannot help
            log.error("Cannot restore %s to %g degC: %s - giving up.", thermostat.label, previous, e)
            if self._memory.get(thermostat.node_id) != previous:
                return False
            self._memory.clear(thermostat.node_id)
            return True
        except _TRANSIENT as e:
            log.error("Could not restore %s (will retry): %s", thermostat.label, e)
            return False
        except Exception:
            log.exception("Unexpected error restoring %s (will retry)", thermostat.label)
            return False
        if self._memory.get(thermostat.node_id) != previous:
            log.info("%s: remembered setpoint changed during restore; writing the new one.", thermostat.label)
            return False
        self._memory.clear(thermostat.node_id)
        log.info("Windows closed -> %s restored to %g degC.", thermostat.label, sent)
        return True
