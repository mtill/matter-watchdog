"""Configuration loading: JSON file -> immutable dataclasses.

The JSON file only says what exists and how to reach it: the server, the buzzer, the e-mail script and
the device inventory (node ids, names, endpoints, hard limits). All behaviour is written as Python
rules (see rules/). Every object is checked for unknown keys, so a typo is an error instead of a
silent default; options of the former JSON behaviours get a pointer to the rules.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .device_config import (
    LightConfig,
    PlugConfig,
    RemoteConfig,
    SensorConfig,
    ThermostatConfig,
    parse_lights,
    parse_plugs,
    parse_remotes,
    parse_sensors,
    parse_thermostats,
)
from .validation import (
    ConfigError,
    as_integer,
    as_list,
    as_object,
    as_positive,
    as_string,
    check_keys,
)

__all__ = [
    "AlertPolicy",
    "AlertScript",
    "BuzzerConfig",
    "Config",
    "ConfigError",
    "LightConfig",
    "NtfyConfig",
    "PlugConfig",
    "RemoteConfig",
    "RulesConfig",
    "SensorConfig",
    "TelegramConfig",
    "ThermostatConfig",
    "load_config",
    "parse_config",
]

log = logging.getLogger(__name__)

DEFAULT_STATE_FILE = "watchdog_state.json"
DEFAULT_SCRIPT_TIMEOUT = 60.0
DEFAULT_STATUS_FILE = "watchdog_status.json"
DEFAULT_HISTORY_FILE = "watchdog_history.jsonl"
DEFAULT_COOLDOWN_SECONDS = 60.0
DEFAULT_MAX_PER_HOUR = 30


@dataclass(frozen=True, slots=True)
class RulesConfig:
    """Python rule files: every `*.py` in `directory` (and the single `files`) is loaded at start."""

    directory: Path | None  # None = only `files`
    files: tuple[Path, ...] = ()
    settings: Mapping[str, Any] = field(default_factory=dict)  # free-form values for the rules (`w.settings`)


@dataclass(frozen=True, slots=True)
class BuzzerConfig:
    host: str
    port: int


@dataclass(frozen=True, slots=True)
class AlertScript:
    """External program (e.g. sends an e-mail); the message is appended as its last argument."""

    command: tuple[str, ...]
    timeout: float = DEFAULT_SCRIPT_TIMEOUT


@dataclass(frozen=True, slots=True)
class NtfyConfig:
    """Push notifications through an ntfy server (https://ntfy.sh or your own)."""

    url: str
    topic: str
    token: str | None = None
    priority: str | None = None
    timeout: float = 15.0


@dataclass(frozen=True, slots=True)
class TelegramConfig:
    bot_token: str
    chat_id: str
    timeout: float = 15.0


@dataclass(frozen=True, slots=True)
class AlertPolicy:
    """Applied to every `w.notify`: identical messages within `cooldown_seconds` are sent once, and at most
    `max_per_hour` messages go out (the rest is counted and reported with the next one)."""

    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS
    max_per_hour: int = DEFAULT_MAX_PER_HOUR


@dataclass(frozen=True, slots=True)
class Config:
    websocket_url: str
    buzzer: BuzzerConfig | None = None
    alert_script: AlertScript | None = None
    sensors: Mapping[int, SensorConfig] = field(default_factory=dict)
    thermostats: Mapping[int, ThermostatConfig] = field(default_factory=dict)
    lights: Mapping[int, LightConfig] = field(default_factory=dict)
    plugs: Mapping[int, PlugConfig] = field(default_factory=dict)
    remotes: Mapping[int, RemoteConfig] = field(default_factory=dict)
    rules: RulesConfig | None = None
    state_file: Path | None = None  # the rules' persistent `w.state`
    status_file: Path | None = None  # snapshot written by the daemon for `rules status`
    history_file: Path | None = None  # JSON lines: what changed, what the rules did
    alert_ntfy: NtfyConfig | None = None
    alert_telegram: TelegramConfig | None = None
    alert_policy: AlertPolicy = field(default_factory=AlertPolicy)

    @property
    def names(self) -> dict[int, str]:
        """Every inventory device: node id -> name."""
        groups = (self.sensors, self.thermostats, self.lights, self.plugs, self.remotes)
        return {d.node_id: d.name for group in groups for d in group.values()}


_TOP_LEVEL_KEYS = (
    "server", "buzzer", "alerts", "sensors", "thermostats", "lights", "plugs", "remotes", "rules", "state_file",
    "data_dir", "status_file", "history_file",
)  # fmt: skip


def _parse_buzzer(raw: Any) -> BuzzerConfig:
    raw = as_object(raw, "buzzer")
    check_keys(raw, ("host", "port"), "buzzer")
    return BuzzerConfig(
        host=as_string(raw.get("host"), "buzzer.host"),
        port=as_integer(raw.get("port"), "buzzer.port", minimum=1, maximum=65535),
    )


def _parse_command(value: Any, base_dir: Path | None) -> tuple[str, ...]:
    parts = [value] if isinstance(value, str) else value
    if not isinstance(parts, list) or not parts or not all(isinstance(p, str) and p for p in parts):
        raise ConfigError("alerts.script: expected a program path or a non-empty list [program, arg, ...]")
    program = parts[0]
    # A path with a directory part is relative to the config file; bare names are looked up on PATH.
    if base_dir is not None and ("/" in program or os.sep in program) and not Path(program).is_absolute():
        program = str(base_dir / program)
    return (program, *parts[1:])


def _secret(raw: Mapping[str, Any], key: str, where: str) -> str | None:
    """A secret given as `key` or, to keep it out of the file, as `key_env` (the name of an environment variable).
    An unset variable is a warning, not an error: unrelated commands (`thermostat status`) must not fail for it."""
    value, env = raw.get(key), raw.get(f"{key}_env")
    if value is not None and env is not None:
        raise ConfigError(f"{where}: give either '{key}' or '{key}_env', not both.")
    if env is not None:
        name = as_string(env, f"{where}.{key}_env")
        found = os.environ.get(name)
        if not found:
            log.warning("%s.%s_env: environment variable %r is not set.", where, key, name)
        return found or None
    return None if value is None else as_string(value, f"{where}.{key}")


def _parse_ntfy(raw: Any) -> NtfyConfig | None:
    if raw is None:
        return None
    section = as_object(raw, "alerts.ntfy")
    check_keys(section, ("url", "topic", "token", "token_env", "priority", "timeout_seconds"), "alerts.ntfy")
    return NtfyConfig(
        url=as_string(section.get("url", "https://ntfy.sh"), "alerts.ntfy.url").rstrip("/"),
        topic=as_string(section.get("topic"), "alerts.ntfy.topic"),
        token=_secret(section, "token", "alerts.ntfy"),
        priority=None if section.get("priority") is None else as_string(section["priority"], "alerts.ntfy.priority"),
        timeout=as_positive(section.get("timeout_seconds", 15), "alerts.ntfy.timeout_seconds"),
    )


def _parse_telegram(raw: Any) -> TelegramConfig | None:
    if raw is None:
        return None
    section = as_object(raw, "alerts.telegram")
    check_keys(section, ("bot_token", "bot_token_env", "chat_id", "timeout_seconds"), "alerts.telegram")
    token = _secret(section, "bot_token", "alerts.telegram")
    if token is None:
        if section.get("bot_token_env") is None:
            raise ConfigError("alerts.telegram: needs 'bot_token' or 'bot_token_env'.")
        return None  # the variable is not set (warned above): this channel stays off
    chat_id = section.get("chat_id")
    if isinstance(chat_id, int) and not isinstance(chat_id, bool):
        chat_id = str(chat_id)
    return TelegramConfig(
        bot_token=token,
        chat_id=as_string(chat_id, "alerts.telegram.chat_id"),
        timeout=as_positive(section.get("timeout_seconds", 15), "alerts.telegram.timeout_seconds"),
    )


def _parse_alerts(raw: Any, base_dir: Path | None) -> tuple[AlertScript | None, NtfyConfig | None, TelegramConfig | None, AlertPolicy]:
    alerts = as_object(raw, "alerts")
    check_keys(
        alerts,
        ("script", "script_timeout_seconds", "ntfy", "telegram", "cooldown_seconds", "max_per_hour"),
        "alerts",
    )
    script: AlertScript | None = None
    if alerts.get("script") is None:
        if alerts.get("script_timeout_seconds") is not None:
            raise ConfigError("alerts.script_timeout_seconds needs alerts.script.")
    else:
        script = AlertScript(
            command=_parse_command(alerts["script"], base_dir),
            timeout=as_positive(
                alerts.get("script_timeout_seconds", DEFAULT_SCRIPT_TIMEOUT), "alerts.script_timeout_seconds"
            ),
        )
    cooldown = alerts.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS)
    policy = AlertPolicy(
        cooldown_seconds=0.0 if cooldown == 0 else as_positive(cooldown, "alerts.cooldown_seconds"),
        max_per_hour=as_integer(alerts.get("max_per_hour", DEFAULT_MAX_PER_HOUR), "alerts.max_per_hour", minimum=1),
    )
    return script, _parse_ntfy(alerts.get("ntfy")), _parse_telegram(alerts.get("telegram")), policy


