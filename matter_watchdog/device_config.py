"""Configuration of lights (e.g. KAJPLATS), plugs (e.g. TOFSMYGGA) and the remotes controlling them (BILRESA).

Parsed into immutable dataclasses; the validators are in validation.py.

A BILRESA scroll wheel has 3 channels; each channel is 3 Matter switch endpoints: scroll (one
direction), scroll (other direction) and the press button. By default channel c uses endpoints
3c-2, 3c-1 and 3c; `remote monitor` shows the real ones, which can be set explicitly.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .validation import (
    ConfigError,
    as_boolean,
    as_integer,
    as_node_id,
    as_object,
    as_positive,
    as_string,
)

DEFAULT_LIGHT_MIN_KELVIN = 2200
DEFAULT_LIGHT_MAX_KELVIN = 6500
DEFAULT_SCROLL_STEP_PERCENT = 5.0  # brightness change per scroll notch
DEFAULT_SCROLL_STEP_MIREDS = 15  # colour temperature change per notch (about 1/20 of the range)

GESTURES = ("single", "double", "triple", "long")
ACTIONS = frozenset(
    {
        "none",
        "toggle",
        "on",
        "off",
        "brightness_up",
        "brightness_down",
        "warmer",
        "cooler",
        "next_color",
        "previous_color",
    }
)
HOLD_ACTIONS = frozenset({"brightness_up", "brightness_down", "warmer", "cooler"})  # repeat while held
SCROLL_MODES = ("brightness", "color_temperature")
REMOTE_TYPES = ("scroll_wheel", "dual_button")

_HEX = re.compile(r"^#?([0-9a-fA-F]{6})$")


@dataclass(frozen=True, slots=True)
class ColorPreset:
    """A white (kelvin) or a colour (rgb) that `next_color` / `previous_color` cycle through."""

    name: str
    kelvin: int | None = None
    rgb: tuple[int, int, int] | None = None


DEFAULT_PRESETS = (
    ColorPreset("candle", kelvin=2200),
    ColorPreset("warm white", kelvin=2700),
    ColorPreset("neutral white", kelvin=4000),
    ColorPreset("daylight", kelvin=6500),
    ColorPreset("red", rgb=(255, 0, 0)),
    ColorPreset("green", rgb=(0, 255, 0)),
    ColorPreset("blue", rgb=(0, 0, 255)),
)


@dataclass(frozen=True, slots=True)
class LightConfig:
    node_id: int
    name: str
    endpoint: int = 1
    min_kelvin: int = DEFAULT_LIGHT_MIN_KELVIN
    max_kelvin: int = DEFAULT_LIGHT_MAX_KELVIN

    @property
    def label(self) -> str:
        return f"Light {self.node_id} ({self.name})"


@dataclass(frozen=True, slots=True)
class PlugConfig:
    """A smart plug with on/off and (optionally) energy monitoring, e.g. IKEA TOFSMYGGA."""

    node_id: int
    name: str
    endpoint: int = 1

    @property
    def label(self) -> str:
        return f"Plug {self.node_id} ({self.name})"


@dataclass(frozen=True, slots=True)
class ButtonBinding:
    """A press button: gestures (single/double/triple/long press) -> actions on lights."""

    endpoint: int
    lights: tuple[int, ...]
    actions: Mapping[str, str]  # gesture -> action
    presets: tuple[ColorPreset, ...]
    plugs: tuple[int, ...] = ()  # only the on/off actions apply to plugs


@dataclass(frozen=True, slots=True)
class WheelBinding:
    """A scroll wheel: two endpoints (one per direction) -> brightness or colour temperature."""

    up_endpoint: int
    down_endpoint: int
    lights: tuple[int, ...]
    mode: str  # one of SCROLL_MODES
    step_percent: float
    step_mireds: int
    plugs: tuple[int, ...] = ()  # (scrolling does not affect plugs)


@dataclass(frozen=True, slots=True)
class RemoteConfig:
    node_id: int
    name: str
    buttons: tuple[ButtonBinding, ...] = ()
    wheels: tuple[WheelBinding, ...] = ()

    @property
    def label(self) -> str:
        return f"Remote {self.node_id} ({self.name})"


# --- presets ----------------------------------------------------------------


def parse_rgb(text: str, label: str) -> tuple[int, int, int]:
    match = _HEX.match(text)
    if match is None:
        raise ConfigError(f"{label}: expected a colour like '#ff8800', got {text!r}")
    value = int(match.group(1), 16)
    return (value >> 16) & 255, (value >> 8) & 255, value & 255


def parse_presets(raw: Any, label: str) -> tuple[ColorPreset, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError(f"{label}: expected a non-empty list of presets")
    presets = []
    for index, item in enumerate(raw, start=1):
        where = f"{label}[{index}]"
        item = as_object(item, where)
        if ("kelvin" in item) == ("rgb" in item):
            raise ConfigError(f"{where}: give exactly one of 'kelvin' or 'rgb'")
        name = item.get("name", f"preset {index}")
        if not isinstance(name, str) or not name:
            raise ConfigError(f"{where}: invalid name {name!r}")
        if "kelvin" in item:
            kelvin = as_integer(item["kelvin"], f"{where}: kelvin", minimum=1000, maximum=10000)
            presets.append(ColorPreset(name, kelvin=kelvin))
        else:
            presets.append(
                ColorPreset(name, rgb=parse_rgb(as_string(item["rgb"], f"{where}: rgb"), f"{where}: rgb"))
            )
    return tuple(presets)


# --- lights -----------------------------------------------------------------


def parse_light(raw_id: Any, raw: Any) -> LightConfig:
    node_id = as_node_id(raw_id, "lights")
    raw = as_object(raw, f"Light {node_id}")
    name = raw.get("name", "unnamed")
    if not isinstance(name, str):
        raise ConfigError(f"Light {node_id}: invalid name {name!r}")
    label = f"Light {node_id} ({name})"
    min_kelvin = as_integer(
        raw.get("min_kelvin", DEFAULT_LIGHT_MIN_KELVIN), f"{label}: min_kelvin", minimum=1000
    )
    max_kelvin = as_integer(
        raw.get("max_kelvin", DEFAULT_LIGHT_MAX_KELVIN), f"{label}: max_kelvin", minimum=1000
    )
    if min_kelvin >= max_kelvin:
        raise ConfigError(f"{label}: min_kelvin must be lower than max_kelvin")
    return LightConfig(
        node_id=node_id,
        name=name,
        endpoint=as_integer(raw.get("endpoint", 1), f"{label}: endpoint", minimum=0),
        min_kelvin=min_kelvin,
        max_kelvin=max_kelvin,
    )


# --- plugs ------------------------------------------------------------------


def parse_plugs(raw_plugs: Mapping[str, Any]) -> dict[int, PlugConfig]:
    plugs: dict[int, PlugConfig] = {}
    for raw_id, raw in raw_plugs.items():
        node_id = as_node_id(raw_id, "plugs")
        raw = as_object(raw, f"Plug {node_id}")
        name = raw.get("name", "unnamed")
        if not isinstance(name, str):
            raise ConfigError(f"Plug {node_id}: invalid name {name!r}")
        if node_id in plugs:
            raise ConfigError(f"plugs: node id {node_id} is configured more than once")
        plugs[node_id] = PlugConfig(
            node_id, name, as_integer(raw.get("endpoint", 1), f"Plug {node_id} ({name}): endpoint", minimum=0)
        )
    return plugs


# --- remotes ----------------------------------------------------------------

_WHEEL_PRESS_DEFAULTS = {
    "single": "toggle",
    "double": "next_color",
    "triple": "previous_color",
    "long": "none",
}
_DUAL_BUTTON_DEFAULTS = {
    1: {"single": "on", "double": "next_color", "triple": "none", "long": "brightness_up"},
    2: {"single": "off", "double": "previous_color", "triple": "none", "long": "brightness_down"},
}


def _parse_ids(raw: Any, label: str, key: str, known: Mapping[int, Any]) -> tuple[int, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"{label}: '{key}' must be a list of node ids")
    ids: list[int] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, str)):
            raise ConfigError(f"{label}: invalid {key[:-1]} id {item!r}")
        device_id = as_node_id(item, f"{label}: {key}")
        if device_id not in known:
            raise ConfigError(f"{label}: {key[:-1]} {device_id} is not defined in '{key}'")
        if device_id not in ids:
            ids.append(device_id)
    return tuple(ids)


def _parse_targets(
    raw: Mapping[str, Any], label: str, lights: Mapping[int, LightConfig], plugs: Mapping[int, PlugConfig]
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """The devices a button/channel controls: `lights` and/or `plugs`, at least one."""
    light_ids = _parse_ids(raw.get("lights"), label, "lights", lights)
    plug_ids = _parse_ids(raw.get("plugs"), label, "plugs", plugs)
    if not light_ids and not plug_ids:
        raise ConfigError(f"{label}: give at least one light in 'lights' or plug in 'plugs' to control")
    return light_ids, plug_ids


def _parse_actions(raw: Mapping[str, Any], defaults: Mapping[str, str], label: str) -> dict[str, str]:
    actions = {}
    for gesture in GESTURES:
        action = raw.get(gesture, defaults[gesture])
        if action not in ACTIONS:
            raise ConfigError(
                f"{label}: {gesture} = {action!r} is not a valid action "
                f"(one of: {', '.join(sorted(ACTIONS))})"
            )
        actions[gesture] = action
    return actions


@dataclass(frozen=True, slots=True)
class KnownDevices:
    """What a remote's channels and buttons may refer to."""

    lights: Mapping[int, LightConfig]
    plugs: Mapping[int, PlugConfig]
    presets: tuple[ColorPreset, ...]


