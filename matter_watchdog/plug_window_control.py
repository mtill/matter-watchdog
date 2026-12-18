"""Switch a plug off while its window(s) are open, then switch it on again.

Works like window_control.py does for thermostats. Per plug (see PlugConfig.window_sensors):

* a window counts as open if ANY assigned sensor is open;
* once open for `window_open_delay` seconds, the plug is switched off; that command is repeated
  every `window_repeat_interval` seconds (so a plug switched on by hand meanwhile is switched off
  again). If the plug was on, that is remembered;
* as soon as ALL assigned sensors are closed, the repetition stops and - if `window_restore` is
  enabled for the plug and it was on before - it is switched on again (retried every
  `window_repeat_interval` seconds until it succeeds, or until a window opens again). A plug that
  was already off stays off. With `window_restore` disabled the plug simply stays off.

"Was on" is persisted (see state_store.py), so a daemon restart while a window is open does not
lose it. At most one task runs per plug: either the switching-off loop or the restore.
"""

from __future__ import annotations

import asyncio
import logging

from .config import Config
from .device_config import PlugConfig
from .errors import MatterError
from .plugs import PlugError, PlugService
from .protocol import SensorEvent
from .state_store import PlugStateMemory
from .tasks import KeyedTasks

log = logging.getLogger(__name__)

_TRANSIENT = (MatterError, OSError)  # OSError includes TimeoutError


class PlugWindowController:
    def __init__(
        self,
        config: Config,
        service: PlugService,
        memory: PlugStateMemory | None = None,
        *,
        startup_grace: float = 3.0,
    ) -> None:
        self._service = service
        self._memory = memory if memory is not None else PlugStateMemory()
        self._startup_grace = startup_grace
        self._plugs = {p.node_id: p for p in config.plugs.values() if p.window_sensors}
        self._by_sensor: dict[int, list[int]] = {}
        for plug in self._plugs.values():
            for sensor_id in plug.window_sensors:
                self._by_sensor.setdefault(sensor_id, []).append(plug.node_id)

        self._open_sensors: dict[int, set[int]] = {pid: set() for pid in self._plugs}
        self._tasks: KeyedTasks[int] = KeyedTasks()

        # A state saved by an earlier run must not be restored once restoring is switched off.
        for plug in self._plugs.values():
            if not plug.window_restore and self._memory.was_on(plug.node_id):
                log.info("Restore disabled for %s: dropping its saved state.", plug.label)
                self._memory.clear(plug.node_id)

    @property
    def enabled(self) -> bool:
        return bool(self._plugs)

    def is_open(self, node_id: int) -> bool:
        """True while any window of this plug is open."""
        return bool(self._open_sensors.get(node_id))

    def handle_event(self, event: SensorEvent) -> None:
        for plug_id in self._by_sensor.get(event.node_id, ()):
            plug = self._plugs[plug_id]
            was_open, is_open = self._track(plug_id, event)
            if is_open and not was_open:
                log.info("Window opened for %s (sensor %d).", plug.label, event.node_id)
                self._tasks.start(plug_id, self._switch_off_while_open(plug))
            elif was_open and not is_open:
                log.info("All windows closed for %s.", plug.label)
                self._on_all_closed(plug)
            elif self._restore_is_pending(plug_id, is_open):
                # Closed (e.g. reported after a restart) but a plug is still waiting to be switched
                # on again. Wait briefly: sibling sensors may still report "open" in the same sync.
                log.info("Restoring pending state of %s.", plug.label)
                self._tasks.start(plug_id, self._restore(plug, grace=self._startup_grace))

    async def aclose(self) -> None:
        await self._tasks.aclose()

    # -- window state --------------------------------------------------------

    def _track(self, plug_id: int, event: SensorEvent) -> tuple[bool, bool]:
        """Record the sensor's state; returns (window was open, window is open)."""
        open_sensors = self._open_sensors[plug_id]
        was_open = bool(open_sensors)
        if event.is_closed:
            open_sensors.discard(event.node_id)
        else:
            open_sensors.add(event.node_id)
        return was_open, bool(open_sensors)

    def _restore_is_pending(self, plug_id: int, window_is_open: bool) -> bool:
        return not window_is_open and plug_id not in self._tasks and self._memory.was_on(plug_id)

    def _on_all_closed(self, plug: PlugConfig) -> None:
        if plug.window_restore:
            self._tasks.start(plug.node_id, self._restore(plug, grace=0))
        else:
            log.info("Restore disabled for %s; leaving it as it is.", plug.label)
            self._tasks.cancel(plug.node_id)

    # -- window open: switch off ---------------------------------------------

    async def _switch_off_while_open(self, plug: PlugConfig) -> None:
        await asyncio.sleep(plug.window_open_delay)
        if plug.window_restore:
            self._remember_previous(plug)
        log.warning("Window open for %gs -> switching %s off.", plug.window_open_delay, plug.label)
        while True:
            await self._switch_off(plug)
            await asyncio.sleep(plug.window_repeat_interval)

    def _remember_previous(self, plug: PlugConfig) -> None:
        if self._memory.was_on(plug.node_id):
            return  # already switched off earlier (or before a restart): keep the original state
        is_on = self._service.is_on(plug.node_id)
        if is_on is None:
            log.warning(
                "State of %s is unknown; it cannot be switched on again when the window closes.", plug.label
            )
        elif is_on:
            self._memory.remember_on(plug.node_id)
            log.info("Remembering that %s was on.", plug.label)

    async def _switch_off(self, plug: PlugConfig) -> None:
        """One attempt; failures are logged and retried on the next interval."""
        try:
            await self._service.off(plug.node_id)
        except (PlugError, *_TRANSIENT) as e:
            log.error("Could not switch %s off: %s", plug.label, e)
        except Exception:
            log.exception("Unexpected error switching %s off", plug.label)

    # -- window closed: restore ----------------------------------------------

    async def _restore(self, plug: PlugConfig, *, grace: float) -> None:
        if grace:
            await asyncio.sleep(grace)
        while self._memory.was_on(plug.node_id):
            if await self._try_restore(plug):
                return
            await asyncio.sleep(plug.window_repeat_interval)

    async def _try_restore(self, plug: PlugConfig) -> bool:
        """True when finished (restored, or hopeless); False to retry later."""
        try:
            await self._service.on(plug.node_id)
        except PlugError as e:  # e.g. no longer a configured plug: retrying cannot help
            log.error("Cannot switch %s on again: %s - giving up.", plug.label, e)
            self._memory.clear(plug.node_id)
            return True
        except _TRANSIENT as e:
            log.error("Could not switch %s on again (will retry): %s", plug.label, e)
            return False
        except Exception:
            log.exception("Unexpected error switching %s on again (will retry)", plug.label)
            return False
        self._memory.clear(plug.node_id)
        log.info("Windows closed -> %s switched on again.", plug.label)
        return True
