"""Configuration of lights (e.g. KAJPLATS), plugs (e.g. TOFSMYGGA) and the remotes controlling them (BILRESA).

Parsed into immutable dataclasses; the validators are in validation.py.

A BILRESA scroll wheel has 3 channels; each channel is 3 Matter switch endpoints: scroll (one
direction), scroll (other direction) and the press button. By default channel c uses endpoints
3c-2, 3c-1 and 3c; `remote monitor` shows the real ones, which can be set explicitly.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import time
from typing import Any

from .schedule import parse_time
from .validation import (
    ConfigError,
    as_boolean,
    as_id_list,
    as_integer,
    as_list,
    as_name,
    as_number,
    as_object,
    as_positive,
    as_string,
    check_keys,
    parse_devices,
)

DEFAULT_WINDOW_OPEN_DELAY = 20.0  # seconds a window must be open before a thermostat / plug reacts
DEFAULT_WINDOW_REPEAT_INTERVAL = 30.0  # seconds between repeated commands while a window is open
DEFAULT_LIGHT_MIN_KELVIN = 2200
DEFAULT_LIGHT_MAX_KELVIN = 6500
DEFAULT_SCROLL_STEP_PERCENT = 5.0  # brightness change per scroll notch
DEFAULT_SCROLL_STEP_MIREDS = 15  # colour temperature change per notch (about 1/20 of the range)
DEFAULT_HOLD_RATE_PERCENT = 40.0  # brightness change per second while a button is held (hold mode 'move')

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
        "reset",
    }
)
HOLD_ACTIONS = frozenset({"brightness_up", "brightness_down", "warmer", "cooler"})  # repeat while held
SCROLL_MODES = ("brightness", "color_temperature")
HOLD_MODES = ("step", "move")  # how a held dimming button changes the brightness: repeated steps / one Move + Stop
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
class LightDefault:
    """What the `reset` action switches a light back to: a brightness and/or a colour (white or rgb)."""

    brightness_percent: float | None = None
    color: ColorPreset | None = None


@dataclass(frozen=True, slots=True)
class LightScheduleEntry:
    """Every day at `time`: switch off (`on` False), or on with an optional brightness and/or colour."""

    time: time
    on: bool = True
    setting: LightDefault | None = None


@dataclass(frozen=True, slots=True)
class PlugScheduleEntry:
    """Every day at `time` the plug is switched on or off."""

    time: time
    on: bool


@dataclass(frozen=True, slots=True)
class LightConfig:
    node_id: int
    name: str
    endpoint: int = 1
    min_kelvin: int = DEFAULT_LIGHT_MIN_KELVIN
    max_kelvin: int = DEFAULT_LIGHT_MAX_KELVIN
    default: LightDefault | None = None
    schedule: tuple[LightScheduleEntry, ...] = ()  # sorted by time

    @property
    def label(self) -> str:
        return f"Light {self.node_id} ({self.name})"


@dataclass(frozen=True, slots=True)
class PlugConfig:
    """A smart plug with on/off and (optionally) energy monitoring, e.g. IKEA TOFSMYGGA."""

    node_id: int
    name: str
    endpoint: int = 1
    # Window-open handling: when any of these contact sensors is open for `window_open_delay`
    # seconds the plug is switched off (and the command repeated every `window_repeat_interval`
    # seconds) until all are closed; then it is switched on again if it was on and `window_restore`.
    window_sensors: tuple[int, ...] = ()
    window_open_delay: float = DEFAULT_WINDOW_OPEN_DELAY
    window_repeat_interval: float = DEFAULT_WINDOW_REPEAT_INTERVAL
    window_restore: bool = True
    schedule: tuple[PlugScheduleEntry, ...] = ()  # sorted by time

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
    hold_mode: str = "step"  # one of HOLD_MODES; applies to a held brightness_up / brightness_down
    hold_rate_percent: float = DEFAULT_HOLD_RATE_PERCENT  # per second, hold_mode 'move' only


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
        check_keys(item, ("name", "kelvin", "rgb"), where)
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


def _parse_default(
    raw: Any, label: str, min_kelvin: int, max_kelvin: int, key: str = "default"
) -> LightDefault | None:
    if raw is None:
        return None
    where = f"{label}: {key}"
    default = as_object(raw, where)
    check_keys(default, ("brightness_percent", "kelvin", "rgb"), where)
    if "kelvin" in default and "rgb" in default:
        raise ConfigError(f"{where}: give only one of 'kelvin' or 'rgb'")
    brightness = None
    if "brightness_percent" in default:
        brightness = as_number(default["brightness_percent"], f"{where}.brightness_percent")
        if not 1 <= brightness <= 100:
            raise ConfigError(f"{where}.brightness_percent must be between 1 and 100, got {brightness:g}")
    color = None
    if "kelvin" in default:
        kelvin = as_integer(default["kelvin"], f"{where}.kelvin", minimum=1000)
        if not min_kelvin <= kelvin <= max_kelvin:
            raise ConfigError(f"{where}.kelvin {kelvin} is outside the light's {min_kelvin}-{max_kelvin} K")
        color = ColorPreset("default", kelvin=kelvin)
    elif "rgb" in default:
        color = ColorPreset("default", rgb=parse_rgb(as_string(default["rgb"], f"{where}.rgb"), f"{where}.rgb"))
    if brightness is None and color is None:
        raise ConfigError(f"{where}: give at least one of brightness_percent, kelvin or rgb")
    return LightDefault(brightness, color)


def _parse_entries(raw: Any, label: str, parse_one: Callable[[dict[str, Any], str], Any]) -> tuple[Any, ...]:
    """A device's `schedule` list: each item parsed by `parse_one(item, where)`; times unique, sorted."""
    entries = []
    for i, item in enumerate(as_list(raw, f"{label}: schedule")):
        where = f"{label}: schedule[{i}]"
        item = as_object(item, where)
        try:
            at = parse_time(item.get("time"))
        except ValueError as e:
            raise ConfigError(f"{where}: invalid time: {e}") from e
        entries.append(parse_one(item, where, at))
    if len({e.time for e in entries}) != len(entries):
        raise ConfigError(f"{label}: schedule has two entries at the same time")
    return tuple(sorted(entries, key=lambda e: e.time))


