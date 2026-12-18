"""Smart plugs with energy monitoring (IKEA TOFSMYGGA): state, measurements and on/off.

* `PlugTracker` - folds attribute updates into per-plug state.
* `PlugService` - on / off / toggle.

Matter 1.3 energy clusters used (all optional - a plug that lacks one just shows "-"):
  OnOff                      0x0006  attribute 0  OnOff
  ElectricalPowerMeasurement 0x0090  attribute 4  Voltage (mV), 5 ActiveCurrent (mA), 8 ActivePower (mW)
  ElectricalEnergyMeasurement 0x0091 attribute 1  CumulativeEnergyImported ({"energy": mWh, ...})
This module speaks W, V, A and kWh.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .commands import ONOFF_CLUSTER, send_device_command
from .config import Config
from .device_config import PlugConfig
from .protocol import ELECTRICAL_ENERGY_CLUSTER, ELECTRICAL_POWER_CLUSTER
from .thermostat import CommandSender
from .tracking import FieldSpecs, FieldTracker, optional_bool, optional_number

log = logging.getLogger(__name__)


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


def _milli(value: Any) -> float | None:
    """mW / mV / mA -> W / V / A."""
    number = optional_number(value)
    return None if number is None else round(number / 1000, 3)


def _energy_kwh(value: Any) -> float | None:
    """CumulativeEnergyImported is a struct holding the energy in mWh (keyed by field name or tag)."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"not an energy measurement: {value!r}")
    milli_wh = optional_number(value.get("energy", value.get("0")))
    return None if milli_wh is None else round(milli_wh / 1_000_000, 6)


# (cluster, attribute) -> (state field, converter)
_FIELDS: FieldSpecs = {
    (ONOFF_CLUSTER, 0x0000): ("on", optional_bool),
    (ELECTRICAL_POWER_CLUSTER, 0x0004): ("voltage_v", _milli),
    (ELECTRICAL_POWER_CLUSTER, 0x0005): ("current_a", _milli),
    (ELECTRICAL_POWER_CLUSTER, 0x0008): ("power_w", _milli),
    (ELECTRICAL_ENERGY_CLUSTER, 0x0001): ("energy_kwh", _energy_kwh),
}


class PlugTracker(FieldTracker[PlugConfig, PlugState]):
    def __init__(self, config: Config) -> None:
        super().__init__(config.plugs, PlugState, _FIELDS)

    def _changed(self, device: PlugConfig, field: str, old: Any, value: Any) -> None:
        if field == "on":
            log.info("%s switched %s.", device.label, "on" if value else "off")
        else:
            log.debug("%s: %s %s -> %s", device.label, field, old, value)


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
