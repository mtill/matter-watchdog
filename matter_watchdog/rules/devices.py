"""Device handles for rules: current state as properties, commands as coroutines.

A handle wraps one configured device (`thermostats`, `lights`, `plugs` in the JSON config - that is
the inventory: node id, endpoint, limits). It has no logic of its own.

    th = w.thermostat(21)
    th.temperature            # degC as last reported, None if unknown
    await th.set_setpoint(18)

Commands raise the usual errors (`ThermostatError`, `LightError`, `PlugError`, `MatterError`, `OSError`);
rule handlers are isolated, so an uncaught one is logged and the daemon carries on.
"""

from __future__ import annotations

from ..lights import LightService, LightState, LightTracker
from ..plugs import PlugService, PlugState, PlugTracker
from ..thermostat import ThermostatService, ThermostatState, ThermostatTracker
from .ledger import WriteLedger

_LIGHT_FIELDS = ("on", "level", "mireds", "color_mode")


class RuleError(RuntimeError):
    """A rule asked for something that does not exist (unknown device, missing buzzer...)."""


class SensorHandle:
    """A contact sensor (door / window). Any node id works; it need not be in the JSON config."""

    kind = "sensor"

    def __init__(self, node_id: int, name: str, is_open: dict[int, bool]) -> None:
        self.node_id, self.name, self._open = node_id, name, is_open

    @property
    def is_open(self) -> bool | None:
        """True / False as last reported, None until the first report."""
        return self._open.get(self.node_id)

    @property
    def is_closed(self) -> bool | None:
        state = self.is_open
        return None if state is None else not state

    def __repr__(self) -> str:
        return f"<Sensor {self.node_id} {self.name!r} open={self.is_open}>"


class ThermostatHandle:
    kind = "thermostat"

    def __init__(
        self,
        node_id: int,
        name: str,
        service: ThermostatService,
        tracker: ThermostatTracker,
        ledger: WriteLedger | None = None,
    ) -> None:
        self.node_id, self.name = node_id, name
        self._service, self._tracker = service, tracker
        self._ledger = ledger

    @property
    def state(self) -> ThermostatState | None:
        return self._tracker.state(self.node_id)

    @property
    def temperature(self) -> float | None:
        return None if (s := self.state) is None else s.temperature

    @property
    def setpoint(self) -> float | None:
        """The setpoint the thermostat has or is about to have (own recent write, else the device's report)."""
        return self._service.current_setpoint(self.node_id)

    @property
    def mode(self) -> str | None:
        return None if (s := self.state) is None else s.mode_name

    @property
    def heating_demand(self) -> int | None:
        return None if (s := self.state) is None else s.heating_demand

    @property
    def allowed_range(self) -> tuple[float, float]:
        """(lowest, highest) setpoint: the configured limits narrowed by the device's own."""
        return self._service.allowed_range(self.node_id)

    @property
    def minimum(self) -> float:
        return self.allowed_range[0]

    async def set_setpoint(self, celsius: float) -> float:
        """Write the heating setpoint (validated, rounded to the step); returns the value sent."""
        if self._ledger is not None:
            self._ledger.expect("thermostat", self.node_id, ("heating_setpoint",), celsius, tolerance=0.5)
        return await self._service.set_heating_setpoint(self.node_id, celsius)

    def __repr__(self) -> str:
        return f"<Thermostat {self.node_id} {self.name!r} {self.temperature} -> {self.setpoint}>"


