"""Devices: a declarative table of the attributes they track, plus the commands they accept.

A device folds the `Attr` events of its node into `device.v` (field -> value) and reports each real change.
Any tracked field also reads as an attribute (`heater.temperature`). Commands go through `link.request`, so the
same classes serve the daemon and the one-shot CLI.

`get() / put(value) / same(a, b)` is what the arbiter needs: read the controlled value, write it, compare.
"""

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple, Protocol

from .errors import DeviceError
from .wire import Attr

ONOFF, LEVEL, COLOR, POWER_SOURCE, BOOLEAN_STATE = 0x0006, 0x0008, 0x0300, 0x002F, 0x0045
THERMOSTAT, ELECTRICAL_POWER, ELECTRICAL_ENERGY = 0x0201, 0x0090, 0x0091


# -- converters: raw attribute -> value. A ValueError means "ignore this report". ---------------------------------

def _typed(kind: type | tuple[type, ...], scale: float | None = None) -> Callable[[Any], Any]:
    def convert(v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, bool) != (kind is bool) or not isinstance(v, kind):
            raise ValueError(f"unexpected value {v!r}")
        return v if scale is None else round(v / scale, 3)
    return convert


_bool, _int, _num = _typed(bool), _typed(int), _typed((int, float))
_centi, _milli = _typed((int, float), 100), _typed((int, float), 1000)


def _half_percent(v: Any) -> float | None:
    n = _num(v)
    if n is not None and not 0 <= n <= 200:
        raise ValueError(f"not a battery level: {v!r}")
    return None if n is None else n / 2


def _charge_level(v: Any) -> int | None:  # 0 ok, 1 warning, 2 critical
    if v is not None and (_int(v) not in (0, 1, 2)):
        raise ValueError(f"not a charge level: {v!r}")
    return v


def _energy_kwh(v: Any) -> float | None:  # CumulativeEnergyImported is a struct holding mWh
    if v is None:
        return None
    if not isinstance(v, dict):
        raise ValueError(f"not an energy measurement: {v!r}")
    mwh = _num(v.get("energy", v.get("0")))
    return None if mwh is None else round(mwh / 1_000_000, 6)


class F(NamedTuple):
    """One tracked attribute."""

    cluster: int
    attr: int
    convert: Callable[[Any], Any]
    any_endpoint: bool = False  # whichever endpoint of the node reports it (battery, contact state)


BATTERY = {
    "battery_percent": F(POWER_SOURCE, 0x0C, _half_percent, True),
    "battery_level": F(POWER_SOURCE, 0x0E, _charge_level, True),
    "battery_replace": F(POWER_SOURCE, 0x0F, _bool, True),
}


@dataclass(frozen=True, slots=True)
class Change:
    """A tracked value changed (or was reported for the first time: `old` is None)."""

    device: "Device"
    field: str
    old: Any
    new: Any
    snapshot: bool = False  # from a state re-sync after a connect or reload, not a live report
    source: str = "external"  # "rule": our own command coming back; "external": hand, app, ...

    @property
    def node_id(self) -> int:
        return self.device.node


class Ledger:
    """Who changed it? Our commands are noted *before* they are sent; a report that matches one (same field, value
    within tolerance, within `ttl` seconds) is ours, anything else is somebody else's."""

    def __init__(self, now: Callable[[], float] = time.monotonic, ttl: float = 15.0) -> None:
        self._now, self._ttl = now, ttl
        self._open: list[tuple[float, int, str, Any, float]] = []

    def expect(self, node: int, field: str, value: Any = None, tolerance: float = 0.0) -> None:
        self._open.append((self._now() + self._ttl, node, field, value, tolerance))

    def consume(self, node: int, field: str, new: Any) -> bool:
        now = self._now()
        self._open = [e for e in self._open if e[0] > now]
        for entry in self._open:
            _, n, f, value, tolerance = entry
            if (n, f) != (node, field):
                continue
            numeric = all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (value, new))
            if value is None or (abs(value - new) <= tolerance if numeric else value == new):
                if value is not None:
                    self._open.remove(entry)  # a value-exact expectation explains one report only
                return True
        return False


