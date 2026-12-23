"""The JSON config (comments allowed) says what *exists*; what should *happen* is Python (rules/). Validated once, then immutable."""

import difflib
import logging
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import jsonc
from .errors import SetupError

KINDS = {"contact_sensors": "sensor", "thermostats": "thermostat", "lights": "light", "plugs": "plug", "remotes": "remote", "hygrometers": "hygrometer"}
TOP = ("matter_server", "buzzer", "alerts", *KINDS, "rules_folder", "rule_files", "rule_settings", "data_folder",
       "hygrometer_csv_folder", "dashboard", "api")
ALERTS = ("command", "command_timeout_seconds", "ntfy", "telegram", "repeat_cooldown_seconds", "max_messages_per_hour")
# per kind: the sub-objects that become device options, e.g. thermostats[].setpoint_limits_c {min, max, step} -> min=, max=, step=
DEVICE_OPTIONS = {"thermostat": "setpoint_limits_c", "light": "kelvin_limits"}
DEFAULT_DATA_FOLDER = "data"  # state, history, status and pid file live here, next to the config
FIRST_HYGROMETER_ID = 901  # hygrometers are not Matter devices: they are numbered 901, 902, ... in list order


def unknown_option(key: Any, allowed: Collection[str]) -> str:
    """The message for an option that does not exist, with a "did you mean" hint."""
    hint = difflib.get_close_matches(str(key), list(allowed), n=1)
    return f"unknown option {key!r}. " + (f"Did you mean {hint[0]!r}?" if hint else f"Allowed: {', '.join(allowed)}.")


def check_keys(values: Any, allowed: Collection[str], where: str) -> None:
    if not isinstance(values, dict):
        raise SetupError(f"{where}: expected an object")
    for key in values:
        if key not in allowed:
            raise SetupError(f"{where}: {unknown_option(key, allowed)}")


@dataclass(frozen=True)
class Spec:
    """One configured device."""

    kind: str
    node: int
    name: str
    endpoint: int | None = 1
    options: dict[str, Any] = field(default_factory=dict)
    id: str = ""  # what rules and the REST API call it (empty: a sensor that is not in the config)


@dataclass(frozen=True)
class Config:
    path: Path
    url: str
    buzzer: tuple[str, int] | None
    alerts: dict[str, Any]
    devices: dict[int, Spec]  # node id -> spec (a node id is unique across all sections)
    rules_dir: Path | None
    rules_files: tuple[Path, ...]
    settings: dict[str, Any]
    data_dir: Path
    hygrometer_data: Path
    dashboard: dict[str, Any] | None  # {"host", "port"}; None: no dashboard
    api: dict[str, Any] | None = None  # {"token", "host", "port"}; None: no REST API
    legacy_dir: Path | None = None  # the config folder, when `data_folder` is not set: files from before data/ are moved from there

    @property
    def names(self) -> dict[int, str]:
        return {n: s.name for n, s in self.devices.items()}

    def of_kind(self, kind: str) -> list[int]:
        return [n for n, s in self.devices.items() if s.kind == kind]

    @property
    def state_file(self) -> Path:
        return self.data_dir / "matter_watchdog_state.json"

    @property
    def history_file(self) -> Path:
        return self.data_dir / "matter_watchdog_history.jsonl"

    @property
    def status_file(self) -> Path:
        return self.data_dir / "matter_watchdog_status.json"

    @property
    def pid_file(self) -> Path:
        return self.data_dir / "matter_watchdog.pid"


def prepare_data_dir(cfg: Config) -> None:
    """Create the data folder; a state or history file left next to the config by an older version moves into it
    (the state may hold a setpoint still owed to a thermostat). Never overwrites a file that is already there."""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    if cfg.legacy_dir is None:
        return
    for new in (cfg.state_file, cfg.history_file):
        old = cfg.legacy_dir / new.name
        if old.is_file() and not new.exists():
            old.rename(new)
            logging.getLogger("matter_watchdog").info("Moved %s to %s.", old, new)


