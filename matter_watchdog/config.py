"""Configuration loading: JSON file -> immutable dataclasses.

Nothing else in the program touches raw JSON. Field validators are in validation.py.
Every object is checked for unknown keys, so a typo is an error instead of a silent default.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .device_config import (
    DEFAULT_PRESETS,
    DEFAULT_WINDOW_OPEN_DELAY,
    DEFAULT_WINDOW_REPEAT_INTERVAL,
    KnownDevices,
    LightConfig,
    PlugConfig,
    RemoteConfig,
    parse_lights,
    parse_plugs,
    parse_presets,
    parse_remotes,
)
from .quiet_hours import QuietHours
from .schedule import ScheduleEntry, parse_time
from .validation import (
    ConfigError,
    as_ascii,
    as_boolean,
    as_id_list,
    as_integer,
    as_list,
    as_name,
    as_number,
    as_object,
    as_positive,
    as_string,
    as_template,
    check_keys,
    parse_devices,
)

__all__ = [
    "AlertScript",
    "BuzzerConfig",
    "Config",
    "ConfigError",
    "ConnectionAlertConfig",
    "ExtraAlert",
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
DEFAULT_STATE_FILE = "watchdog_state.json"
DEFAULT_MIN_SETPOINT = 5.5  # LILJEBAGGE minimum
DEFAULT_MAX_SETPOINT = 30.0
DEFAULT_SETPOINT_STEP = 0.5  # LILJEBAGGE resolution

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
class ExtraAlert:
    """One rule: buzzer if the sensor has been open for `timeout` seconds *and* every given filter matches.

    `months` (calendar months 1-12) and `hours` (a daily window, may cross midnight) are both
    optional, at least one is set. With both set, both must match (e.g. winter AND night).
    A sensor can have several rules; any rule that matches alerts.
    """

    timeout: float
    months: frozenset[int] | None = None
    hours: QuietHours | None = None  # (reused window type: here it says when to alert, not when to be quiet)

    def active(self, now: datetime) -> bool:
        return (self.months is None or now.month in self.months) and (
            self.hours is None or self.hours.contains(now.time())
        )


@dataclass(frozen=True, slots=True)
class NodeConfig:
    """A contact sensor that triggers the buzzer."""

    node_id: int
    name: str
    payload: str
    alert_timeout: float | None  # seconds open before the buzzer sounds; None = no alert for this sensor
    max_sends: int
    repeat_interval: float
    quiet_hours: QuietHours | None = None
    extra_alerts: tuple[ExtraAlert, ...] = ()  # () = none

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
    # Daily schedule: at each entry's time the setpoint is set to its value (sorted by time).
    schedule: tuple[ScheduleEntry, ...] = ()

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
    state_file: Path | None = None  # remembers setpoints / plug states across restarts while windows are open
    alert_script: AlertScript | None = None
    connection_alert: ConnectionAlertConfig | None = None
    node_offline_alert: NodeOfflineConfig | None = None
    lights: Mapping[int, LightConfig] = field(default_factory=dict)
    plugs: Mapping[int, PlugConfig] = field(default_factory=dict)
    remotes: Mapping[int, RemoteConfig] = field(default_factory=dict)


# --- sensors (buzzer) -------------------------------------------------------

_SENSOR_SETTINGS = (
    "payload", "alert_timeout_seconds", "max_sends", "repeat_interval_seconds", "extra_alerts",
)  # fmt: skip


def _parse_buzzer(raw: Any) -> tuple[BuzzerConfig, float, dict[str, Any]]:
    """The `buzzer` section: connection, cancel gesture window and the defaults sensors inherit."""
    raw = as_object(raw, "buzzer")
    check_keys(raw, ("host", "port", "cancel_window_seconds", "defaults"), "buzzer")
    defaults = as_object(raw.get("defaults"), "buzzer.defaults")
    check_keys(defaults, _SENSOR_SETTINGS, "buzzer.defaults")
    buzzer = BuzzerConfig(
        host=as_string(raw.get("host"), "buzzer.host"),
        port=as_integer(raw.get("port"), "buzzer.port", minimum=1, maximum=65535),
    )
    cancel_window = as_number(
        raw.get("cancel_window_seconds", DEFAULT_CANCEL_WINDOW), "buzzer.cancel_window_seconds"
    )
    return buzzer, cancel_window, defaults


def _optional_number(value: Any, label: str) -> float | None:
    """A non-negative number; an explicit null switches the feature off."""
    return None if value is None else as_number(value, label)


def _parse_extra_alert(value: Any, where: str) -> ExtraAlert:
    """`{"timeout_seconds": 600, "months": [11, 12, 1, 2, 3], "hours": ["21:00", "06:00"]}`"""
    obj = as_object(value, where)
    check_keys(obj, ("timeout_seconds", "months", "hours"), where)
    timeout = as_positive(obj.get("timeout_seconds"), f"{where}.timeout_seconds")
    months = hours = None
    if (raw_months := obj.get("months")) is not None:
        listed = [
            as_integer(m, f"{where}.months", minimum=1, maximum=12)
            for m in as_list(raw_months, f"{where}.months")
        ]
        if not listed:
            raise ConfigError(f"{where}: 'months' needs at least one month (1-12)")
        if len(set(listed)) != len(listed):
            raise ConfigError(f"{where}: months must be unique")
        months = frozenset(listed)
    if (raw_hours := obj.get("hours")) is not None:
        try:
            hours = QuietHours.parse(raw_hours)
        except ValueError as e:
            raise ConfigError(f"{where}.hours: {e}") from e
    if months is None and hours is None:
        raise ConfigError(f"{where}: give 'months' and/or 'hours' (otherwise use alert_timeout_seconds)")
    return ExtraAlert(timeout=timeout, months=months, hours=hours)


def _parse_extra_alerts(value: Any, label: str) -> tuple[ExtraAlert, ...]:
    if value is None:
        return ()
    where = f"{label}: extra_alerts"
    return tuple(_parse_extra_alert(item, f"{where}[{i}]") for i, item in enumerate(as_list(value, where)))


def _parse_sensor(raw: dict[str, Any], node_id: int, defaults: Mapping[str, Any]) -> NodeConfig:
    name = as_name(raw, "Sensor", node_id)
    label = f"Sensor {node_id} ({name})"
    check_keys(raw, ("node_id", "name", "quiet_hours", *_SENSOR_SETTINGS), label)

    def pick(key: str, fallback: Any = None) -> Any:
        return raw.get(key, defaults.get(key, fallback))

    quiet_hours = None
    if (raw_quiet := raw.get("quiet_hours")) is not None:
        try:
            quiet_hours = QuietHours.parse(raw_quiet)
        except ValueError as e:
            raise ConfigError(f"{label}: invalid quiet_hours: {e}") from e

    return NodeConfig(
        node_id=node_id,
        name=name,
        payload=as_ascii(pick("payload"), f"{label}: payload"),
        alert_timeout=_optional_number(
            pick("alert_timeout_seconds", DEFAULT_ALERT_TIMEOUT), f"{label}: alert_timeout_seconds"
        ),
        max_sends=as_integer(pick("max_sends"), f"{label}: max_sends", minimum=1),
        repeat_interval=as_number(
            pick("repeat_interval_seconds", DEFAULT_REPEAT_INTERVAL), f"{label}: repeat_interval_seconds"
        ),
        quiet_hours=quiet_hours,
        extra_alerts=_parse_extra_alerts(pick("extra_alerts"), label),
    )





# --- thermostats ------------------------------------------------------------


def _parse_schedule(raw: Any, label: str, min_sp: float, max_sp: float) -> tuple[ScheduleEntry, ...]:
    entries: list[ScheduleEntry] = []
    for i, item in enumerate(as_list(raw, f"{label}: schedule")):
        where = f"{label}: schedule[{i}]"
        item = as_object(item, where)
        check_keys(item, ("time", "setpoint"), where)
        try:
            at = parse_time(item.get("time"))
        except ValueError as e:
            raise ConfigError(f"{where}: invalid time: {e}") from e
        setpoint = as_number(item.get("setpoint"), f"{where}: setpoint")
        if not min_sp <= setpoint <= max_sp:
            raise ConfigError(f"{where}: setpoint {setpoint:g} is outside {min_sp:g}-{max_sp:g} degC")
        entries.append(ScheduleEntry(at, setpoint))
    if len({e.time for e in entries}) != len(entries):
        raise ConfigError(f"{label}: schedule has two entries at the same time")
    return tuple(sorted(entries, key=lambda e: e.time))



def _parse_thermostat(raw: dict[str, Any], node_id: int) -> ThermostatConfig:
    name = as_name(raw, "Thermostat", node_id)
    label = f"Thermostat {node_id} ({name})"
    check_keys(raw, ("node_id", "name", "endpoint", "setpoint", "window", "schedule"), label)

    setpoint = as_object(raw.get("setpoint"), f"{label}: setpoint")
    check_keys(setpoint, ("min", "max", "step"), f"{label}: setpoint")
    min_sp = as_number(setpoint.get("min", DEFAULT_MIN_SETPOINT), f"{label}: setpoint.min")
    max_sp = as_number(setpoint.get("max", DEFAULT_MAX_SETPOINT), f"{label}: setpoint.max")
    if min_sp >= max_sp:
        raise ConfigError(f"{label}: setpoint.min must be lower than setpoint.max")

    window = as_object(raw.get("window"), f"{label}: window")
    check_keys(window, ("sensors", "open_delay_seconds", "repeat_interval_seconds", "restore_setpoint"),
               f"{label}: window")

    return ThermostatConfig(
        node_id=node_id,
        name=name,
        endpoint=as_integer(raw.get("endpoint", 1), f"{label}: endpoint", minimum=0),
        min_setpoint=min_sp,
        max_setpoint=max_sp,
        setpoint_step=as_positive(setpoint.get("step", DEFAULT_SETPOINT_STEP), f"{label}: setpoint.step"),
        window_sensors=as_id_list(window.get("sensors"), f"{label}: window", "sensors", "window sensor"),
        window_open_delay=as_number(
            window.get("open_delay_seconds", DEFAULT_WINDOW_OPEN_DELAY), f"{label}: window.open_delay_seconds"
        ),
        window_repeat_interval=as_positive(
            window.get("repeat_interval_seconds", DEFAULT_WINDOW_REPEAT_INTERVAL),
            f"{label}: window.repeat_interval_seconds",
        ),
        window_restore=as_boolean(window.get("restore_setpoint", True), f"{label}: window.restore_setpoint"),
        schedule=_parse_schedule(raw.get("schedule"), label, min_sp, max_sp),
    )


# --- alerts (external script) -----------------------------------------------


def _parse_command(value: Any, base_dir: Path | None) -> tuple[str, ...]:
    parts = [value] if isinstance(value, str) else value
    if not isinstance(parts, list) or not parts or not all(isinstance(p, str) and p for p in parts):
        raise ConfigError("alerts.script: expected a program path or a non-empty list [program, arg, ...]")
    program = parts[0]
    # A path with a directory part is relative to the config file; bare names are looked up on PATH.
    if base_dir is not None and ("/" in program or os.sep in program) and not Path(program).is_absolute():
        program = str(base_dir / program)
    return (program, *parts[1:])


def _optional_template(raw: Mapping[str, Any], key: str, default: str, fields: tuple[str, ...], label: str) -> str | None:
    """A message setting where an explicit null switches the message off."""
    value = raw.get(key, default)
    return None if value is None else as_template(value, f"{label}.{key}", fields)


def _parse_connection_alert(raw: Any) -> ConnectionAlertConfig:
    label = "alerts.connection_lost"
    raw = as_object(raw, label)
    check_keys(raw, ("after_seconds", "message", "restored_message", "max_sends", "repeat_interval_seconds"), label)
    return ConnectionAlertConfig(
        after=as_positive(raw.get("after_seconds", DEFAULT_CONNECTION_ALERT_AFTER), f"{label}.after_seconds"),
        message=as_template(
            raw.get("message", DEFAULT_CONNECTION_MESSAGE), f"{label}.message", _CONNECTION_FIELDS
        ),
        max_sends=as_integer(
            raw.get("max_sends", DEFAULT_CONNECTION_ALERT_SENDS), f"{label}.max_sends", minimum=1
        ),
        repeat_interval=as_number(
            raw.get("repeat_interval_seconds", DEFAULT_CONNECTION_ALERT_REPEAT),
            f"{label}.repeat_interval_seconds",
        ),
        restored_message=_optional_template(
            raw, "restored_message", DEFAULT_RESTORED_MESSAGE, _CONNECTION_FIELDS, label
        ),
    )


def _parse_node_offline_alert(raw: Any) -> NodeOfflineConfig:
    label = "alerts.node_offline"
    raw = as_object(raw, label)
    check_keys(raw, ("after_seconds", "message", "restored_message"), label)
    return NodeOfflineConfig(
        after=as_positive(raw.get("after_seconds", DEFAULT_NODE_OFFLINE_AFTER), f"{label}.after_seconds"),
        message=as_template(
            raw.get("message", DEFAULT_NODE_OFFLINE_MESSAGE), f"{label}.message", _NODE_FIELDS
        ),
        restored_message=_optional_template(
            raw, "restored_message", DEFAULT_NODE_ONLINE_MESSAGE, _NODE_FIELDS, label
        ),
    )


def _parse_alerts(
    raw: Any, base_dir: Path | None
) -> tuple[AlertScript | None, ConnectionAlertConfig | None, NodeOfflineConfig | None]:
    """Alerts are enabled by setting `alerts.script`; each kind can be switched off with null."""
    alerts = as_object(raw, "alerts")
    check_keys(alerts, ("script", "script_timeout_seconds", "connection_lost", "node_offline"), "alerts")
    if alerts.get("script") is None:
        for key in ("script_timeout_seconds", "connection_lost", "node_offline"):
            if alerts.get(key) is not None:
                raise ConfigError(f"alerts.{key} needs alerts.script.")
        return None, None, None

    script = AlertScript(
        command=_parse_command(alerts["script"], base_dir),
        timeout=as_positive(
            alerts.get("script_timeout_seconds", DEFAULT_SCRIPT_TIMEOUT), "alerts.script_timeout_seconds"
        ),
    )
    connection = None if "connection_lost" in alerts and alerts["connection_lost"] is None \
        else _parse_connection_alert(alerts.get("connection_lost"))
    offline = None if "node_offline" in alerts and alerts["node_offline"] is None \
        else _parse_node_offline_alert(alerts.get("node_offline"))
    return script, connection, offline


# --- files ------------------------------------------------------------------


def _parse_path(raw: Mapping[str, Any], key: str, default: str | None, base_dir: Path | None) -> Path | None:
    """Optional file setting: absent -> `default`, explicit null -> disabled."""
    value = raw.get(key, default)
    if value is None:
        return None
    path = Path(as_string(value, key))
    return base_dir / path if base_dir is not None and not path.is_absolute() else path


# --- top level --------------------------------------------------------------

_TOP_LEVEL_KEYS = (
    "server", "buzzer", "sensors", "thermostats", "lights", "plugs", "remotes",
    "color_presets", "alerts", "state_file", "defaults",
)  # fmt: skip

# Keys and key prefixes of the flat format used before the config was restructured.
_LEGACY_KEYS = frozenset({"websocket_url", "nodes", "alert_script", "alarm_cancel_window_seconds"})
_LEGACY_PREFIXES = (
    "buzzer_", "default_", "connection_", "node_offline", "node_online", "alert_script",
    "thermostat_history", "plug_history", "history_",
)  # fmt: skip


def _merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """`override` on top of `base`; objects are merged key by key, everything else (lists too) is replaced."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _parse_defaults(raw: Any) -> dict[str, dict[str, Any]]:
    """Top-level `defaults`: per device type the settings every device of that type starts from."""
    kinds = ("thermostats", "lights", "plugs")
    defaults = as_object(raw, "defaults")
    check_keys(defaults, kinds, "defaults")
    result = {}
    for kind in kinds:
        result[kind] = as_object(defaults.get(kind), f"defaults.{kind}")
        for key in ("node_id", "name"):
            if key in result[kind]:
                raise ConfigError(f"defaults.{kind}: '{key}' is per device and cannot have a default")
    return result