class Link(Protocol):
    async def request(self, command: str, args: dict[str, Any] | None = None) -> Any: ...


class Device:
    kind = "device"
    FIELDS: Mapping[str, F] = {}
    TRACE: frozenset[str] = frozenset()  # changes worth an info line in the log
    QUIET: frozenset[str] = frozenset()  # too chatty for the history
    CONTROLS: frozenset[str] = frozenset()  # the fields `get()` is made of: a change of one is a change of the controlled value

    def __init__(self, node: int, name: str, link: Link, ledger: Ledger | None = None,
                 endpoint: int | None = 1, **options: Any) -> None:
        self.node, self.name, self.link, self.ledger, self.endpoint = node, name, link, ledger, endpoint
        self.options = options
        self.fields: dict[str, F] = {**self.FIELDS, **BATTERY}
        self.v: dict[str, Any] = {}

    def __getattr__(self, name: str) -> Any:  # tracked fields read as attributes
        d = self.__dict__
        if name in d.get("fields", ()):
            return d["v"].get(name)
        raise AttributeError(name)

    def __repr__(self) -> str:
        return f"<{self.kind} {self.node} {self.name!r}>"

    @property
    def node_id(self) -> int:
        return self.node

    def take(self, a: Attr, field: str) -> Change | None:
        """Fold one report into the state; returns the change it made, if any."""
        f = self.fields[field]
        if not f.any_endpoint and self.endpoint not in (None, a.ep):
            return None
        try:
            new = f.convert(a.value)
        except ValueError:
            return None
        old = self.v.get(field)
        if new == old:
            return None
        self.v[field] = new
        return Change(self, field, old, new, a.snapshot)

    def summary(self) -> str:
        return ", ".join(f"{k}={v}" for k, v in self.v.items() if v is not None and not k.startswith("battery")) or "-"

    async def command(self, cluster: int, name: str, **payload: Any) -> None:
        await self.link.request("device_command", {
            "node_id": self.node, "endpoint_id": self.endpoint, "cluster_id": cluster,
            "command_name": name, "payload": payload,
        })

    def expect(self, *fields: str, value: Any = None, tolerance: float = 0.0) -> None:
        if self.ledger:
            for field in fields:
                self.ledger.expect(self.node, field, value, tolerance)

    # -- what the arbiter needs ------------------------------------------------------------------
    def get(self) -> Any:
        raise NotImplementedError(f"{self.kind} cannot be arbitrated")

    async def put(self, target: Any) -> None:
        raise NotImplementedError(f"{self.kind} cannot be arbitrated")

    def same(self, current: Any, target: Any) -> bool:
        return bool(current == target)


class Sensor(Device):
    """A contact sensor (door, window). Any node id works, the config is optional."""

    kind = "sensor"
    FIELDS = {"closed": F(BOOLEAN_STATE, 0, _bool, True)}

    @property
    def is_closed(self) -> bool | None:
        return self.v.get("closed")

    @property
    def is_open(self) -> bool | None:
        return None if self.is_closed is None else not self.is_closed

    def summary(self) -> str:
        return {None: "-", True: "closed", False: "OPEN"}[self.is_closed]


