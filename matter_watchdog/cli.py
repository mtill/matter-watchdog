"""Command line interface.

python -m matter_watchdog [run]
python -m matter_watchdog thermostat status
python -m matter_watchdog thermostat set NODE CELSIUS
python -m matter_watchdog thermostat history [NODE] [--since 24h] [--csv]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

import websockets

from .app import run
from .client import Connection, MatterCommandError, NotConnectedError, connect
from . import cli_lights, cli_plugs
from .cli_history import add_history_arguments, print_history
from .config import Config, ConfigError, load_config
from .lights import LightError
from .plugs import PlugError
from .protocol import AttributeUpdate, NodeAvailability, events_from_snapshot
from .thermostat import ThermostatError, ThermostatService, ThermostatTracker


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="matter-watchdog")
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default=None,
        help="default: INFO for the daemon, WARNING for other commands",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="run the watchdog daemon (default)")

    thermostat = sub.add_parser("thermostat", help="inspect and control thermostats")
    actions = thermostat.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="show current temperature, setpoint and mode")
    set_parser = actions.add_parser("set", help="set the heating setpoint")
    set_parser.add_argument("node", type=int)
    set_parser.add_argument("celsius", type=float)
    add_history_arguments(
        actions.add_parser("history", help="show recorded history"),
        ["temperature", "heating_setpoint", "system_mode", "heating_demand"],
    )
    cli_lights.add_parsers(sub)
    cli_plugs.add_parsers(sub)
    return parser


async def _load_tracker(config: Config, connection: Connection) -> tuple[ThermostatTracker, set[int]]:
    """Current thermostat state from the server, plus the ids of nodes it reports as offline."""
    tracker = ThermostatTracker(config)
    offline: set[int] = set()
    for event in events_from_snapshot(await connection.request("get_nodes")):
        if isinstance(event, AttributeUpdate):
            tracker.handle_event(event)
        elif isinstance(event, NodeAvailability) and not event.available:
            offline.add(event.node_id)
    return tracker, offline


def _fmt(value: float | None, suffix: str = "") -> str:
    return "-" if value is None else f"{value:g}{suffix}"


async def _status(config: Config) -> int:
    async with connect(config.websocket_url) as connection:
        tracker, offline = await _load_tracker(config, connection)
    print(f"{'node':>5}  {'name':<20} {'temp':>8} {'setpoint':>9}  {'mode':<8} demand")
    for node in config.thermostats.values():
        state = tracker.state(node.node_id)
        if node.node_id in offline:
            print(f"{node.node_id:>5}  {node.name:<20} (OFFLINE - the server cannot reach this device)")
            continue
        if state is None:
            print(f"{node.node_id:>5}  {node.name:<20} (no data from server)")
            continue
        print(
            f"{node.node_id:>5}  {node.name:<20} {_fmt(state.temperature, ' C'):>8} "
            f"{_fmt(state.heating_setpoint, ' C'):>9}  {state.mode_name or '-':<8} "
            f"{_fmt(state.heating_demand, '%')}"
        )
    return 0


async def _set(config: Config, node_id: int, celsius: float) -> int:
    async with connect(config.websocket_url) as connection:
        tracker, _ = await _load_tracker(config, connection)
        service = ThermostatService(config, connection, tracker)
        sent = await service.set_heating_setpoint(node_id, celsius)
    note = f" (rounded from {celsius:g})" if sent != celsius else ""
    print(f"Setpoint {sent:g} C{note} sent to node {node_id}. Check with: thermostat status")
    return 0


def _dispatch(command: str, args: argparse.Namespace, config: Config) -> int:
    if command == "run":
        asyncio.run(run(config))
        return 0
    if command == "light":
        return asyncio.run(cli_lights.run_light(config, args))
    if command == "remote":
        return asyncio.run(cli_lights.run_remote(config, args))
    if command == "plug":
        return (
            cli_plugs.run_history(config, args)
            if args.action == "history"
            else asyncio.run(cli_plugs.run_plug(config, args))
        )
    if args.action == "history":
        return print_history(config.history_file, "thermostat_history_file", args)
    if args.action == "status":
        return asyncio.run(_status(config))
    return asyncio.run(_set(config, args.node, args.celsius))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    command = args.command or "run"

    level = args.log_level or ("INFO" if command == "run" else "WARNING")
    logging.basicConfig(level=level.upper(), format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    try:
        config = load_config(args.config)
    except ConfigError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        return 2

    try:
        return _dispatch(command, args, config)
    except KeyboardInterrupt:
        return 0  # e.g. Ctrl-C ends `remote monitor`
    except (ThermostatError, LightError, PlugError, MatterCommandError, NotConnectedError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
    except (OSError, websockets.WebSocketException, TimeoutError) as e:
        print(f"Could not talk to matterjs-server at {config.websocket_url}: {e!r}", file=sys.stderr)
    return 1
