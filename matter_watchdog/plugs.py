"""Smart plugs with energy monitoring (IKEA TOFSMYGGA): state, measurements and on/off.

* `PlugTracker` - folds attribute updates into per-plug state and records measurements.
* `PlugService` - on / off / toggle.

Matter 1.3 energy clusters used (all optional - a plug that lacks one just shows "-"):
  OnOff                      0x0006  attribute 0  OnOff
  ElectricalPowerMeasurement 0x0090  attribute 4  Voltage (mV), 5 ActiveCurrent (mA), 8 ActivePower (mW)
  ElectricalEnergyMeasurement 0x0091 attribute 1  CumulativeEnergyImported ({"energy": mWh, ...})
This module speaks W, V, A and kWh.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from time import monotonic
from typing import Any

from .commands import ONOFF_CLUSTER, send_device_command
from .config import Config
from .device_config import PlugConfig
from .history import HistoryStore
from .history_recorder import ThrottledRecorder
from .protocol import ELECTRICAL_ENERGY_CLUSTER, ELECTRICAL_POWER_CLUSTER, AttributeUpdate
from .thermostat import CommandSender

log = logging.getLogger(__name__)

# metrics written to the history; the on/off state is always recorded, measurements are throttled
PLUG_THROTTLED_METRICS = frozenset({"power_w", "voltage_v", "current_a", "energy_kwh"})


class PlugError(RuntimeError):
    """A plug operation was rejected."""


@dataclass(frozen=True, slots=True)
class PlugState:
    node_id: int
    on: bool | None = None
    power_w: float | None = None
    voltage_v: float | None = None
    current_a: float | None = None
    energy_kwh: float | None = None  # cumulative, since the plug was installed/reset


def _number(value: Any) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"not a number: {value!r}")
    return value


def _boolean(value: Any) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise ValueError(f"not a boolean: {value!r}")


def _milli(value: Any) -> float | None:
    """mW / mV / mA -> W / V / A."""
    number = _number(value)
    return None if number is None else round(number / 1000, 3)


def _energy_kwh(value: Any) -> float | None:
    """CumulativeEnergyImported is a struct holding the energy in mWh (keyed by field name or tag)."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"not an energy measurement: {value!r}")
    milli_wh = _number(value.get("energy", value.get("0")))
    return None if milli_wh is None else round(milli_wh / 1_000_000, 6)


# (cluster, attribute) -> (state field, converter)
_FIELDS: dict[tuple[int, int], tuple[str, Callable[[Any], Any]]] = {
    (ONOFF_CLUSTER, 0x0000): ("on", _boolean),
    (ELECTRICAL_POWER_CLUSTER, 0x0004): ("voltage_v", _milli),
    (ELECTRICAL_POWER_CLUSTER, 0x0005): ("current_a", _milli),
    (ELECTRICAL_POWER_CLUSTER, 0x0008): ("power_w", _milli),
    (ELECTRICAL_ENERGY_CLUSTER, 0x0001): ("energy_kwh", _energy_kwh),
}


class PlugTracker:
    def __init__(
        self,
        config: Config,
        history: HistoryStore | None = None,
        *,
        clock: Callable[[], float] = monotonic,
        now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
    ) -> None:
        self._plugs = config.plugs
        self._recorder = (
            ThrottledRecorder(
                history,
                config.plug_history_min_interval,
                throttled=PLUG_THROTTLED_METRICS,
                clock=clock,
                now=now,
            )
            if history is not None
            else None
        )
        self._states: dict[int, PlugState] = {}

    def state(self, node_id: int) -> PlugState | None:
        return self._states.get(node_id)

    def flush(self) -> None:
        """Write measurements still held back by the history throttle (call on shutdown)."""
        if self._recorder is not None:
            self._recorder.flush()

    def handle_event(self, update: AttributeUpdate) -> None:
        plug = self._plugs.get(update.node_id)
        spec = _FIELDS.get((update.cluster, update.attribute))
        if plug is None or update.endpoint != plug.endpoint or spec is None:
            return
        field, convert = spec
        try:
            value = convert(update.value)
        except ValueError as e:
            log.debug("Ignoring %s update for %s: %s", field, plug.label, e)
            return
        state = self._states.get(plug.node_id) or PlugState(plug.node_id)
        old = getattr(state, field)
        if old == value:
            return
        self._states[plug.node_id] = replace(state, **{field: value})

        if field == "on":
            log.info("%s switched %s.", plug.label, "on" if value else "off")
        else:
            log.debug("%s: %s %s -> %s", plug.label, field, old, value)
        if self._recorder is not None and value is not None:
            metric = "on" if field == "on" else field
            self._recorder.record(plug.node_id, plug.name, metric, int(value) if field == "on" else value)


class PlugService:
    def __init__(self, config: Config, sender: CommandSender, tracker: PlugTracker) -> None:
        self._plugs = config.plugs
        self._sender = sender
        self._tracker = tracker

    def is_on(self, node_id: int) -> bool | None:
        """The last known on/off state, None if not known."""
        state = self._tracker.state(node_id)
        return None if state is None else state.on

    async def on(self, node_id: int) -> None:
        await self._command(node_id, "On")

    async def off(self, node_id: int) -> None:
        await self._command(node_id, "Off")

    async def toggle(self, node_id: int) -> None:
        await self._command(node_id, "Toggle")

    def _plug(self, node_id: int) -> PlugConfig:
        plug = self._plugs.get(node_id)
        if plug is None:
            raise PlugError(f"Node {node_id} is not a configured plug.")
        return plug

    async def _command(self, node_id: int, name: str) -> None:
        plug = self._plug(node_id)
        await send_device_command(self._sender, plug.node_id, plug.endpoint, ONOFF_CLUSTER, name)
