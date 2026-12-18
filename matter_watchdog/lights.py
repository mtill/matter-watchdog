"""Matter lights (OnOff 0x0006, LevelControl 0x0008, ColorControl 0x0300), e.g. IKEA KAJPLATS.

* `LightTracker` - folds attribute updates into per-light state.
* `LightService` - commands: on/off/toggle, brightness, white temperature, colour, presets.

Commands go out as matterjs-server `device_command` requests, with the command and field names
Home Assistant's Matter integration uses (PascalCase command, camelCase fields).
Temperatures: Matter uses mireds (1,000,000 / kelvin); this module speaks kelvin.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .commands import send_device_command
from .config import Config
from .device_config import ColorPreset, LightConfig
from .protocol import (
    COLOR_CONTROL_CLUSTER,
    LEVEL_CONTROL_CLUSTER,
    ONOFF_CLUSTER,
)
from .thermostat import CommandSender
from .tracking import FieldSpecs, FieldTracker, optional_bool, optional_int

log = logging.getLogger(__name__)

MAX_LEVEL = 254
TRANSITION_TENTHS = 2  # 0.2 s: smooths steps without feeling slow
# LevelControl step modes
STEP_UP, STEP_DOWN = 0, 1
# ColorControl colour-temperature step modes: "Up" raises mireds, i.e. makes the light WARMER
CT_STEP_WARMER, CT_STEP_COOLER = 1, 3

_ATTR_ONOFF = 0x0000
_ATTR_CURRENT_LEVEL = 0x0000
_ATTR_COLOR_TEMPERATURE = 0x0007
_ATTR_COLOR_MODE = 0x0008
_ATTR_TEMP_MIN_MIREDS = 0x400B
_ATTR_TEMP_MAX_MIREDS = 0x400C


class LightError(RuntimeError):
    """A light operation was rejected."""


def kelvin_to_mireds(kelvin: float) -> int:
    return round(1_000_000 / kelvin)


def mireds_to_kelvin(mireds: float) -> int:
    return round(1_000_000 / mireds)


def rgb_to_xy(red: int, green: int, blue: int) -> tuple[int, int]:
    """sRGB -> CIE xy, scaled the way ColorControl wants it (x * 65536, at most 65279)."""

    def linear(channel: int) -> float:
        c = channel / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = linear(red), linear(green), linear(blue)
    x = 0.4124564 * r + 0.3575761 * g + 0.1804375 * b
    y = 0.2126729 * r + 0.7151522 * g + 0.0721750 * b
    z = 0.0193339 * r + 0.1191920 * g + 0.9503041 * b
    total = x + y + z
    if total == 0:  # black: any xy will do
        return 0, 0
    return min(65279, round(x / total * 65536)), min(65279, round(y / total * 65536))


@dataclass(frozen=True, slots=True)
class LightState:
    node_id: int
    on: bool | None = None
    level: int | None = None  # 0..254
    mireds: int | None = None
    color_mode: int | None = None  # 0 hue/saturation, 1 xy, 2 colour temperature
    min_mireds: int | None = None  # physical limits reported by the bulb
    max_mireds: int | None = None

    @property
    def brightness_percent(self) -> int | None:
        return None if self.level is None else round(self.level * 100 / MAX_LEVEL)

    @property
    def kelvin(self) -> int | None:
        return None if not self.mireds else mireds_to_kelvin(self.mireds)


# (cluster, attribute) -> (state field, converter)
_FIELDS: FieldSpecs = {
    (ONOFF_CLUSTER, _ATTR_ONOFF): ("on", optional_bool),
    (LEVEL_CONTROL_CLUSTER, _ATTR_CURRENT_LEVEL): ("level", optional_int),
    (COLOR_CONTROL_CLUSTER, _ATTR_COLOR_TEMPERATURE): ("mireds", optional_int),
    (COLOR_CONTROL_CLUSTER, _ATTR_COLOR_MODE): ("color_mode", optional_int),
    (COLOR_CONTROL_CLUSTER, _ATTR_TEMP_MIN_MIREDS): ("min_mireds", optional_int),
    (COLOR_CONTROL_CLUSTER, _ATTR_TEMP_MAX_MIREDS): ("max_mireds", optional_int),
}


class LightTracker(FieldTracker[LightConfig, LightState]):
    def __init__(self, config: Config) -> None:
        super().__init__(config.lights, LightState, _FIELDS)

    def _changed(self, device: LightConfig, field: str, old: Any, value: Any) -> None:
        log.debug("%s: %s -> %s", device.label, field, value)


class LightService:
    def __init__(self, config: Config, sender: CommandSender, tracker: LightTracker) -> None:
        self._lights = config.lights
        self._sender = sender
        self._tracker = tracker

    # -- simple commands -------------------------------------------------------

    def is_on(self, node_id: int) -> bool | None:
        """The last known on/off state, None if not known."""
        state = self._tracker.state(node_id)
        return None if state is None else state.on

    async def on(self, node_id: int) -> None:
        await self._command(self._light(node_id), ONOFF_CLUSTER, "On")

    async def off(self, node_id: int) -> None:
        await self._command(self._light(node_id), ONOFF_CLUSTER, "Off")

    async def toggle(self, node_id: int) -> None:
        await self._command(self._light(node_id), ONOFF_CLUSTER, "Toggle")

    async def set_brightness(self, node_id: int, percent: float) -> None:
        """Absolute brightness, 1-100 %; turns the light on if needed."""
        if not 1 <= percent <= 100:
            raise LightError(f"Brightness must be between 1 and 100 %, got {percent!r}.")
        await self._command(
            self._light(node_id),
            LEVEL_CONTROL_CLUSTER,
            "MoveToLevelWithOnOff",
            {
                "level": max(1, round(percent / 100 * MAX_LEVEL)),
                "transitionTime": TRANSITION_TENTHS,
                "optionsMask": 0,
                "optionsOverride": 0,
            },
        )

    # -- relative commands (scroll wheel / held buttons) ----------------------

    async def step_brightness(self, node_id: int, steps: int, step_percent: float) -> None:
        """`steps` notches brighter (positive) or dimmer (negative).

        Brighter also switches the light on; dimmer never switches it off (it stops at the minimum).
        """
        if steps == 0:
            return
        size = min(MAX_LEVEL, abs(steps) * max(1, round(MAX_LEVEL * step_percent / 100)))
        payload = {
            "stepMode": STEP_UP if steps > 0 else STEP_DOWN,
            "stepSize": size,
            "transitionTime": TRANSITION_TENTHS,
            "optionsMask": 0,
            "optionsOverride": 0,
        }
        await self._command(
            self._light(node_id), LEVEL_CONTROL_CLUSTER, "StepWithOnOff" if steps > 0 else "Step", payload
        )

    async def start_dimming(self, node_id: int, up: bool, rate_percent_per_second: float) -> None:
        """Change the brightness continuously (Move) until `stop_dimming`; a held button's one command.

        Brighter also switches the light on; dimmer stops at the minimum and never switches it off.
        """
        rate = max(1, min(MAX_LEVEL, round(MAX_LEVEL * rate_percent_per_second / 100)))  # levels per second
        payload = {"moveMode": STEP_UP if up else STEP_DOWN, "rate": rate, "optionsMask": 0, "optionsOverride": 0}
        await self._command(
            self._light(node_id), LEVEL_CONTROL_CLUSTER, "MoveWithOnOff" if up else "Move", payload
        )

    async def stop_dimming(self, node_id: int) -> None:
        """End a `start_dimming` at the current level."""
        await self._command(
            self._light(node_id), LEVEL_CONTROL_CLUSTER, "Stop", {"optionsMask": 0, "optionsOverride": 0}
        )

    async def step_color_temperature(self, node_id: int, steps: int, step_mireds: int) -> None:
        """`steps` notches cooler (positive) or warmer (negative), within the bulb's range."""
        if steps == 0:
            return
        light = self._light(node_id)
        lowest, highest = self._mired_limits(light)
        await self._command(
            light,
            COLOR_CONTROL_CLUSTER,
            "StepColorTemperature",
            {
                "stepMode": CT_STEP_COOLER if steps > 0 else CT_STEP_WARMER,
                "stepSize": abs(steps) * step_mireds,
                "transitionTime": TRANSITION_TENTHS,
                "colorTemperatureMinimumMireds": lowest,
                "colorTemperatureMaximumMireds": highest,
                "optionsMask": 0,
                "optionsOverride": 0,
            },
        )

    async def reset(self, node_id: int) -> None:
        """Back to the light's configured `default` (colour first, then brightness; turns the light on).

        One command after the other: a second command sent while the first is still in flight
        can abort it.
        """
        light = self._light(node_id)
        if light.default is None:
            raise LightError(f"{light.label}: no 'default' configured to reset to.")
        if light.default.color is not None:
            await self.apply_preset(node_id, light.default.color)
        if light.default.brightness_percent is not None:
            await self.set_brightness(node_id, light.default.brightness_percent)

    # -- absolute colour ---------------------------------------------------------

    async def set_color_temperature(self, node_id: int, kelvin: float) -> None:
        light = self._light(node_id)
        lowest, highest = self._mired_limits(light)
        mireds = min(highest, max(lowest, kelvin_to_mireds(kelvin)))
        await self._turn_on_if_needed(light)
        await self._command(
            light,
            COLOR_CONTROL_CLUSTER,
            "MoveToColorTemperature",
            {
                "colorTemperatureMireds": mireds,
                "transitionTime": TRANSITION_TENTHS,
                "optionsMask": 0,
                "optionsOverride": 0,
            },
        )

    async def set_color(self, node_id: int, rgb: tuple[int, int, int]) -> None:
        light = self._light(node_id)
        x, y = rgb_to_xy(*rgb)
        await self._turn_on_if_needed(light)
        await self._command(
            light,
            COLOR_CONTROL_CLUSTER,
            "MoveToColor",
            {
                "colorX": x,
                "colorY": y,
                "transitionTime": TRANSITION_TENTHS,
                "optionsMask": 0,
                "optionsOverride": 0,
            },
        )

    async def apply_preset(self, node_id: int, preset: ColorPreset) -> None:
        if preset.kelvin is not None:
            await self.set_color_temperature(node_id, preset.kelvin)
        elif preset.rgb is not None:
            await self.set_color(node_id, preset.rgb)

    # -- internals ------------------------------------------------------------------

    def _light(self, node_id: int) -> LightConfig:
        light = self._lights.get(node_id)
        if light is None:
            raise LightError(f"Node {node_id} is not a configured light.")
        return light

    def _mired_limits(self, light: LightConfig) -> tuple[int, int]:
        """(coolest, warmest) in mireds: the configured kelvin range narrowed by what the bulb reports."""
        lowest, highest = kelvin_to_mireds(light.max_kelvin), kelvin_to_mireds(light.min_kelvin)
        if (state := self._tracker.state(light.node_id)) is not None:
            if state.min_mireds is not None:
                lowest = max(lowest, state.min_mireds)
            if state.max_mireds is not None:
                highest = min(highest, state.max_mireds)
        if lowest > highest:
            raise LightError(f"{light.label}: no valid colour temperature range.")
        return lowest, highest

    async def _turn_on_if_needed(self, light: LightConfig) -> None:
        state = self._tracker.state(light.node_id)
        if state is None or state.on is not True:  # unknown counts as off: On is harmless when already on
            await self._command(light, ONOFF_CLUSTER, "On")

    async def _command(
        self, light: LightConfig, cluster: int, name: str, payload: dict[str, Any] | None = None
    ) -> None:
        await send_device_command(self._sender, light.node_id, light.endpoint, cluster, name, payload)


__all__ = [
    "LightError",
    "LightService",
    "LightState",
    "LightTracker",
    "kelvin_to_mireds",
    "mireds_to_kelvin",
    "rgb_to_xy",
]