class Hygrometer(Device):
    """A Bluetooth thermometer / hygrometer (see ble.py)."""

    kind = "hygrometer"
    FIELDS = {"temperature": F(0x0402, 0, _centi), "humidity": F(0x0405, 0, _centi)}
    QUIET = frozenset({"temperature", "humidity"})  # recorded as CSV (rules/climate.py), too chatty for the history

    def __init__(self, *args: Any, address: str = "", color: str | None = None, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.address, self.color = address, color

    def summary(self) -> str:
        if self.temperature is None or self.humidity is None:
            return "-"
        return f"{self.temperature:g} C, {self.humidity:g}%"


class Remote(Device):
    """A remote: only its button events matter (see gestures.py)."""

    kind = "remote"

    def summary(self) -> str:
        return "-"


class Thermostat(Device):
    kind = "thermostat"
    FIELDS = {
        "temperature": F(THERMOSTAT, 0x00, _centi), "abs_min": F(THERMOSTAT, 0x03, _centi),
        "abs_max": F(THERMOSTAT, 0x04, _centi), "demand": F(THERMOSTAT, 0x08, _int),
        "setpoint": F(THERMOSTAT, 0x12, _centi), "min_limit": F(THERMOSTAT, 0x15, _centi),
        "max_limit": F(THERMOSTAT, 0x16, _centi), "mode": F(THERMOSTAT, 0x1C, _int),
    }
    TRACE = frozenset({"temperature", "setpoint", "mode", "demand"})
    CONTROLS = frozenset({"setpoint"})
    MODES = {0: "off", 1: "auto", 3: "cool", 4: "heat", 5: "emergency heat", 6: "precooling", 7: "fan only", 8: "dry", 9: "sleep"}
    RECENT = 15.0  # seconds during which our own write counts as "the setpoint", until the device reports it

    def __init__(self, *args: Any, min: float = 5.0, max: float = 30.0, step: float = 0.5, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.cfg_min, self.cfg_max, self.step = min, max, step
        self._written: tuple[float, float] | None = None
        self.sent: float | None = None  # the last setpoint we wrote, however long ago

    def take(self, a: Attr, field: str) -> Change | None:
        if field == "setpoint" and self.endpoint in (None, a.ep):
            self._written = None  # the device's own report supersedes our write
        return super().take(a, field)

    @property
    def setpoint(self) -> float | None:  # type: ignore[override]
        """What the thermostat has or is about to have: our own recent write, else its report."""
        if self._written and time.monotonic() - self._written[1] < self.RECENT:
            return self._written[0]
        return self.v.get("setpoint")

    @property
    def mode_name(self) -> str | None:
        return None if self.mode is None else self.MODES.get(self.mode, f"mode {self.mode}")

    @property
    def limits(self) -> tuple[float, float]:
        """Settable range: the configured limits narrowed by the device's own, on the step grid."""
        lo, hi = self.cfg_min, self.cfg_max
        if (device_lo := self.min_limit if self.min_limit is not None else self.abs_min) is not None:
            lo = max(lo, device_lo)
        if (device_hi := self.max_limit if self.max_limit is not None else self.abs_max) is not None:
            hi = min(hi, device_hi)
        lo = round(math.ceil(round(lo / self.step, 6)) * self.step, 2)  # round inwards: both ends valid
        hi = round(math.floor(round(hi / self.step, 6)) * self.step, 2)
        if lo > hi:
            raise DeviceError(f"{self.name}: no valid setpoint between {self.cfg_min:g} and {self.cfg_max:g} degC")
        return lo, hi

    @property
    def minimum(self) -> float:
        return self.limits[0]

    async def set_setpoint(self, celsius: float) -> float:
        """Write the heating setpoint (checked against the limits, rounded to the step); returns what was sent."""
        lo, hi = self.limits
        if isinstance(celsius, bool) or not lo <= celsius <= hi:
            raise DeviceError(f"{self.name}: {celsius!r} degC is outside the allowed range {lo:g}-{hi:g} degC")
        target = round(min(hi, max(lo, math.floor(celsius / self.step + 0.5) * self.step)), 2)
        self.expect("setpoint", value=target, tolerance=0.5)
        self.sent = target  # before the request: the report can arrive before the response does
        await self.link.request("write_attribute", {
            "node_id": self.node, "attribute_path": f"{self.endpoint}/{THERMOSTAT}/{0x12}", "value": round(target * 100)})
        self._written = (target, time.monotonic())
        return target

    def summary(self) -> str:
        def show(x: float | None, unit: str = "") -> str:
            return "-" if x is None else f"{x:g}{unit}"
        return (f"{show(self.temperature, ' C')} now, setpoint {show(self.setpoint, ' C')}, "
                f"mode {self.mode_name or '-'}, demand {show(self.demand, '%')}")

    def get(self) -> float | None:
        return self.setpoint

    async def put(self, target: float) -> None:
        await self.set_setpoint(target)

    def same(self, current: float, target: float) -> bool:
        return abs(current - target) < 0.05  # the device reports 0.01 degC steps


class Plug(Device):
    kind = "plug"
    FIELDS = {
        "on": F(ONOFF, 0, _bool), "voltage_v": F(ELECTRICAL_POWER, 4, _milli), "current_a": F(ELECTRICAL_POWER, 5, _milli),
        "power_w": F(ELECTRICAL_POWER, 8, _milli), "energy_kwh": F(ELECTRICAL_ENERGY, 1, _energy_kwh),
    }
    QUIET = frozenset({"voltage_v", "current_a", "power_w", "energy_kwh"})
    CONTROLS = frozenset({"on"})

    @property
    def is_on(self) -> bool | None:
        return self.v.get("on")

    async def turn_on(self) -> None:
        await self._switch("On")

    async def turn_off(self) -> None:
        await self._switch("Off")

    async def toggle(self) -> None:
        await self._switch("Toggle")

    async def _switch(self, name: str) -> None:
        self.expect("on")
        await self.command(ONOFF, name)

    def summary(self) -> str:
        if self.is_on is None:
            return "-"
        return "off" if not self.is_on else "on" + (f", {self.power_w:g} W" if self.power_w is not None else "")

    def get(self) -> bool | None:
        return self.is_on

    async def put(self, target: bool) -> None:
        await (self.turn_on() if target else self.turn_off())


def kelvin_to_mireds(kelvin: float) -> int:
    return round(1_000_000 / kelvin)


def mireds_to_kelvin(mireds: float) -> int:
    return round(1_000_000 / mireds)


def rgb_to_xy(red: int, green: int, blue: int) -> tuple[int, int]:
    """sRGB -> CIE xy, scaled as ColorControl wants it (x * 65536, at most 65279)."""
    def linear(c: int) -> float:
        c /= 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = linear(red), linear(green), linear(blue)
    x = 0.4124564 * r + 0.3575761 * g + 0.1804375 * b
    y = 0.2126729 * r + 0.7151522 * g + 0.0721750 * b
    z = 0.0193339 * r + 0.1191920 * g + 0.9503041 * b
    if x + y + z == 0:  # black: any xy will do
        return 0, 0
    return min(65279, round(x / (x + y + z) * 65536)), min(65279, round(y / (x + y + z) * 65536))


class Light(Device):
    kind = "light"
    FIELDS = {
        "on": F(ONOFF, 0, _bool), "level": F(LEVEL, 0, _int), "mireds": F(COLOR, 7, _int),
        "min_mireds": F(COLOR, 0x400B, _int), "max_mireds": F(COLOR, 0x400C, _int),
    }
    CONTROLS = frozenset({"on", "level", "mireds"})
    MAX_LEVEL, TRANSITION = 254, 2  # transition: tenths of a second
    NO_OPTIONS = {"optionsMask": 0, "optionsOverride": 0}

    def __init__(self, *args: Any, min: int = 2200, max: int = 6500, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.cfg_min, self.cfg_max = min, max

    @property
    def is_on(self) -> bool | None:
        return self.v.get("on")

    @property
    def brightness(self) -> int | None:
        return None if self.level is None else round(self.level * 100 / self.MAX_LEVEL)

    @property
    def kelvin(self) -> int | None:
        return mireds_to_kelvin(self.mireds) if self.mireds else None

    async def _cmd(self, cluster: int, name: str, **payload: Any) -> None:
        self.expect("on", "level", "mireds")
        await self.command(cluster, name, **payload, **self.NO_OPTIONS)

    async def turn_on(self) -> None:
        await self._cmd(ONOFF, "On")

    async def turn_off(self) -> None:
        await self._cmd(ONOFF, "Off")

    async def toggle(self) -> None:
        await self._cmd(ONOFF, "Toggle")

    async def set_brightness(self, percent: float) -> None:
        """1-100 %; switches the light on."""
        if not 1 <= percent <= 100:
            raise DeviceError(f"{self.name}: brightness must be between 1 and 100 %, got {percent!r}")
        level = max(1, round(percent / 100 * self.MAX_LEVEL))
        await self._cmd(LEVEL, "MoveToLevelWithOnOff", level=level, transitionTime=self.TRANSITION)

    async def step_brightness(self, steps: int, percent: float = 5) -> None:
        """`steps` notches brighter (> 0, switches on) or dimmer (< 0, stops at the minimum)."""
        if steps:
            size = min(self.MAX_LEVEL, abs(steps) * max(1, round(self.MAX_LEVEL * percent / 100)))
            await self._cmd(LEVEL, "StepWithOnOff" if steps > 0 else "Step",
                            stepMode=0 if steps > 0 else 1, stepSize=size, transitionTime=self.TRANSITION)

    async def start_dimming(self, up: bool, percent_per_second: float = 20) -> None:
        """One Move command that runs until `stop_dimming` (far less Thread traffic than many steps)."""
        rate = max(1, min(self.MAX_LEVEL, round(self.MAX_LEVEL * percent_per_second / 100)))
        await self._cmd(LEVEL, "MoveWithOnOff" if up else "Move", moveMode=0 if up else 1, rate=rate)

    async def stop_dimming(self) -> None:
        await self._cmd(LEVEL, "Stop")

    async def set_kelvin(self, kelvin: float) -> None:
        coolest, warmest = kelvin_to_mireds(self.cfg_max), kelvin_to_mireds(self.cfg_min)
        coolest, warmest = max(coolest, self.min_mireds or coolest), min(warmest, self.max_mireds or warmest)
        if coolest > warmest:
            raise DeviceError(f"{self.name}: no valid colour temperature range")
        await self._on_if_needed()
        mireds = min(warmest, max(coolest, kelvin_to_mireds(kelvin)))
        await self._cmd(COLOR, "MoveToColorTemperature", colorTemperatureMireds=mireds, transitionTime=self.TRANSITION)

    async def set_rgb(self, rgb: str | tuple[int, int, int]) -> None:
        x, y = rgb_to_xy(*(rgb if isinstance(rgb, (tuple, list)) else bytes.fromhex(rgb.lstrip("#"))))
        await self._on_if_needed()
        await self._cmd(COLOR, "MoveToColor", colorX=x, colorY=y, transitionTime=self.TRANSITION)

    async def _on_if_needed(self) -> None:
        if self.is_on is not True:  # unknown counts as off: On is harmless when already on
            await self.turn_on()

    async def apply(self, brightness: float | None = None, kelvin: float | None = None, rgb: str | None = None) -> None:
        """Switch on with any of brightness, white (kelvin) or colour (rgb)."""
        if brightness is not None:
            await self.set_brightness(brightness)
        if kelvin is not None:
            await self.set_kelvin(kelvin)
        elif rgb is not None:
            await self.set_rgb(rgb)
        elif brightness is None:
            await self.turn_on()

    def summary(self) -> str:
        if self.is_on is None:
            return "-"
        return "off" if not self.is_on else f"on {self.brightness or '-'}%, {self.kelvin or '-'} K"

    # The arbiter's value: True / False, or a dict of "on", "brightness", "kelvin", "rgb".
    def get(self) -> dict[str, Any] | None:
        return None if self.is_on is None else {"on": self.is_on, "brightness": self.brightness, "kelvin": self.kelvin}

    async def put(self, target: Any) -> None:
        if isinstance(target, bool):
            await (self.turn_on() if target else self.turn_off())
        elif target.get("on") is False:
            await self.turn_off()
        else:
            await self.apply(target.get("brightness"), target.get("kelvin"), target.get("rgb"))

    def same(self, current: Any, target: Any) -> bool:
        """A colour (`rgb`) cannot be read back, so a target with one is always written."""
        if isinstance(target, bool):
            return bool(current["on"] is target)
        if "rgb" in target:
            return False
        if target.get("on") is False:
            return bool(current["on"] is False)
        if current["on"] is not True:
            return False
        brightness, kelvin = target.get("brightness"), target.get("kelvin")
        too_far = (brightness is not None and (current["brightness"] is None or abs(current["brightness"] - brightness) > 2)) or (
            kelvin is not None and (current["kelvin"] is None or abs(current["kelvin"] - kelvin) > 60))
        return not too_far


KINDS: dict[str, type[Device]] = {c.kind: c for c in (Sensor, Remote, Thermostat, Plug, Light, Hygrometer)}