def _with_defaults(raw_items: Any, default: Mapping[str, Any]) -> Any:
    if not default or not isinstance(raw_items, list):
        return raw_items
    return [_merge(default, item) if isinstance(item, dict) else item for item in raw_items]


def _reject_legacy(raw: Mapping[str, Any]) -> None:
    legacy = sorted(k for k in raw if k in _LEGACY_KEYS or k.startswith(_LEGACY_PREFIXES))
    if legacy:
        raise ConfigError(
            f"This is the old flat configuration format (found {', '.join(map(repr, legacy))}). "
            "The format was restructured - see 'Configuration' in the README and config.example.json."
        )


def _check_distinct_ids(
    nodes: Mapping[int, Any],
    thermostats: Mapping[int, ThermostatConfig],
    lights: Mapping[int, Any],
    plugs: Mapping[int, PlugConfig],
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
                f"{thermostat.label}: window.sensors {sorted(clash)} are thermostats, not sensors."
            )
    for plug in plugs.values():
        for kind, ids in groups.items():
            if kind != "sensor" and (clash := set(plug.window_sensors) & set(ids)):
                raise ConfigError(f"{plug.label}: window.sensors {sorted(clash)} are {kind}s, not sensors.")


def parse_config(raw: Any, base_dir: Path | None = None) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("Top-level configuration must be a JSON object.")
    _reject_legacy(raw)
    check_keys(raw, _TOP_LEVEL_KEYS, "config")

    server = as_object(raw.get("server"), "server")
    check_keys(server, ("url",), "server")

    if raw.get("buzzer") is not None:
        buzzer, cancel_window, sensor_defaults = _parse_buzzer(raw["buzzer"])
    elif as_list(raw.get("sensors"), "sensors"):
        raise ConfigError("buzzer: required when 'sensors' are configured.")
    else:
        buzzer, cancel_window, sensor_defaults = None, DEFAULT_CANCEL_WINDOW, {}

    defaults = _parse_defaults(raw.get("defaults"))
    nodes = parse_devices(raw.get("sensors"), lambda r, i: _parse_sensor(r, i, sensor_defaults), "sensors")
    thermostats = parse_devices(_with_defaults(raw.get("thermostats"), defaults["thermostats"]), _parse_thermostat, "thermostats")
    presets = (
        parse_presets(raw["color_presets"], "color_presets") if "color_presets" in raw else DEFAULT_PRESETS
    )
    lights = parse_lights(_with_defaults(raw.get("lights"), defaults["lights"]))
    plugs = parse_plugs(_with_defaults(raw.get("plugs"), defaults["plugs"]))
    remotes = parse_remotes(raw.get("remotes"), KnownDevices(lights, plugs, presets))
    if not (nodes or thermostats or lights or plugs or remotes):
        raise ConfigError(
            "Configure at least one entry in 'sensors', 'thermostats', 'lights', 'plugs' or 'remotes'."
        )
    _check_distinct_ids(nodes, thermostats, lights, plugs, remotes)

    alert_script, connection_alert, node_offline_alert = _parse_alerts(raw.get("alerts"), base_dir)
    return Config(
        websocket_url=as_string(server.get("url"), "server.url"),
        buzzer=buzzer,
        cancel_window=cancel_window,
        nodes=nodes,
        thermostats=thermostats,
        plugs=plugs,
        state_file=_parse_path(
            raw,
            "state_file",
            DEFAULT_STATE_FILE
            if any(t.window_sensors for t in thermostats.values())
            or any(p.window_sensors for p in plugs.values())
            else None,
            base_dir,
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
