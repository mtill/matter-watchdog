"""Thermostat support (Matter Thermostat cluster 0x0201, e.g. IKEA LILJEBAGGE).

* `ThermostatTracker` - folds attribute updates into per-node state, logs
  changes and hands them to a history recorder (history_recorder.py).
* `ThermostatService` - validated writes of the heating setpoint.

Matter encodes temperatures as int16 in 0.01 degC; this module speaks degC.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from time import monotonic
from typing import Any, Protocol

from .config import Config
from .history import HistoryStore
from .history_recorder import ThrottledRecorder
from .protocol import THERMOSTAT_CLUSTER, AttributeUpdate

log = logging.getLogger(__name__)

# Thermostat cluster attribute ids
ATTR_LOCAL_TEMPERATURE = 0x00
ATTR_ABS_MIN_HEAT_LIMIT = 0x03
ATTR_ABS_MAX_HEAT_LIMIT = 0x04
ATTR_PI_HEATING_DEMAND = 0x08
ATTR_OCCUPIED_HEATING_SETPOINT = 0x12
ATTR_MIN_HEAT_LIMIT = 0x15
ATTR_MAX_HEAT_LIMIT = 0x16
ATTR_SYSTEM_MODE = 0x1C

SYSTEM_MODES = {
    0: "off", 1: "auto", 3: "cool", 4: "heat", 5: "emergency heat",
    6: "precooling", 7: "fan only", 8: "dry", 9: "sleep",
}


class ThermostatError(RuntimeError):
    """A thermostat operation was rejected."""


@dataclass(frozen=True, slots=True)
class ThermostatState:
    node_id: int
    temperature: float | None = None
    heating_setpoint: float | None = None
    system_mode: int | None = None
    heating_demand: int | None = None  # percent
    abs_min: float | None = None
    abs_max: float | None = None
    min_limit: float | None = None
    max_limit: float | None = None

    @property
    def limits(self) -> tuple[float | None, float | None]:
        """Setpoint range reported by the device (user limits win over absolute ones)."""
        lo = self.min_limit if self.min_limit is not None else self.abs_min
        hi = self.max_limit if self.max_limit is not None else self.abs_max
        return lo, hi

    @property
    def mode_name(self) -> str | None:
        if self.system_mode is None:
            return None
        return SYSTEM_MODES.get(self.system_mode, f"mode {self.system_mode}")


def _centi(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"not a number: {value!r}")
    return round(value / 100, 2)


def _integer(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"not an integer: {value!r}")
    return value


# attribute id -> (state field, converter)
_FIELDS: dict[int, tuple[str, Callable[[Any], Any]]] = {
    ATTR_LOCAL_TEMPERATURE: ("temperature", _centi),
    ATTR_ABS_MIN_HEAT_LIMIT: ("abs_min", _centi),
    ATTR_ABS_MAX_HEAT_LIMIT: ("abs_max", _centi),
    ATTR_PI_HEATING_DEMAND: ("heating_demand", _integer),
    ATTR_OCCUPIED_HEATING_SETPOINT: ("heating_setpoint", _centi),
    ATTR_MIN_HEAT_LIMIT: ("min_limit", _centi),
    ATTR_MAX_HEAT_LIMIT: ("max_limit", _centi),
    ATTR_SYSTEM_MODE: ("system_mode", _integer),
}
_TRACED = {"temperature", "heating_setpoint", "system_mode", "heating_demand"}


class ThermostatTracker:
    def __init__(
        self,
        config: Config,
        history: HistoryStore | None = None,
        *,
        clock: Callable[[], float] = monotonic,
        now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
    ) -> None:
        self._nodes = config.thermostats
        self._recorder = (
            ThrottledRecorder(history, config.history_min_interval, clock=clock, now=now)
            if history is not None
            else None
        )
        self._states: dict[int, ThermostatState] = {}

    def state(self, node_id: int) -> ThermostatState | None:
        return self._states.get(node_id)

    def flush(self) -> None:
        """Write readings still held back by the history throttle (call on shutdown)."""
        if self._recorder is not None:
            self._recorder.flush()

    def handle_event(self, update: AttributeUpdate) -> None:
        node = self._nodes.get(update.node_id)
        if (
            node is None
            or update.cluster != THERMOSTAT_CLUSTER
            or update.endpoint != node.endpoint
            or update.attribute not in _FIELDS
        ):
            return

        field, convert = _FIELDS[update.attribute]
        try:
            value = convert(update.value)
        except ValueError as e:
            log.debug("Ignoring %s update for %s: %s", field, node.label, e)
            return

        state = self._states.get(node.node_id) or ThermostatState(node.node_id)
        old = getattr(state, field)
        if old == value:
            return
        self._states[node.node_id] = replace(state, **{field: value})

        if field in _TRACED:
            log.info("%s: %s %s -> %s", node.label, field, old, value)
            if self._recorder is not None and value is not None:
                self._recorder.record(node.node_id, node.name, field, value)


class CommandSender(Protocol):
    async def request(self, command: str, args: dict[str, Any] | None = None) -> Any: ...


class ThermostatService:
    def __init__(self, config: Config, sender: CommandSender, tracker: ThermostatTracker) -> None:
        self._nodes = config.thermostats
        self._sender = sender
        self._tracker = tracker

    def current_setpoint(self, node_id: int) -> float | None:
        """Last setpoint reported by the device, if known."""
        state = self._tracker.state(node_id)
        return state.heating_setpoint if state is not None else None

    def allowed_range(self, node_id: int) -> tuple[float, float]:
        """Settable range: configured limits narrowed by the device's own, on the step grid."""
        node = self._nodes.get(node_id)
        if node is None:
            raise ThermostatError(f"Node {node_id} is not a configured thermostat.")
        lo, hi = node.min_setpoint, node.max_setpoint
        state = self._tracker.state(node_id)
        if state is not None:
            dev_lo, dev_hi = state.limits
            if dev_lo is not None:
                lo = max(lo, dev_lo)
            if dev_hi is not None:
                hi = min(hi, dev_hi)
        step = node.setpoint_step
        lo = round(math.ceil(round(lo / step, 6)) * step, 2)   # round inwards so both ends are valid
        hi = round(math.floor(round(hi / step, 6)) * step, 2)
        if lo > hi:
            raise ThermostatError(
                f"No valid setpoint between {node.min_setpoint:g} and {node.max_setpoint:g} degC."
            )
        return lo, hi

    async def set_heating_setpoint(self, node_id: int, celsius: float) -> float:
        """Write the heating setpoint; returns the value actually sent.

        The value is rounded to the thermostat's step (0.5 degC by default, halves round up).
        """
        lo, hi = self.allowed_range(node_id)
        if isinstance(celsius, bool) or not lo <= celsius <= hi:
            raise ThermostatError(
                f"{celsius!r} degC is outside the allowed range {lo:g}-{hi:g} degC."
            )
        node = self._nodes[node_id]
        step = node.setpoint_step
        target = round(min(hi, max(lo, math.floor(celsius / step + 0.5) * step)), 2)
        await self._sender.request(
            "write_attribute",
            {
                "node_id": node_id,
                "attribute_path": f"{node.endpoint}/{THERMOSTAT_CLUSTER}/{ATTR_OCCUPIED_HEATING_SETPOINT}",
                "value": round(target * 100),
            },
        )
        log.info("%s: heating setpoint write accepted (%.2f degC).", node.label, target)
        return target