def _parse_button(
    endpoint: int, raw: Mapping[str, Any], defaults: Mapping[str, str], label: str, known: KnownDevices
) -> ButtonBinding:
    lights, plugs = _parse_targets(raw, label, known.lights, known.plugs)
    return ButtonBinding(
        endpoint=endpoint,
        lights=lights,
        plugs=plugs,
        actions=_parse_actions(raw, defaults, label),
        presets=parse_presets(raw["presets"], f"{label}: presets") if "presets" in raw else known.presets,
    )


def _parse_channel(
    channel: int, raw: Mapping[str, Any], label: str, known: KnownDevices
) -> tuple[WheelBinding, ButtonBinding]:
    first, second = 3 * channel - 2, 3 * channel - 1
    if as_boolean(raw.get("scroll_reversed", False), f"{label}: scroll_reversed"):
        first, second = second, first
    endpoints = as_object(raw.get("endpoints"), f"{label}: endpoints")
    up = as_integer(endpoints.get("scroll_up", first), f"{label}: endpoints.scroll_up", minimum=0)
    down = as_integer(endpoints.get("scroll_down", second), f"{label}: endpoints.scroll_down", minimum=0)
    press = as_integer(endpoints.get("press", 3 * channel), f"{label}: endpoints.press", minimum=0)
    if len({up, down, press}) != 3:
        raise ConfigError(f"{label}: scroll_up, scroll_down and press need three different endpoints")

    mode = raw.get("scroll", "brightness")
    if mode not in SCROLL_MODES:
        raise ConfigError(f"{label}: scroll must be one of {', '.join(SCROLL_MODES)}, got {mode!r}")
    button = _parse_button(press, raw, _WHEEL_PRESS_DEFAULTS, label, known)
    wheel = WheelBinding(
        up_endpoint=up,
        down_endpoint=down,
        lights=button.lights,
        plugs=button.plugs,
        mode=mode,
        step_percent=as_positive(
            raw.get("scroll_step_percent", DEFAULT_SCROLL_STEP_PERCENT), f"{label}: scroll_step_percent"
        ),
        step_mireds=as_integer(
            raw.get("scroll_step_mireds", DEFAULT_SCROLL_STEP_MIREDS),
            f"{label}: scroll_step_mireds",
            minimum=1,
        ),
    )
    return wheel, button