class LightHandle:
    kind = "light"

    def __init__(
        self, node_id: int, name: str, service: LightService, tracker: LightTracker, ledger: WriteLedger | None = None
    ) -> None:
        self.node_id, self.name = node_id, name
        self._service, self._tracker = service, tracker
        self._ledger = ledger

    def _expect(self, ttl: float = 15.0) -> None:
        if self._ledger is not None:
            self._ledger.expect("light", self.node_id, _LIGHT_FIELDS, ttl=ttl)

    @property
    def state(self) -> LightState | None:
        return self._tracker.state(self.node_id)

    @property
    def is_on(self) -> bool | None:
        return self._service.is_on(self.node_id)

    @property
    def brightness(self) -> int | None:
        """Percent 0-100 as last reported."""
        return None if (s := self.state) is None else s.brightness_percent

    @property
    def kelvin(self) -> int | None:
        return None if (s := self.state) is None else s.kelvin

    async def turn_on(self) -> None:
        self._expect()
        await self._service.on(self.node_id)

    async def turn_off(self) -> None:
        self._expect()
        await self._service.off(self.node_id)

    async def toggle(self) -> None:
        self._expect()
        await self._service.toggle(self.node_id)

    async def set_brightness(self, percent: float) -> None:
        """1-100 %; switches the light on."""
        self._expect()
        await self._service.set_brightness(self.node_id, percent)

    async def set_kelvin(self, kelvin: float) -> None:
        self._expect()
        await self._service.set_color_temperature(self.node_id, kelvin)

    async def set_rgb(self, rgb: str | tuple[int, int, int]) -> None:
        """`"#ff8800"` or `(255, 136, 0)`."""
        self._expect()
        await self._service.set_color(self.node_id, _rgb(rgb))

    async def apply(
        self,
        *,
        brightness: float | None = None,
        kelvin: float | None = None,
        rgb: str | tuple[int, int, int] | None = None,
    ) -> None:
        """Colour first, then brightness, one command after the other (a second command sent while the
        first is in flight can abort it). Switches the light on; with no arguments just that."""
        if kelvin is not None and rgb is not None:
            raise ValueError("give kelvin or rgb, not both")
        if kelvin is not None:
            await self.set_kelvin(kelvin)
        elif rgb is not None:
            await self.set_rgb(rgb)
        if brightness is not None:
            await self.set_brightness(brightness)
        elif kelvin is None and rgb is None:
            await self.turn_on()

    async def step_brightness(self, steps: int, step_percent: float = 5) -> None:
        """Notches brighter (> 0, switches on) or dimmer (< 0, stops at the minimum, never switches off)."""
        self._expect()
        await self._service.step_brightness(self.node_id, steps, step_percent)

    async def step_kelvin(self, steps: int, step_mireds: int = 15) -> None:
        """Notches cooler (> 0) or warmer (< 0)."""
        self._expect()
        await self._service.step_color_temperature(self.node_id, steps, step_mireds)

    async def start_dimming(self, up: bool, rate_percent_per_second: float = 40) -> None:
        """One Move command; end it with `stop_dimming()`."""
        self._expect(ttl=60.0)
        await self._service.start_dimming(self.node_id, up, rate_percent_per_second)

    async def stop_dimming(self) -> None:
        self._expect()
        await self._service.stop_dimming(self.node_id)

    def __repr__(self) -> str:
        return f"<Light {self.node_id} {self.name!r} on={self.is_on} {self.brightness}%>"


class PlugHandle:
    kind = "plug"

    def __init__(
        self, node_id: int, name: str, service: PlugService, tracker: PlugTracker, ledger: WriteLedger | None = None
    ) -> None:
        self.node_id, self.name = node_id, name
        self._service, self._tracker = service, tracker
        self._ledger = ledger

    def _expect(self, value: bool | None) -> None:
        if self._ledger is not None:
            self._ledger.expect("plug", self.node_id, ("on",), value)

    @property
    def state(self) -> PlugState | None:
        return self._tracker.state(self.node_id)

    @property
    def is_on(self) -> bool | None:
        return self._service.is_on(self.node_id)

    @property
    def power_w(self) -> float | None:
        return None if (s := self.state) is None else s.power_w

    @property
    def energy_kwh(self) -> float | None:
        return None if (s := self.state) is None else s.energy_kwh

    async def turn_on(self) -> None:
        self._expect(True)
        await self._service.on(self.node_id)

    async def turn_off(self) -> None:
        self._expect(False)
        await self._service.off(self.node_id)

    async def toggle(self) -> None:
        self._expect(None)
        await self._service.toggle(self.node_id)

    def __repr__(self) -> str:
        return f"<Plug {self.node_id} {self.name!r} on={self.is_on} {self.power_w} W>"


def _rgb(value: str | tuple[int, int, int]) -> tuple[int, int, int]:
    if isinstance(value, str):
        text = value.lstrip("#")
        if len(text) != 6:
            raise ValueError(f"expected an rgb colour like '#ff8800', got {value!r}")
        return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    r, g, b = value
    return r, g, b


__all__ = [
    "LightHandle",
    "PlugHandle",
    "RuleError",
    "SensorHandle",
    "ThermostatHandle",
]
