"""Configuration loading: JSON file -> immutable dataclasses.

Nothing else in the program touches raw JSON. Field validators are in validation.py.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from .device_config import (
    DEFAULT_PRESETS,
    LightConfig,
    RemoteConfig,
    KnownDevices,
    PlugConfig,
    parse_lights,
    parse_plugs,
    parse_presets,
    parse_remotes,
)
from .quiet_hours import QuietHours
from .validation import (
    ConfigError,
    as_ascii,
    as_boolean,
    as_integer,
    as_node_id,
    as_number,
    as_object,
    as_positive,
    as_string,
    as_template,
)

__all__ = [
    "AlertScript",
    "BuzzerConfig",
    "Config",
    "ConfigError",
    "ConnectionAlertConfig",
    "LightConfig",
    "NodeConfig",
    "NodeOfflineConfig",
    "PlugConfig",
    "RemoteConfig",
    "ThermostatConfig",
    "load_config",
    "parse_config",
]

DEFAULT_ALERT_TIMEOUT = 45.0
DEFAULT_REPEAT_INTERVAL = 60.0
DEFAULT_CANCEL_WINDOW = 2.0
DEFAULT_HISTORY_FILE = "thermostat_history.jsonl"
DEFAULT_PLUG_HISTORY_FILE = "plug_history.jsonl"
DEFAULT_STATE_FILE = "watchdog_state.json"
DEFAULT_HISTORY_MIN_INTERVAL = 60.0
DEFAULT_HISTORY_MAX_BYTES = 10_000_000
DEFAULT_HISTORY_BACKUPS = 5
DEFAULT_MIN_SETPOINT = 5.5  # LILJEBAGGE minimum
DEFAULT_MAX_SETPOINT = 30.0
DEFAULT_SETPOINT_STEP = 0.5  # LILJEBAGGE resolution
DEFAULT_WINDOW_OPEN_DELAY = 20.0
DEFAULT_WINDOW_REPEAT_INTERVAL = 30.0

DEFAULT_SCRIPT_TIMEOUT = 60.0
DEFAULT_CONNECTION_ALERT_AFTER = 300.0
DEFAULT_CONNECTION_ALERT_SENDS = 1
DEFAULT_CONNECTION_ALERT_REPEAT = 600.0
DEFAULT_CONNECTION_MESSAGE = (
    "matter-watchdog: no connection to matterjs-server ({url}) for {minutes} minutes. "
    "Door/window sensors and thermostats are NOT being watched."
)
DEFAULT_RESTORED_MESSAGE = (
    "matter-watchdog: connection to matterjs-server ({url}) restored after {minutes} minutes. "
    "Monitoring is active again."
)
DEFAULT_NODE_OFFLINE_AFTER = 900.0
DEFAULT_NODE_OFFLINE_MESSAGE = (
    "matter-watchdog: {name} (node {node_id}) has been offline for {minutes} minutes "
    "- it is NOT being watched."
)
DEFAULT_NODE_ONLINE_MESSAGE = (
    "matter-watchdog: {name} (node {node_id}) is back online after {minutes} minutes."
)

_CONNECTION_FIELDS = ("seconds", "minutes", "url")
_NODE_FIELDS = ("seconds", "minutes", "name", "node_id")


@dataclass(frozen=True, slots=True)
class BuzzerConfig:
    host: str
    port: int


@dataclass(frozen=True, slots=True)
class NodeConfig:
    """A contact sensor that triggers the buzzer."""

    node_id: int
    name: str
    payload: str
    alert_timeout: float
    max_sends: int
    repeat_interval: float
    quiet_hours: QuietHours | None = None

    @property
    def label(self) -> str:
        return f"Node {self.node_id} ({self.name})"


@dataclass(frozen=True, slots=True)
class ThermostatConfig:
    node_id: int
    name: str
    endpoint: int = 1
    min_setpoint: float = DEFAULT_MIN_SETPOINT
    max_setpoint: float = DEFAULT_MAX_SETPOINT
    setpoint_step: float = DEFAULT_SETPOINT_STEP  # setpoints are rounded to multiples of this
    # Window-open handling: when any of these contact sensors is open for
    # `window_open_delay` seconds, the setpoint is lowered to the minimum and
    # re-sent every `window_repeat_interval` seconds until all are closed.
    window_sensors: tuple[int, ...] = ()
    window_open_delay: float = DEFAULT_WINDOW_OPEN_DELAY
    window_repeat_interval: float = DEFAULT_WINDOW_REPEAT_INTERVAL
    # Write the pre-window setpoint back once all windows are closed again.
    window_restore: bool = True

    @property
    def label(self) -> str:
        return f"Thermostat {self.node_id} ({self.name})"


@dataclass(frozen=True, slots=True)
class AlertScript:
    """External program (e.g. sends an e-mail); the message is appended as its last argument."""

    command: tuple[str, ...]
    timeout: float = DEFAULT_SCRIPT_TIMEOUT


@dataclass(frozen=True, slots=True)
class ConnectionAlertConfig:
    """Alert when matterjs-server has been unreachable for `after` seconds."""

    after: float
    message: str  # may use {seconds}, {minutes} and {url}
    max_sends: int = DEFAULT_CONNECTION_ALERT_SENDS
    repeat_interval: float = DEFAULT_CONNECTION_ALERT_REPEAT
    restored_message: str | None = DEFAULT_RESTORED_MESSAGE  # None = off


@dataclass(frozen=True, slots=True)
class NodeOfflineConfig:
    """Alert when a watched device has been offline for `after` seconds."""

    after: float
    message: str  # may use {seconds}, {minutes}, {name} and {node_id}
    restored_message: str | None = DEFAULT_NODE_ONLINE_MESSAGE  # None = off


@dataclass(frozen=True, slots=True)
class Config:
    websocket_url: str
    buzzer: BuzzerConfig | None  # required only when sensor nodes are configured
    cancel_window: float
    nodes: Mapping[int, NodeConfig]
    thermostats: Mapping[int, ThermostatConfig] = field(default_factory=dict)
    history_file: Path | None = None
    history_min_interval: float = DEFAULT_HISTORY_MIN_INTERVAL  # thermostat readings
    state_file: Path | None = None  # remembers setpoints across restarts while windows are open
    history_max_bytes: int = DEFAULT_HISTORY_MAX_BYTES  # 0 = never rotate
    history_backups: int = DEFAULT_HISTORY_BACKUPS
    alert_script: AlertScript | None = None
    connection_alert: ConnectionAlertConfig | None = None
    node_offline_alert: NodeOfflineConfig | None = None
    lights: Mapping[int, LightConfig] = field(default_factory=dict)
    plugs: Mapping[int, PlugConfig] = field(default_factory=dict)
    plug_history_file: Path | None = None
    plug_history_min_interval: float = DEFAULT_HISTORY_MIN_INTERVAL  # power / energy readings
    remotes: Mapping[int, RemoteConfig] = field(default_factory=dict)


# --- sensors ----------------------------------------------------------------


def _parse_node(raw_id: Any, raw_node: Any, root: Mapping[str, Any]) -> NodeConfig:
    node_id = as_node_id(raw_id, "nodes")
    raw_node = as_object(raw_node, f"Node {node_id}")

    name = raw_node.get("name", "unnamed")
    if not isinstance(name, str):
        raise ConfigError(f"Node {node_id}: invalid name {name!r}")
    label = f"Node {node_id} ({name})"

    def pick(key: str, default_key: str, fallback: Any = None) -> Any:
        return raw_node.get(key, root.get(default_key, fallback))

    quiet_hours = None
    if (raw_quiet := raw_node.get("no_alarm_between")) is not None:
        try:
            quiet_hours = QuietHours.parse(raw_quiet)
        except ValueError as e:
            raise ConfigError(f"{label}: invalid no_alarm_between: {e}") from e

    return NodeConfig(
        node_id=node_id,
        name=name,
        payload=as_ascii(pick("payload", "default_payload"), f"{label}: payload"),
        alert_timeout=as_number(
            pick("alert_timeout_seconds", "default_alert_timeout_seconds", DEFAULT_ALERT_TIMEOUT),
            f"{label}: alert_timeout_seconds",
        ),
        max_sends=as_integer(
            pick("max_tcp_sends", "default_max_tcp_sends"), f"{label}: max_tcp_sends", minimum=1
        ),
        repeat_interval=as_number(
            pick(
                "tcp_repeat_interval_seconds",
                "default_tcp_repeat_interval_seconds",
                DEFAULT_REPEAT_INTERVAL,
            ),
            f"{label}: tcp_repeat_interval_seconds",
        ),
        quiet_hours=quiet_hours,
    )


# --- thermostats ------------------------------------------------------------


def _parse_window_sensors(raw: Any, label: str) -> tuple[int, ...]:
    if not isinstance(raw, list):
        raise ConfigError(f"{label}: window_sensors must be a list of node ids")
    sensors: list[int] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, str)):
            raise ConfigError(f"{label}: invalid window sensor id {item!r}")
        sensor_id = as_node_id(item, f"{label}: window_sensors")
        if sensor_id not in sensors:
            sensors.append(sensor_id)
    return tuple(sensors)


def _parse_thermostat(raw_id: Any, raw: Any, root: Mapping[str, Any]) -> ThermostatConfig:
    node_id = as_node_id(raw_id, "thermostats")
    raw = as_object(raw, f"Thermostat {node_id}")
    name = raw.get("name", "unnamed")
    if not isinstance(name, str):
        raise ConfigError(f"Thermostat {node_id}: invalid name {name!r}")
    label = f"Thermostat {node_id} ({name})"

    min_sp = as_number(raw.get("min_setpoint", DEFAULT_MIN_SETPOINT), f"{label}: min_setpoint")
    max_sp = as_number(raw.get("max_setpoint", DEFAULT_MAX_SETPOINT), f"{label}: max_setpoint")
    if min_sp >= max_sp:
        raise ConfigError(f"{label}: min_setpoint must be lower than max_setpoint")

    return ThermostatConfig(
        node_id=node_id,
        name=name,
        endpoint=as_integer(raw.get("endpoint", 1), f"{label}: endpoint", minimum=0),
        min_setpoint=min_sp,
        max_setpoint=max_sp,
        setpoint_step=as_positive(raw.get("setpoint_step", DEFAULT_SETPOINT_STEP), f"{label}: setpoint_step"),
        window_sensors=_parse_window_sensors(raw.get("window_sensors", []), label),
        window_open_delay=as_number(
            raw.get("window_open_delay_seconds", DEFAULT_WINDOW_OPEN_DELAY),
            f"{label}: window_open_delay_seconds",
        ),
        window_repeat_interval=as_positive(
            raw.get("window_repeat_interval_seconds", DEFAULT_WINDOW_REPEAT_INTERVAL),
            f"{label}: window_repeat_interval_seconds",
        ),
        window_restore=as_boolean(
            raw.get("window_restore_setpoint", root.get("default_window_restore_setpoint", True)),
            f"{label}: window_restore_setpoint",
        ),
    )


_T = TypeVar("_T", NodeConfig, ThermostatConfig)


def _parse_all(raw_items: Mapping[str, Any], parse: Callable[[Any, Any], _T], section: str) -> dict[int, _T]:
    items: dict[int, _T] = {}
    for raw_id, raw_item in raw_items.items():
        item = parse(raw_id, raw_item)
        if item.node_id in items:
            raise ConfigError(f"{section}: node id {item.node_id} is configured more than once")
        items[item.node_id] = item
    return items


# --- alerts (external script) -----------------------------------------------


def _parse_command(value: Any, base_dir: Path | None) -> tuple[str, ...]:
    parts = [value] if isinstance(value, str) else value
    if not isinstance(parts, list) or not parts or not all(isinstance(p, str) and p for p in parts):
        raise ConfigError("alert_script: expected a program path or a non-empty list [program, arg, ...]")
    program = parts[0]
    # A path with a directory part is relative to the config file; bare names are looked up on PATH.
    if base_dir is not None and ("/" in program or os.sep in program) and not Path(program).is_absolute():
        program = str(base_dir / program)
    return (program, *parts[1:])


def _optional_template(raw: Mapping[str, Any], key: str, default: str, fields: tuple[str, ...]) -> str | None:
    """A message setting where an explicit null switches the message off."""
    value = raw.get(key, default)
    return None if value is None else as_template(value, key, fields)


def _parse_connection_alert(raw: Mapping[str, Any], after: Any) -> ConnectionAlertConfig:
    return ConnectionAlertConfig(
        after=as_positive(after, "connection_lost_alert_seconds"),
        message=as_template(
            raw.get("connection_lost_message", DEFAULT_CONNECTION_MESSAGE),
            "connection_lost_message",
            _CONNECTION_FIELDS,
        ),
        max_sends=as_integer(
            raw.get("connection_lost_max_sends", DEFAULT_CONNECTION_ALERT_SENDS),
            "connection_lost_max_sends",
            minimum=1,
        ),
        repeat_interval=as_number(
            raw.get("connection_lost_repeat_interval_seconds", DEFAULT_CONNECTION_ALERT_REPEAT),
            "connection_lost_repeat_interval_seconds",
        ),
        restored_message=_optional_template(
            raw, "connection_restored_message", DEFAULT_RESTORED_MESSAGE, _CONNECTION_FIELDS
        ),
    )


def _parse_node_offline_alert(raw: Mapping[str, Any], after: Any) -> NodeOfflineConfig:
    return NodeOfflineConfig(
        after=as_positive(after, "node_offline_alert_seconds"),
        message=as_template(
            raw.get("node_offline_message", DEFAULT_NODE_OFFLINE_MESSAGE),
            "node_offline_message",
            _NODE_FIELDS,
        ),
        restored_message=_optional_template(
            raw, "node_online_message", DEFAULT_NODE_ONLINE_MESSAGE, _NODE_FIELDS
        ),
    )


_ALERT_SWITCHES = ("connection_lost_alert_seconds", "node_offline_alert_seconds")


def _parse_alerts(
    raw: Mapping[str, Any], base_dir: Path | None
) -> tuple[AlertScript | None, ConnectionAlertConfig | None, NodeOfflineConfig | None]:
    """Alerts are enabled by configuring `alert_script`; each can be switched off with null seconds."""
    if "connection_lost_payload" in raw:
        raise ConfigError(
            "connection_lost_payload is no longer supported: alerts now run 'alert_script' "
            "instead of using the buzzer."
        )
    # `connection_lost_script*` are the older names of the same settings.
    script_raw = raw.get("alert_script", raw.get("connection_lost_script"))
    switches = {key: raw.get(key) for key in _ALERT_SWITCHES if key in raw}

    if script_raw is None:
        if any(value is not None for value in switches.values()):
            raise ConfigError(f"{next(k for k, v in switches.items() if v is not None)} needs alert_script.")
        return None, None, None

    script = AlertScript(
        command=_parse_command(script_raw, base_dir),
        timeout=as_positive(
            raw.get(
                "alert_script_timeout_seconds",
                raw.get("connection_lost_script_timeout_seconds", DEFAULT_SCRIPT_TIMEOUT),
            ),
            "alert_script_timeout_seconds",
        ),
    )
    connection_after = switches.get("connection_lost_alert_seconds", DEFAULT_CONNECTION_ALERT_AFTER)
    offline_after = switches.get("node_offline_alert_seconds", DEFAULT_NODE_OFFLINE_AFTER)
    return (
        script,
        None if connection_after is None else _parse_connection_alert(raw, connection_after),
        None if offline_after is None else _parse_node_offline_alert(raw, offline_after),
    )


# --- files ------------------------------------------------------------------


def _parse_path(raw: Mapping[str, Any], key: str, default: str | None, base_dir: Path | None) -> Path | None:
    """Optional file setting: absent -> `default`, explicit null -> disabled."""
    value = raw.get(key, default)
    if value is None:
        return None
    path = Path(as_string(value, key))
    return base_dir / path if base_dir is not None and not path.is_absolute() else path


def _parse_history_file(
    raw: Mapping[str, Any], key: str, default: str, enabled_by_default: bool, base_dir: Path | None
) -> Path | None:
    path = _parse_path(raw, key, default if enabled_by_default else None, base_dir)
    if path is not None and path.suffix.lower() == ".csv":
        raise ConfigError(
            f"{key}: the history is written as JSON lines - use a .jsonl file name "
            f"(e.g. {default!r}), not {path.name!r}."
        )
    return path


# --- top level --------------------------------------------------------------


def _parse_buzzer(raw: Mapping[str, Any]) -> BuzzerConfig:
    return BuzzerConfig(
        host=as_string(raw.get("buzzer_host"), "buzzer_host"),
        port=as_integer(raw.get("buzzer_port"), "buzzer_port", minimum=1, maximum=65535),
    )


def _check_distinct_ids(
    nodes: Mapping[int, Any],
    thermostats: Mapping[int, ThermostatConfig],
    lights: Mapping[int, Any],
    plugs: Mapping[int, Any],
    remotes: Mapping[int, Any],
) -> None:
    """One node id is one physical device: it cannot be two kinds of device."""
    groups = {
        "sensor": nodes.keys(),
        "thermostat": thermostats.keys(),
        "light": lights.keys(),
        "plug": plugs.keys(),
        "remote": remotes.keys(),
    }
    names = list(groups)
    for i, first in enumerate(names):
        for second in names[i + 1 :]:
            if overlap := groups[first] & groups[second]:
                raise ConfigError(f"Node ids {sorted(overlap)} are configured as both {first} and {second}.")
    for thermostat in thermostats.values():
        if clash := set(thermostat.window_sensors) & thermostats.keys():
            raise ConfigError(
                f"{thermostat.label}: window_sensors {sorted(clash)} are thermostats, not sensors."
            )


def parse_config(raw: Any, base_dir: Path | None = None) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("Top-level configuration must be a JSON object.")

    raw_nodes = as_object(raw.get("nodes"), "nodes")
    raw_thermostats = as_object(raw.get("thermostats"), "thermostats")
    raw_lights = as_object(raw.get("lights"), "lights")
    raw_plugs = as_object(raw.get("plugs"), "plugs")
    raw_remotes = as_object(raw.get("remotes"), "remotes")
    if not (raw_nodes or raw_thermostats or raw_lights or raw_plugs or raw_remotes):
        raise ConfigError(
            "Configure at least one entry in 'nodes', 'thermostats', 'lights', 'plugs' or 'remotes'."
        )

    nodes = _parse_all(raw_nodes, lambda i, n: _parse_node(i, n, raw), "nodes")
    thermostats = _parse_all(raw_thermostats, lambda i, t: _parse_thermostat(i, t, raw), "thermostats")

    presets = (
        parse_presets(raw["color_presets"], "color_presets") if "color_presets" in raw else DEFAULT_PRESETS
    )
    lights = parse_lights(raw_lights)
    plugs = parse_plugs(raw_plugs)
    remotes = parse_remotes(raw_remotes, KnownDevices(lights, plugs, presets))
    _check_distinct_ids(nodes, thermostats, lights, plugs, remotes)

    alert_script, connection_alert, node_offline_alert = _parse_alerts(raw, base_dir)
    return Config(
        websocket_url=as_string(raw.get("websocket_url"), "websocket_url"),
        buzzer=_parse_buzzer(raw) if nodes else None,  # the buzzer is only needed for sensor alarms
        cancel_window=as_number(
            raw.get("alarm_cancel_window_seconds", DEFAULT_CANCEL_WINDOW), "alarm_cancel_window_seconds"
        ),
        nodes=nodes,
        thermostats=thermostats,
        history_file=_parse_history_file(
            raw, "thermostat_history_file", DEFAULT_HISTORY_FILE, bool(thermostats), base_dir
        ),
        plug_history_file=_parse_history_file(
            raw, "plug_history_file", DEFAULT_PLUG_HISTORY_FILE, bool(plugs), base_dir
        ),
        plug_history_min_interval=as_number(
            raw.get("plug_history_min_interval_seconds", DEFAULT_HISTORY_MIN_INTERVAL),
            "plug_history_min_interval_seconds",
        ),
        plugs=plugs,
        history_min_interval=as_number(
            raw.get("thermostat_history_min_interval_seconds", DEFAULT_HISTORY_MIN_INTERVAL),
            "thermostat_history_min_interval_seconds",
        ),
        state_file=_parse_path(
            raw,
            "state_file",
            DEFAULT_STATE_FILE if any(t.window_sensors for t in thermostats.values()) else None,
            base_dir,
        ),
        history_max_bytes=as_integer(
            raw.get("history_max_bytes", raw.get("thermostat_history_max_bytes", DEFAULT_HISTORY_MAX_BYTES)),
            "history_max_bytes",
            minimum=0,
        ),
        history_backups=as_integer(
            raw.get("history_backups", raw.get("thermostat_history_backups", DEFAULT_HISTORY_BACKUPS)),
            "history_backups",
            minimum=0,
        ),
        alert_script=alert_script,
        connection_alert=connection_alert,
        node_offline_alert=node_offline_alert,
        lights=lights,
        remotes=remotes,
    )


def load_config(path: Path) -> Config:
    try:
        with path.open(encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        raise ConfigError(f"Unable to load configuration from {path}: {e}") from e
    return parse_config(raw, base_dir=path.resolve().parent)