def parse_remote(raw_id: Any, raw: Any, known: KnownDevices) -> RemoteConfig:
    node_id = as_node_id(raw_id, "remotes")
    raw = as_object(raw, f"Remote {node_id}")
    name = raw.get("name", "unnamed")
    if not isinstance(name, str):
        raise ConfigError(f"Remote {node_id}: invalid name {name!r}")
    label = f"Remote {node_id} ({name})"
    kind = raw.get("type", "scroll_wheel")
    if kind not in REMOTE_TYPES:
        raise ConfigError(f"{label}: type must be one of {', '.join(REMOTE_TYPES)}, got {kind!r}")

    buttons: list[ButtonBinding] = []
    wheels: list[WheelBinding] = []
    if kind == "scroll_wheel":
        channels = as_object(raw.get("channels"), f"{label}: channels")
        if not channels:
            raise ConfigError(f"{label}: configure at least one entry in 'channels' (1-3)")
        for key, channel_raw in channels.items():
            channel = as_integer(
                as_node_id(key, f"{label}: channels"), f"{label}: channel", minimum=1, maximum=3
            )
            where = f"{label} channel {channel}"
            wheel, button = _parse_channel(channel, as_object(channel_raw, where), where, known)
            wheels.append(wheel)
            buttons.append(button)
    else:
        raw_buttons = as_object(raw.get("buttons"), f"{label}: buttons")
        if not raw_buttons:
            raise ConfigError(f"{label}: configure at least one entry in 'buttons' (1-2)")
        for key, button_raw in raw_buttons.items():
            number = as_integer(
                as_node_id(key, f"{label}: buttons"), f"{label}: button", minimum=1, maximum=2
            )
            where = f"{label} button {number}"
            button_raw = as_object(button_raw, where)
            endpoint = as_integer(button_raw.get("endpoint", number), f"{where}: endpoint", minimum=0)
            buttons.append(_parse_button(endpoint, button_raw, _DUAL_BUTTON_DEFAULTS[number], where, known))

    used = [b.endpoint for b in buttons] + [e for w in wheels for e in (w.up_endpoint, w.down_endpoint)]
    if len(used) != len(set(used)):
        raise ConfigError(f"{label}: an endpoint is used more than once")
    return RemoteConfig(node_id=node_id, name=name, buttons=tuple(buttons), wheels=tuple(wheels))


