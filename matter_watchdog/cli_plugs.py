"""CLI commands for smart plugs (IKEA TOFSMYGGA).

matter-watchdog plug status
matter-watchdog plug on|off|toggle NODE
matter-watchdog plug history [NODE] [--since 24h] [--metric power_w] [--csv]
"""

from __future__ import annotations

import argparse

from .cli_history import add_history_arguments, print_history
from .client import Connection, connect
from .config import Config
from .plugs import PlugError, PlugService, PlugState, PlugTracker
from .protocol import AttributeUpdate, NodeAvailability, events_from_snapshot

PLUG_METRICS = ["on", "power_w", "voltage_v", "current_a", "energy_kwh"]


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    plug = sub.add_parser("plug", help="inspect and control smart plugs")
    actions = plug.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="show state, power, voltage, current and energy")
    for name, text in (("on", "switch a plug on"), ("off", "switch a plug off"), ("toggle", "toggle a plug")):
        actions.add_parser(name, help=text).add_argument("node", type=int)
    add_history_arguments(actions.add_parser("history", help="show recorded measurements"), PLUG_METRICS)


async def _load(config: Config, connection: Connection) -> tuple[PlugTracker, set[int]]:
    tracker = PlugTracker(config)
    offline: set[int] = set()
    for event in events_from_snapshot(await connection.request("get_nodes")):
        if isinstance(event, AttributeUpdate):
            tracker.handle_event(event)
        elif isinstance(event, NodeAvailability) and not event.available:
            offline.add(event.node_id)
    return tracker, offline


def _value(number: float | None, unit: str) -> str:
    return "-" if number is None else f"{number:g} {unit}"


def _status_line(name: str, node_id: int, state: PlugState | None, offline: bool) -> str:
    head = f"{node_id:>5}  {name:<20}"
    if offline:
        return f"{head} (OFFLINE - the server cannot reach this device)"
    if state is None:
        return f"{head} (no data from server)"
    on = "-" if state.on is None else "on" if state.on else "off"
    return (
        f"{head} {on:<4} {_value(state.power_w, 'W'):>9} {_value(state.voltage_v, 'V'):>8} "
        f"{_value(state.current_a, 'A'):>8} {_value(state.energy_kwh, 'kWh'):>11}"
    )


async def run_plug(config: Config, args: argparse.Namespace) -> int:
    async with connect(config.websocket_url) as connection:
        tracker, offline = await _load(config, connection)
        if args.action == "status":
            columns = ("node", "name", "state", "power", "voltage", "current", "energy")
            print(
                f"{columns[0]:>5}  {columns[1]:<20} {columns[2]:<4} "
                + " ".join(f"{c:>9}" for c in columns[3:])
            )
            for plug in config.plugs.values():
                print(
                    _status_line(
                        plug.name, plug.node_id, tracker.state(plug.node_id), plug.node_id in offline
                    )
                )
            return 0
        service = PlugService(config, connection, tracker)
        try:
            operation = {"on": service.on, "off": service.off, "toggle": service.toggle}[args.action]
        except KeyError as e:  # unreachable: argparse limits the choices
            raise PlugError(f"unknown plug command {args.action!r}") from e
        await operation(args.node)
    print(f"Sent to plug {args.node}.")
    return 0


def run_history(config: Config, args: argparse.Namespace) -> int:
    return print_history(config.plug_history_file, "plug_history_file", args)
