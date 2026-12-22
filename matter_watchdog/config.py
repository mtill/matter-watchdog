"""The JSON config says what *exists*; what should *happen* is Python (rules/). Validated once, then immutable."""

import difflib
import json
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import SetupError

KINDS = {"sensors": "sensor", "thermostats": "thermostat", "lights": "light", "plugs": "plug", "remotes": "remote", "hygrometers": "hygrometer"}
TOP = ("server", "buzzer", "alerts", *KINDS, "rules", "data_dir", "hygrometer_data", "dashboard")
ALERTS = ("script", "script_timeout_seconds", "ntfy", "telegram", "cooldown_seconds", "max_per_hour")
# per kind: the sub-objects that become device options, e.g. thermostats[].setpoint {min, max, step} -> min=, max=, step=
DEVICE_OPTIONS = {"thermostat": "setpoint", "light": "kelvin"}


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


def load_config(path: str | Path) -> Config:
    path = Path(path).resolve()
    try:
        raw = json.loads(path.read_text("utf-8"))
    except OSError as e:
        raise SetupError(f"cannot read {path}: {e}") from None
    except ValueError as e:
        raise SetupError(f"{path} is not valid JSON: {e}") from None
    check_keys(raw, TOP, "config")
    base = path.parent

    url = (raw.get("server") or {}).get("url")
    if not isinstance(url, str):
        raise SetupError('config: "server": {"url": "ws://host:5580/ws"} is required')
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
            own = ("address", "color") if kind == "hygrometer" else ()
            check_keys(d, ("node_id", "name", "endpoint", *own, *([sub] if sub else [])), where)
            node = d.get("node_id")
            if isinstance(node, bool) or not isinstance(node, int):
                raise SetupError(f"{where}: node_id (an integer) is required")
            if node in devices:
                raise SetupError(f"{where}: node {node} is already configured as a {devices[node].kind}")
            options = d.get(sub) or {} if sub else {}
            check_keys(options, ("min", "max", "step") if kind == "thermostat" else ("min", "max"), f"{where}.{sub}")
            if "min" in options and "max" in options and options["min"] >= options["max"]:
                raise SetupError(f"{where}.{sub}: min must be lower than max")
            if kind == "hygrometer":  # no Matter node: node_id is any unused number
                if not isinstance(d.get("address"), str):
                    raise SetupError(f'{where}: "address" (the Bluetooth address) is required')
                if any(s.options.get("address") == d["address"] for s in devices.values()):
                    raise SetupError(f"{where}: address {d['address']} is used twice")
                if any(s.kind == kind and s.name == d.get("name") for s in devices.values()):
                    raise SetupError(f"{where}: name {d.get('name')!r} is used twice (it names the CSV folder)")
                options = {k: d[k] for k in own if k in d}
            endpoint = d.get("endpoint", None if kind in ("sensor", "remote") else 1)  # None: whichever endpoint reports
            devices[node] = Spec(kind, node, d.get("name") or f"{kind} {node}", endpoint, options)

    rules = raw.get("rules")
    rules = {"dir": rules} if isinstance(rules, str) else rules or {}
    check_keys(rules, ("dir", "files", "settings"), "rules")
    data_dir = base / raw.get("data_dir", ".")
    if (dashboard := raw.get("dashboard")) is not None:
        check_keys(dashboard, ("host", "port"), "dashboard")
    return Config(
        path, url, buzzer, alerts, devices,
        base / rules["dir"] if "dir" in rules else None,
        tuple(base / f for f in rules.get("files", ())),
        rules.get("settings") or {}, data_dir,
        base / raw.get("hygrometer_data", "hygrometer-data"), dashboard,
    )
