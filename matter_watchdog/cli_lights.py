"""CLI commands for lights and remotes.

matter-watchdog light status
matter-watchdog light on|off|toggle NODE
matter-watchdog light set NODE [--brightness PCT] [--kelvin K | --rgb RRGGBB]
matter-watchdog remote monitor [--node N] [--duration SECONDS]
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
from datetime import datetime

from .cli_common import load_tracker
from .client import connect
from .config import Config
from .device_config import parse_rgb
from .lights import LightError, LightService, LightTracker
from .protocol import SWITCH_EVENT_NAMES, SwitchEvent
from .validation import ConfigError


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    light = sub.add_parser("light", help="inspect and control lights")
    actions = light.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="show on/off, brightness and colour temperature")
    for name in ("on", "off", "toggle"):
        actions.add_parser(
            name, help=f"turn a light {name}" if name != "toggle" else "toggle a light"
        ).add_argument("node", type=int)
    set_parser = actions.add_parser("set", help="set brightness and/or colour")
    set_parser.add_argument("node", type=int)
    set_parser.add_argument("--brightness", type=float, metavar="PERCENT", help="1-100")
    colour = set_parser.add_mutually_exclusive_group()
    colour.add_argument("--kelvin", type=float, help="white temperature, e.g. 2700")
    colour.add_argument("--rgb", metavar="RRGGBB", help="colour, e.g. ff8800")

    remote = sub.add_parser("remote", help="inspect remotes")
    remote_actions = remote.add_subparsers(dest="action", required=True)
    monitor = remote_actions.add_parser(
        "monitor", help="print remote button events live (to check endpoint numbers and scroll direction)"
    )
    monitor.add_argument("--node", type=int, help="only this remote")
    monitor.add_argument("--duration", type=float, metavar="SECONDS", help="stop after this long")
    monitor.add_argument(
        "--raw",
        action="store_true",
        help="also print the raw frames the server pushes (except attribute updates) - for when nothing shows up",
    )


def _status_line(config: Config, tracker: LightTracker, offline: set[int], node_id: int) -> str:
    light = config.lights[node_id]
    head = f"{node_id:>5}  {light.name:<20}"
    state = tracker.state(node_id)
    if node_id in offline:
        return f"{head} (OFFLINE - the server cannot reach this device)"
    if state is None or state.on is None:
        return f"{head} (no data from server)"
    brightness = "-" if state.brightness_percent is None else f"{state.brightness_percent}%"
    white = "-" if state.kelvin is None else f"{state.kelvin} K"
    mode = {0: "colour", 1: "colour", 2: "white"}.get(
        -1 if state.color_mode is None else state.color_mode, "-"
    )
    return f"{head} {'on' if state.on else 'off':<4} {brightness:>6} {white:>8}  {mode}"


async def run_light(config: Config, args: argparse.Namespace) -> int:
    async with connect(config.websocket_url) as connection:
        tracker, offline = await load_tracker(LightTracker(config), connection)
        if args.action == "status":
            print(f"{'node':>5}  {'name':<20} {'state':<4} {'bright':>6} {'white':>8}  mode")
            for node_id in config.lights:
                print(_status_line(config, tracker, offline, node_id))
            return 0

        service = LightService(config, connection, tracker)
        if args.action == "set":
            if args.brightness is None and args.kelvin is None and args.rgb is None:
                raise LightError("Give at least one of --brightness, --kelvin, --rgb.")
            if args.kelvin is not None:
                await service.set_color_temperature(args.node, args.kelvin)
            if args.rgb is not None:
                try:
                    await service.set_color(args.node, parse_rgb(args.rgb, "--rgb"))
                except ConfigError as e:
                    raise LightError(str(e)) from e
            if args.brightness is not None:
                await service.set_brightness(args.node, args.brightness)
        else:
            await {"on": service.on, "off": service.off, "toggle": service.toggle}[args.action](args.node)
    print(f"Sent to light {args.node}.")
    return 0


def describe_endpoint(config: Config, node_id: int, endpoint: int) -> str:
    """Which configured control this endpoint is (so the monitor output can be checked against the config)."""
    remote = config.remotes.get(node_id)
    if remote is None:
        return "not a configured remote"
    for wheel in remote.wheels:
        if endpoint == wheel.up_endpoint:
            return f"scroll UP ({wheel.mode})"
        if endpoint == wheel.down_endpoint:
            return f"scroll DOWN ({wheel.mode})"
    for button in remote.buttons:
        if endpoint == button.endpoint:
            return "press button"
    return "endpoint not used in the config"


def _print_raw(frame: dict, node: int | None) -> None:
    """One pushed frame as received. Attribute updates are skipped: they are too frequent to read."""
    if frame.get("event") == "attribute_updated":
        return
    payload = frame.get("data")
    if node is not None and isinstance(payload, dict) and payload.get("node_id") not in (None, node):
        return
    text = json.dumps(frame, ensure_ascii=False)
    print(f"{datetime.now():%H:%M:%S}  RAW {text[:600]}{'...' if len(text) > 600 else ''}", flush=True)


async def run_remote(config: Config, args: argparse.Namespace) -> int:
    print("Listening for remote events - press a button / turn the wheel (Ctrl-C to stop)...", flush=True)
    async with connect(config.websocket_url) as connection:
        if args.raw:
            connection.on_pushed_frame = lambda frame: _print_raw(frame, args.node)
        await connection.request("start_listening")

        async def listen() -> None:
            async for event in connection.events():
                if isinstance(event, SwitchEvent) and args.node in (None, event.node_id):
                    name = SWITCH_EVENT_NAMES.get(event.event, f"event {event.event}")
                    count = "" if event.count is None else f"  count={event.count}"
                    where = describe_endpoint(config, event.node_id, event.endpoint)
                    print(
                        f"{datetime.now():%H:%M:%S}  node {event.node_id}  endpoint {event.endpoint}  "
                        f"{name}{count}  [{where}]",
                        flush=True,
                    )

        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(listen(), args.duration)
    return 0