def load_config(path: str | Path) -> Config:
    path = Path(path).resolve()
    try:
        raw = jsonc.loads(path.read_text("utf-8"))
    except OSError as e:
        raise SetupError(f"cannot read {path}: {e}") from None
    except ValueError as e:
        raise SetupError(f"{path} is not valid JSON: {e}") from None
    check_keys(raw, TOP, "config")
    base = path.parent

    url = (raw.get("matter_server") or {}).get("url")
    if not isinstance(url, str):
        raise SetupError('config: "matter_server": {"url": "ws://host:5580/ws"} is required')
    buzzer = None
    if (b := raw.get("buzzer")) is not None:
        check_keys(b, ("host", "port"), "buzzer")
        buzzer = (str(b["host"]), int(b["port"]))
    alerts = raw.get("alerts") or {}
    check_keys(alerts, ALERTS, "alerts")

    devices: dict[int, Spec] = {}
    for section, kind in KINDS.items():
        for i, d in enumerate(raw.get(section) or []):
            where = f"{section}[{i}]"
            sub = DEVICE_OPTIONS.get(kind)
            own = ("bluetooth_address", "color") if kind == "hygrometer" else ()
            check_keys(d, ("id", "node_id", "name", "endpoint", *own, *([sub] if sub else [])), where)
            node = d.get("node_id", FIRST_HYGROMETER_ID + i if kind == "hygrometer" else None)
            if isinstance(node, bool) or not isinstance(node, int):
                raise SetupError(f"{where}: node_id (an integer) is required")
            ident = d.get("id")
            if not isinstance(ident, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", ident) or ident == "default":
                raise SetupError(f'{where}: "id" is required: lowercase letters, digits and _, starting with a letter'
                                 ' (not "default")')
            if any(s.id == ident for s in devices.values()):
                raise SetupError(f"{where}: id {ident!r} is used twice")
            if node in devices:
                raise SetupError(f"{where}: node {node} is already configured as a {devices[node].kind}")
            options = d.get(sub) or {} if sub else {}
            check_keys(options, ("min", "max", "step") if kind == "thermostat" else ("min", "max"), f"{where}.{sub}")
            if "min" in options and "max" in options and options["min"] >= options["max"]:
                raise SetupError(f"{where}.{sub}: min must be lower than max")
            if kind == "hygrometer":  
                if not isinstance(d.get("bluetooth_address"), str):
                    raise SetupError(f'{where}: "bluetooth_address" is required')
                if any(s.options.get("address") == d["bluetooth_address"] for s in devices.values()):
                    raise SetupError(f"{where}: bluetooth_address {d['bluetooth_address']} is used twice")
                options = {"address": d["bluetooth_address"], **({"color": d["color"]} if "color" in d else {})}
            endpoint = d.get("endpoint", None if kind in ("sensor", "remote") else 1)  # None: whichever endpoint reports
            name = d.get("name") or f"{kind} {node}"
            if any(s.name == name for s in devices.values()):
                raise SetupError(f"{where}: name {name!r} is used twice")
            devices[node] = Spec(kind, node, name, endpoint, options, ident)

    settings = raw.get("rule_settings") or {}
    if not isinstance(settings, dict):
        raise SetupError('config: "rule_settings" must be an object with one block per rule')
    data_dir = base / raw.get("data_folder", DEFAULT_DATA_FOLDER)
    if (dashboard := raw.get("dashboard")) is not None:
        check_keys(dashboard, ("host", "port"), "dashboard")
    if (api := raw.get("api")) is not None:
        check_keys(api, ("host", "port", "token"), "api")
        if not isinstance(api.get("token"), str) or not re.fullmatch(r"[!-~]{16,}", api["token"]):
            raise SetupError('api: "token" is required: at least 16 characters, no spaces or umlauts')
    return Config(
        path, url, buzzer, alerts, devices,
        base / raw["rules_folder"] if "rules_folder" in raw else None,
        tuple(base / f for f in raw.get("rule_files", ())),
        settings, data_dir,
        base / raw.get("hygrometer_csv_folder", "hygrometer-data"), dashboard, api,
        legacy_dir=base if "data_folder" not in raw else None,
    )