def _parse_light_schedule(raw: Any, label: str, min_kelvin: int, max_kelvin: int) -> tuple[LightScheduleEntry, ...]:
    def one(item: dict[str, Any], where: str, at: time) -> LightScheduleEntry:
        check_keys(item, ("time", "on", "brightness_percent", "kelvin", "rgb"), where)
        on = as_boolean(item.get("on", True), f"{where}: on")
        settings = {k: v for k, v in item.items() if k not in ("time", "on")}
        if not on:
            if settings:
                raise ConfigError(f"{where}: an entry with \"on\": false cannot also set brightness or colour")
            return LightScheduleEntry(at, on=False)
        return LightScheduleEntry(at, True, _parse_default(settings or None, where, min_kelvin, max_kelvin, "entry"))

    return _parse_entries(raw, label, one)


def _parse_plug_schedule(raw: Any, label: str) -> tuple[PlugScheduleEntry, ...]:
    def one(item: dict[str, Any], where: str, at: time) -> PlugScheduleEntry:
        check_keys(item, ("time", "on"), where)
        if "on" not in item:
            raise ConfigError(f'{where}: "on" (true or false) is required')
        return PlugScheduleEntry(at, as_boolean(item["on"], f"{where}: on"))

    return _parse_entries(raw, label, one)


def parse_light(raw: dict[str, Any], node_id: int) -> LightConfig:
    name = as_name(raw, "Light", node_id)
    label = f"Light {node_id} ({name})"
    check_keys(raw, ("node_id", "name", "endpoint", "kelvin", "default", "schedule"), label)
    kelvin = as_object(raw.get("kelvin"), f"{label}: kelvin")
    check_keys(kelvin, ("min", "max"), f"{label}: kelvin")
    min_kelvin = as_integer(kelvin.get("min", DEFAULT_LIGHT_MIN_KELVIN), f"{label}: kelvin.min", minimum=1000)
    max_kelvin = as_integer(kelvin.get("max", DEFAULT_LIGHT_MAX_KELVIN), f"{label}: kelvin.max", minimum=1000)
    if min_kelvin >= max_kelvin:
        raise ConfigError(f"{label}: kelvin.min must be lower than kelvin.max")
    return LightConfig(
        node_id=node_id,
        name=name,
        endpoint=as_integer(raw.get("endpoint", 1), f"{label}: endpoint", minimum=0),
        min_kelvin=min_kelvin,
        max_kelvin=max_kelvin,
        default=_parse_default(raw.get("default"), label, min_kelvin, max_kelvin),
        schedule=_parse_light_schedule(raw.get("schedule"), label, min_kelvin, max_kelvin),
    )


def parse_lights(raw_lights: Any) -> dict[int, LightConfig]:
    return parse_devices(raw_lights, parse_light, "lights")


# --- plugs ------------------------------------------------------------------


