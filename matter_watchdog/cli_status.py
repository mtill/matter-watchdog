"""`rules status` (what the running daemon reports) and `rules history` (what happened)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from .config import Config
from .history import format_record, read_history

STALE_AFTER = timedelta(minutes=2)


def _num(value: Any, unit: str = "") -> str:
    return "-" if value is None else f"{value:g}{unit}"


def _state(device: dict[str, Any]) -> str:
    kind = device["kind"]
    if kind == "thermostat":
        return (
            f"{_num(device['temperature'], ' C')} now, setpoint {_num(device['setpoint'], ' C')}, "
            f"mode {device['mode'] or '-'}, demand {_num(device['demand'], '%')}"
        )
    if kind == "light":
        if device["on"] is None:
            return "-"
        if not device["on"]:
            return "off"
        return f"on {_num(device['brightness'], '%')}, {_num(device['kelvin'], ' K')}"
    if kind == "plug":
        if device["on"] is None:
            return "-"
        return f"on, {_num(device['power_w'], ' W')}" if device["on"] else "off"
    return "-" if device["open"] is None else ("OPEN" if device["open"] else "closed")


def _value(value: Any) -> str:
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" for k, v in value.items())
    return _num(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else str(value)


def render_status(data: dict[str, Any]) -> list[str]:
    lines = [f"Daemon snapshot of {data['time']} - connection: {'up' if data['connected'] else 'DOWN' if data['connected'] is False else '?'}", ""]
    lines.append("Devices")
    for node_id, device in data["devices"].items():
        flag = "  (OFFLINE)" if device.get("available") is False else ""
        lines.append(f"  {node_id:>4}  {device['name']:<22} {device['kind']:<10} {_state(device)}{flag}")
    arbiters = {k: v for k, v in data["arbiters"].items() if v["overrides"] or v["base"] is not None or v["restore_pending"]}
    if arbiters:
        lines += ["", "Arbiters (who decides the device value)"]
        for name, a in arbiters.items():
            lines.append(f"  {name:<16} base {_value(a['base'])}" + ("  (restore pending)" if a["restore_pending"] else ""))
            for o in a["overrides"]:
                until = f", until {o['until'].replace('T', ' ')}" if o["until"] else ""
                lines.append(
                    f"      override {o['source']:<10} {_value(o['value'])}  priority {o['priority']}"
                    f"{', enforced' if o['enforce'] else ''}{until}"
                )
    for rule, report in data["rules"].items():
        if not report:
            continue
        lines += ["", f"Rule {rule}"]
        for key, info in report.items():
            if isinstance(info, dict) and "in_force" in info:  # a schedule
                now_ = info["in_force"]
                nxt = info["next"]
                lines.append(f"  {key} ({info['name']}): in force {_value(now_['value']) if now_ else '-'}" + (f" since {now_['since'].replace('T', ' ')}" if now_ else ""))
                if nxt:
                    lines.append(f"      next: {_value(nxt['value'])} at {nxt['at'].replace('T', ' ')}")
            else:
                lines.append(f"  {key}: {_value(info) if not isinstance(info, dict) else ', '.join(f'{k}={_value(v)}' for k, v in info.items())}")
    return lines


def show_status(config: Config) -> int:
    path = config.status_file
    if path is None:
        print("No status file configured ('status_file' is null).", file=sys.stderr)
        return 2
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"{path} does not exist - is the daemon running (with rules)?", file=sys.stderr)
        return 1
    except (OSError, ValueError) as e:
        print(f"Could not read {path}: {e}", file=sys.stderr)
        return 1
    try:
        age = datetime.now() - datetime.fromisoformat(data["time"])
        if age > STALE_AFTER:
            print(f"WARNING: this snapshot is {int(age.total_seconds() // 60)} minutes old - the daemon is probably not running.\n")
    except (KeyError, ValueError):
        pass
    print("\n".join(render_status(data)))
    return 0


def parse_period(text: str) -> timedelta:
    match = re.fullmatch(r"(\d+)\s*([mhd])", text.strip().lower())
    if not match:
        raise ValueError(f"--since: use a number and m, h or d (90m, 6h, 2d), got {text!r}.")
    return timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[match[2]]: int(match[1])})


def show_history(config: Config, args: argparse.Namespace) -> int:
    path = config.history_file
    if path is None:
        print("No history file configured ('history_file' is null).", file=sys.stderr)
        return 2
    since = datetime.now() - parse_period(args.since) if args.since else None
    wanted = set(args.types or ())
    rows: deque[dict[str, Any]] = deque(maxlen=max(1, args.last))
    for record in read_history(path):
        if args.node is not None and record.get("node") != args.node and record.get("device") not in _arbiter_names(args.node):
            continue
        if wanted and record.get("type") not in wanted:
            continue
        if since is not None:
            try:
                if datetime.fromisoformat(record["t"]) < since:
                    continue
            except (KeyError, ValueError):
                continue
        rows.append(record)
    if not rows:
        print("No matching records.")
        return 0
    for record in rows:
        print(format_record(record))
    return 0


def _arbiter_names(node_id: int) -> set[str]:
    """Arbiter records name the device `<kind>-<node>`."""
    return {f"thermostat-{node_id}", f"light-{node_id}", f"plug-{node_id}"}
