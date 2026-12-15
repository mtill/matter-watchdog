"""Printing recorded history (thermostats, plugs): table or CSV, filtered by node, metric and age."""

from __future__ import annotations

import argparse
import csv
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

from .history import JsonlHistory

_DURATION = re.compile(r"^(\d+)([mhd])$")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def add_history_arguments(parser: argparse.ArgumentParser, metrics: list[str]) -> None:
    parser.add_argument("node", type=int, nargs="?")
    parser.add_argument("--since", default="24h", help="e.g. 90m, 24h, 7d or an ISO timestamp")
    parser.add_argument("--metric", choices=metrics)
    parser.add_argument("--csv", action="store_true", help="print as CSV instead of a table")


def parse_since(value: str, now: datetime) -> datetime:
    if match := _DURATION.match(value):
        return now - timedelta(**{_UNITS[match.group(2)]: int(match.group(1))})
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as e:
        raise ValueError(f"invalid --since value {value!r}") from e
    return parsed if parsed.tzinfo else parsed.astimezone()


def print_history(path: Path | None, setting: str, args: argparse.Namespace) -> int:
    """`setting` names the config key, for the message when the history is switched off."""
    if path is None:
        print(f"History is disabled ({setting} is null or nothing is configured).", file=sys.stderr)
        return 1
    since = parse_since(args.since, datetime.now().astimezone())
    entries = JsonlHistory(path).read(node_id=args.node, metric=args.metric, since=since)
    writer = csv.writer(sys.stdout) if args.csv else None
    if writer:
        writer.writerow(["timestamp", "node_id", "name", "metric", "value"])
    for e in entries:
        if writer:
            writer.writerow([e.timestamp.isoformat(), e.node_id, e.name, e.metric, e.value])
        else:
            print(f"{e.timestamp:%Y-%m-%d %H:%M:%S}  {e.node_id:>5} {e.name:<16} {e.metric:<17} {e.value}")
    return 0