def parse_remotes(raw_remotes: Mapping[str, Any], known: KnownDevices) -> dict[int, RemoteConfig]:
    remotes: dict[int, RemoteConfig] = {}
    for raw_id, raw in raw_remotes.items():
        remote = parse_remote(raw_id, raw, known)
        if remote.node_id in remotes:
            raise ConfigError(f"remotes: node id {remote.node_id} is configured more than once")
        remotes[remote.node_id] = remote
    return remotes


def parse_lights(raw_lights: Mapping[str, Any]) -> dict[int, LightConfig]:
    lights: dict[int, LightConfig] = {}
    for raw_id, raw in raw_lights.items():
        light = parse_light(raw_id, raw)
        if light.node_id in lights:
            raise ConfigError(f"lights: node id {light.node_id} is configured more than once")
        lights[light.node_id] = light
    return lights


__all__ = [
    "ACTIONS",
    "DEFAULT_PRESETS",
    "GESTURES",
    "HOLD_ACTIONS",
    "ButtonBinding",
    "ColorPreset",
    "KnownDevices",
    "LightConfig",
    "PlugConfig",
    "RemoteConfig",
    "WheelBinding",
    "parse_lights",
    "parse_plugs",
    "parse_presets",
    "parse_remotes",
    "parse_rgb",
]