def _parse_rules(raw: Any, base_dir: Path | None) -> RulesConfig | None:
    """`"rules": "rules"` (a directory) or `{ "dir": ..., "files": [...], "settings": {...} }`."""
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = {"dir": raw}
    section = as_object(raw, "rules")
    check_keys(section, ("dir", "files", "settings"), "rules")

    def resolve(value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() or base_dir is None else base_dir / path

    directory = resolve(as_string(section["dir"], "rules.dir")) if section.get("dir") is not None else None
    files = tuple(
        resolve(as_string(f, f"rules.files[{i}]")) for i, f in enumerate(as_list(section.get("files"), "rules.files"))
    )
    if directory is None and not files:
        raise ConfigError("rules: give a 'dir' and/or a list of 'files'.")
    return RulesConfig(directory, files, as_object(section.get("settings"), "rules.settings"))


def _parse_path(raw: Mapping[str, Any], key: str, default: str | None, base_dir: Path | None) -> Path | None:
    """Optional file setting: absent -> `default`, explicit null -> disabled."""
    value = raw.get(key, default)
    if value is None:
        return None
    path = Path(as_string(value, key))
    return base_dir / path if base_dir is not None and not path.is_absolute() else path


def _check_distinct_ids(**groups: Mapping[int, Any]) -> None:
    """One node id is one physical device: it cannot be two kinds of device."""
    names = list(groups)
    for i, first in enumerate(names):
        for second in names[i + 1 :]:
            if overlap := groups[first].keys() & groups[second].keys():
                raise ConfigError(f"Node ids {sorted(overlap)} are configured as both {first} and {second}.")


def parse_config(raw: Any, base_dir: Path | None = None) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("Top-level configuration must be a JSON object.")
    check_keys(raw, _TOP_LEVEL_KEYS, "config")

    server = as_object(raw.get("server"), "server")
    check_keys(server, ("url",), "server")

    sensors = parse_sensors(raw.get("sensors"))
    thermostats = parse_thermostats(raw.get("thermostats"))
    lights = parse_lights(raw.get("lights"))
    plugs = parse_plugs(raw.get("plugs"))
    remotes = parse_remotes(raw.get("remotes"))
    _check_distinct_ids(sensors=sensors, thermostats=thermostats, lights=lights, plugs=plugs, remotes=remotes)
    rules = _parse_rules(raw.get("rules"), base_dir)
    files_dir = _parse_path(raw, "data_dir", None, base_dir) or base_dir  # where the daemon keeps its own files
    script, ntfy, telegram, policy = _parse_alerts(raw.get("alerts"), base_dir)

    return Config(
        websocket_url=as_string(server.get("url"), "server.url"),
        buzzer=_parse_buzzer(raw["buzzer"]) if raw.get("buzzer") is not None else None,
        alert_script=script,
        alert_ntfy=ntfy,
        alert_telegram=telegram,
        alert_policy=policy,
        sensors=sensors,
        thermostats=thermostats,
        lights=lights,
        plugs=plugs,
        remotes=remotes,
        rules=rules,
        state_file=_parse_path(raw, "state_file", DEFAULT_STATE_FILE if rules else None, files_dir),
        status_file=_parse_path(raw, "status_file", DEFAULT_STATUS_FILE if rules else None, files_dir),
        history_file=_parse_path(raw, "history_file", DEFAULT_HISTORY_FILE if rules else None, files_dir),
    )


def load_config(path: Path) -> Config:
    try:
        with path.open(encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        raise ConfigError(f"Unable to load configuration from {path}: {e}") from e
    return parse_config(raw, base_dir=path.resolve().parent)