def parse_plug(raw: dict[str, Any], node_id: int) -> PlugConfig:
    name = as_name(raw, "Plug", node_id)
    label = f"Plug {node_id} ({name})"
    check_keys(raw, ("node_id", "name", "endpoint", "window", "schedule"), label)
    window = as_object(raw.get("window"), f"{label}: window")
    check_keys(window, ("sensors", "open_delay_seconds", "repeat_interval_seconds", "restore_state"), f"{label}: window")
    return PlugConfig(
        node_id=node_id,
        name=name,
        endpoint=as_integer(raw.get("endpoint", 1), f"{label}: endpoint", minimum=0),
        window_sensors=as_id_list(window.get("sensors"), f"{label}: window", "sensors", "window sensor"),
        window_open_delay=as_number(
            window.get("open_delay_seconds", DEFAULT_WINDOW_OPEN_DELAY), f"{label}: window.open_delay_seconds"
        ),
        window_repeat_interval=as_positive(
            window.get("repeat_interval_seconds", DEFAULT_WINDOW_REPEAT_INTERVAL),
            f"{label}: window.repeat_interval_seconds",
        ),
        window_restore=as_boolean(window.get("restore_state", True), f"{label}: window.restore_state"),
        schedule=_parse_plug_schedule(raw.get("schedule"), label),
    )


def parse_plugs(raw_plugs: Any) -> dict[int, PlugConfig]:
    return parse_devices(raw_plugs, parse_plug, "plugs")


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


