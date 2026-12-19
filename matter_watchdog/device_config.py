"""Device inventory: what exists and its hard limits. No behaviour - that is what the Python rules are for."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .validation import (
    ConfigError,
    as_integer,
    as_name,
    as_number,
    as_object,
    as_positive,
    check_keys,
    parse_devices,
)

DEFAULT_MIN_SETPOINT = 5.5  # LILJEBAGGE minimum
DEFAULT_MAX_SETPOINT = 30.0
DEFAULT_SETPOINT_STEP = 0.5  # LILJEBAGGE resolution
DEFAULT_LIGHT_MIN_KELVIN = 2200
DEFAULT_LIGHT_MAX_KELVIN = 6500

_HEX = re.compile(r"^#?([0-9a-fA-F]{6})$")


@dataclass(frozen=True, slots=True)
class ColorPreset:
    """A white (kelvin) or a colour (rgb)."""

    name: str
    kelvin: int | None = None
    rgb: tuple[int, int, int] | None = None


@dataclass(frozen=True, slots=True)
class SensorConfig:
    node_id: int
    name: str

    @property
    def label(self) -> str:
        return f"Sensor {self.node_id} ({self.name})"


@dataclass(frozen=True, slots=True)
class RemoteConfig:
    node_id: int
    name: str

    @property
    def label(self) -> str:
        return f"Remote {self.node_id} ({self.name})"


@dataclass(frozen=True, slots=True)
class ThermostatConfig:
    node_id: int
    name: str
    endpoint: int = 1
    min_setpoint: float = DEFAULT_MIN_SETPOINT
    max_setpoint: float = DEFAULT_MAX_SETPOINT
    setpoint_step: float = DEFAULT_SETPOINT_STEP  # setpoints are rounded to multiples of this

    @property
    def label(self) -> str:
        return f"Thermostat {self.node_id} ({self.name})"


@dataclass(frozen=True, slots=True)
class LightConfig:
    node_id: int
    name: str
    endpoint: int = 1
    min_kelvin: int = DEFAULT_LIGHT_MIN_KELVIN
    max_kelvin: int = DEFAULT_LIGHT_MAX_KELVIN

    @property
    def label(self) -> str:
        return f"Light {node_id_label(self)}"


@dataclass(frozen=True, slots=True)
class PlugConfig:
    """A smart plug with on/off and (optionally) energy monitoring, e.g. IKEA TOFSMYGGA."""

    node_id: int
    name: str
    endpoint: int = 1

    @property
    def label(self) -> str:
        return f"Plug {node_id_label(self)}"


def node_id_label(device: Any) -> str:
    return f"{device.node_id} ({device.name})"


def parse_rgb(text: str, label: str) -> tuple[int, int, int]:
    match = _HEX.match(text)
    if match is None:
        raise ConfigError(f"{label}: expected a colour like '#ff8800', got {text!r}")
    value = int(match.group(1), 16)
    return (value >> 16) & 255, (value >> 8) & 255, value & 255


def _endpoint(raw: dict[str, Any], label: str) -> int:
    return as_integer(raw.get("endpoint", 1), f"{label}: endpoint", minimum=0)


def parse_sensor(raw: dict[str, Any], node_id: int) -> SensorConfig:
    check_keys(raw, ("node_id", "name"), f"Sensor {node_id}")
    return SensorConfig(node_id, as_name(raw, "Sensor", node_id))


def parse_remote(raw: dict[str, Any], node_id: int) -> RemoteConfig:
    check_keys(raw, ("node_id", "name"), f"Remote {node_id}")
    return RemoteConfig(node_id, as_name(raw, "Remote", node_id))


def parse_thermostat(raw: dict[str, Any], node_id: int) -> ThermostatConfig:
    name = as_name(raw, "Thermostat", node_id)
    label = f"Thermostat {node_id} ({name})"
    check_keys(raw, ("node_id", "name", "endpoint", "setpoint"), label)
    setpoint = as_object(raw.get("setpoint"), f"{label}: setpoint")
    check_keys(setpoint, ("min", "max", "step"), f"{label}: setpoint")
    low = as_number(setpoint.get("min", DEFAULT_MIN_SETPOINT), f"{label}: setpoint.min")
    high = as_number(setpoint.get("max", DEFAULT_MAX_SETPOINT), f"{label}: setpoint.max")
    if low >= high:
        raise ConfigError(f"{label}: setpoint.min must be lower than setpoint.max")
    return ThermostatConfig(
        node_id, name, _endpoint(raw, label), low, high,
        as_positive(setpoint.get("step", DEFAULT_SETPOINT_STEP), f"{label}: setpoint.step"),
    )  # fmt: skip


def parse_light(raw: dict[str, Any], node_id: int) -> LightConfig:
    name = as_name(raw, "Light", node_id)
    label = f"Light {node_id} ({name})"
    check_keys(raw, ("node_id", "name", "endpoint", "kelvin"), label)
    kelvin = as_object(raw.get("kelvin"), f"{label}: kelvin")
    check_keys(kelvin, ("min", "max"), f"{label}: kelvin")
    low = as_integer(kelvin.get("min", DEFAULT_LIGHT_MIN_KELVIN), f"{label}: kelvin.min", minimum=1000)
    high = as_integer(kelvin.get("max", DEFAULT_LIGHT_MAX_KELVIN), f"{label}: kelvin.max", minimum=1000)
    if low >= high:
        raise ConfigError(f"{label}: kelvin.min must be lower than kelvin.max")
    return LightConfig(node_id, name, _endpoint(raw, label), low, high)


def parse_plug(raw: dict[str, Any], node_id: int) -> PlugConfig:
    name = as_name(raw, "Plug", node_id)
    check_keys(raw, ("node_id", "name", "endpoint"), f"Plug {node_id} ({name})")
    return PlugConfig(node_id, name, _endpoint(raw, f"Plug {node_id} ({name})"))


def parse_sensors(raw: Any) -> dict[int, SensorConfig]:
    return parse_devices(raw, parse_sensor, "sensors")


def parse_remotes(raw: Any) -> dict[int, RemoteConfig]:
    return parse_devices(raw, parse_remote, "remotes")


def parse_thermostats(raw: Any) -> dict[int, ThermostatConfig]:
    return parse_devices(raw, parse_thermostat, "thermostats")


def parse_lights(raw: Any) -> dict[int, LightConfig]:
    return parse_devices(raw, parse_light, "lights")


def parse_plugs(raw: Any) -> dict[int, PlugConfig]:
    return parse_devices(raw, parse_plug, "plugs")
