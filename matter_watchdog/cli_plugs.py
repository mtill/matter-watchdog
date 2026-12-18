"""CLI commands for smart plugs (IKEA TOFSMYGGA).

matter-watchdog plug status
matter-watchdog plug on|off|toggle NODE
"""

from __future__ import annotations

import argparse

from .cli_common import load_tracker
from .client import connect
from .config import Config
from .plugs import PlugError, PlugService, PlugState, PlugTracker


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    plug = sub.add_parser("plug", help="inspect and control smart plugs")
    actions = plug.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="show state, power, voltage, current and energy")
    for name, text in (("on", "switch a plug on"), ("off", "switch a plug off"), ("toggle", "toggle a plug")):
        actions.add_parser(name, help=text).add_argument("node", type=int)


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
        tracker, offline = await load_tracker(PlugTracker(config), connection)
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