def _parse_targets(
    raw: Mapping[str, Any], label: str, lights: Mapping[int, LightConfig], plugs: Mapping[int, PlugConfig]
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """The devices a button/channel controls: `lights` and/or `plugs`, at least one."""
    light_ids = as_id_list(raw.get("lights"), label, "lights", "light", lights)
    plug_ids = as_id_list(raw.get("plugs"), label, "plugs", "plug", plugs)
    if not light_ids and not plug_ids:
        raise ConfigError(f"{label}: give at least one light in 'lights' or plug in 'plugs' to control")
    return light_ids, plug_ids


def _parse_actions(raw: Any, defaults: Mapping[str, str], label: str) -> dict[str, str]:
    press = as_object(raw, f"{label}: press")
    check_keys(press, GESTURES, f"{label}: press")
    actions = {}
    for gesture in GESTURES:
        action = press.get(gesture, defaults[gesture])
        if action not in ACTIONS:
            raise ConfigError(
                f"{label}: press.{gesture} = {action!r} is not a valid action "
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
    hold = as_object(raw.get("hold"), f"{label}: hold")
    check_keys(hold, ("mode", "rate_percent_per_second"), f"{label}: hold")
    hold_mode = hold.get("mode", "step")
    if hold_mode not in HOLD_MODES:
        raise ConfigError(f"{label}: hold.mode must be one of {', '.join(HOLD_MODES)}, got {hold_mode!r}")
    actions = _parse_actions(raw.get("press"), defaults, label)
    if "reset" in actions.values():
        missing = [i for i in lights if known.lights[i].default is None]
        if not lights or missing:
            raise ConfigError(
                f"{label}: the 'reset' action needs a 'default' on every controlled light"
                + (f" (missing on {', '.join(map(str, missing))})" if missing else " (no lights here)")
            )
    return ButtonBinding(
        endpoint=endpoint,
        lights=lights,
        plugs=plugs,
        actions=actions,
        presets=(
            parse_presets(raw["color_presets"], f"{label}: color_presets")
            if "color_presets" in raw
            else known.presets
        ),
        hold_mode=hold_mode,
        hold_rate_percent=as_positive(
            hold.get("rate_percent_per_second", DEFAULT_HOLD_RATE_PERCENT),
            f"{label}: hold.rate_percent_per_second",
        ),
    )


def _parse_channel(
    channel: int, raw: Mapping[str, Any], label: str, known: KnownDevices
) -> tuple[WheelBinding, ButtonBinding]:
    check_keys(
        raw, ("channel", "lights", "plugs", "scroll", "press", "hold", "color_presets", "endpoints"), label
    )
    scroll = as_object(raw.get("scroll"), f"{label}: scroll")
    check_keys(scroll, ("mode", "step_percent", "step_mireds", "reversed"), f"{label}: scroll")

    first, second = 3 * channel - 2, 3 * channel - 1
    if as_boolean(scroll.get("reversed", False), f"{label}: scroll.reversed"):
        first, second = second, first
    endpoints = as_object(raw.get("endpoints"), f"{label}: endpoints")
    check_keys(endpoints, ("scroll_up", "scroll_down", "press"), f"{label}: endpoints")
    up = as_integer(endpoints.get("scroll_up", first), f"{label}: endpoints.scroll_up", minimum=0)
    down = as_integer(endpoints.get("scroll_down", second), f"{label}: endpoints.scroll_down", minimum=0)
    press = as_integer(endpoints.get("press", 3 * channel), f"{label}: endpoints.press", minimum=0)
    if len({up, down, press}) != 3:
        raise ConfigError(f"{label}: scroll_up, scroll_down and press need three different endpoints")

    mode = scroll.get("mode", "brightness")
    if mode not in SCROLL_MODES:
        raise ConfigError(f"{label}: scroll.mode must be one of {', '.join(SCROLL_MODES)}, got {mode!r}")
    button = _parse_button(press, raw, _WHEEL_PRESS_DEFAULTS, label, known)
    wheel = WheelBinding(
        up_endpoint=up,
        down_endpoint=down,
        lights=button.lights,
        plugs=button.plugs,
        mode=mode,
        step_percent=as_positive(
            scroll.get("step_percent", DEFAULT_SCROLL_STEP_PERCENT), f"{label}: scroll.step_percent"
        ),
        step_mireds=as_integer(
            scroll.get("step_mireds", DEFAULT_SCROLL_STEP_MIREDS),
            f"{label}: scroll.step_mireds",
            minimum=1,
        ),
    )
    return wheel, button


def _parse_numbered(raw_items: Any, key: str, label: str, maximum: int) -> list[tuple[int, dict[str, Any]]]:
    """Entries of a remote's `channels` / `buttons` list: (number, object), numbers unique, 1..maximum."""
    entries: list[tuple[int, dict[str, Any]]] = []
    for index, item in enumerate(as_list(raw_items, f"{label}: {key}"), start=1):
        where = f"{label}: {key}[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{where}: expected an object, got {item!r}")
        number = as_integer(item.get(key), f"{where}: '{key}'", minimum=1, maximum=maximum)
        if any(number == n for n, _ in entries):
            raise ConfigError(f"{label}: {key} {number} is configured more than once")
        entries.append((number, item))
    return entries


def parse_remote(raw: dict[str, Any], node_id: int, known: KnownDevices) -> RemoteConfig:
    name = as_name(raw, "Remote", node_id)
    label = f"Remote {node_id} ({name})"
    check_keys(raw, ("node_id", "name", "type", "channels", "buttons"), label)
    kind = raw.get("type", "scroll_wheel")
    if kind not in REMOTE_TYPES:
        raise ConfigError(f"{label}: type must be one of {', '.join(REMOTE_TYPES)}, got {kind!r}")

    buttons: list[ButtonBinding] = []
    wheels: list[WheelBinding] = []
    if kind == "scroll_wheel":
        if "buttons" in raw:
            raise ConfigError(f"{label}: 'buttons' is for type 'dual_button'; a scroll wheel has 'channels'")
        channels = _parse_numbered(raw.get("channels"), "channel", label, maximum=3)
        if not channels:
            raise ConfigError(f"{label}: configure at least one entry in 'channels' (1-3)")
        for channel, channel_raw in channels:
            wheel, button = _parse_channel(channel, channel_raw, f"{label} channel {channel}", known)
            wheels.append(wheel)
            buttons.append(button)
    else:
        if "channels" in raw:
            raise ConfigError(f"{label}: 'channels' is for type 'scroll_wheel'; a dual button has 'buttons'")
        entries = _parse_numbered(raw.get("buttons"), "button", label, maximum=2)
        if not entries:
            raise ConfigError(f"{label}: configure at least one entry in 'buttons' (1-2)")
        for number, button_raw in entries:
            where = f"{label} button {number}"
            check_keys(
                button_raw, ("button", "endpoint", "lights", "plugs", "press", "hold", "color_presets"), where
            )
            endpoint = as_integer(button_raw.get("endpoint", number), f"{where}: endpoint", minimum=0)
            buttons.append(_parse_button(endpoint, button_raw, _DUAL_BUTTON_DEFAULTS[number], where, known))

    used = [b.endpoint for b in buttons] + [e for w in wheels for e in (w.up_endpoint, w.down_endpoint)]
    if len(used) != len(set(used)):
        raise ConfigError(f"{label}: an endpoint is used more than once")
    return RemoteConfig(node_id=node_id, name=name, buttons=tuple(buttons), wheels=tuple(wheels))


def parse_remotes(raw_remotes: Any, known: KnownDevices) -> dict[int, RemoteConfig]:
    return parse_devices(raw_remotes, lambda raw, node_id: parse_remote(raw, node_id, known), "remotes")


__all__ = [
    "ACTIONS",
    "DEFAULT_PRESETS",
    "DEFAULT_WINDOW_OPEN_DELAY",
    "DEFAULT_WINDOW_REPEAT_INTERVAL",
    "GESTURES",
    "HOLD_ACTIONS",
    "HOLD_MODES",
    "ButtonBinding",
    "ColorPreset",
    "KnownDevices",
    "LightConfig",
    "LightDefault",
    "LightScheduleEntry",
    "PlugConfig",
    "PlugScheduleEntry",
    "RemoteConfig",
    "WheelBinding",
    "parse_lights",
    "parse_plugs",
    "parse_presets",
    "parse_remotes",
    "parse_rgb",
]
