"""Command line: run the daemon, inspect it, and talk to devices (one-shot, works while the daemon runs)."""

import argparse
import asyncio
import json
import logging
import os
import re
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from . import app, jsonc
from .config import Config, load_config
from .devices import Device
from .errors import MatterError, SetupError
from .hub import Hub, Sub
from .persist import read_history
from .rules import RuleSet

EVENT_NAMES = {0: "SwitchLatched", 1: "InitialPress", 2: "LongPress", 3: "ShortRelease", 4: "LongRelease",
               5: "MultiPressOngoing", 6: "MultiPressComplete"}
ACTIONS: dict[str, dict[str, Callable[[Device, argparse.Namespace], Awaitable[Any]]]] = {
    "thermostat": {"set": lambda d, a: d.set_setpoint(a.value)},  # type: ignore[attr-defined]
    "light": {"on": lambda d, a: d.turn_on(), "off": lambda d, a: d.turn_off(), "toggle": lambda d, a: d.toggle(),  # type: ignore[attr-defined]
              "set": lambda d, a: d.apply(a.brightness, a.kelvin, a.rgb)},  # type: ignore[attr-defined]
    "plug": {"on": lambda d, a: d.turn_on(), "off": lambda d, a: d.turn_off(), "toggle": lambda d, a: d.toggle()},  # type: ignore[attr-defined]
}


async def session(cfg: Config, work: Callable[[Hub], Awaitable[Any]], timeout: float = 15) -> Any:
    """Connect, wait for the full device state, run `work(hub)`, disconnect."""
    hub = Hub(cfg, persist=False)
    link = asyncio.create_task(hub.link.run(hub.on_event, hub.on_state))
    try:
        try:
            await asyncio.wait_for(hub.ready.wait(), timeout)
        except TimeoutError:
            raise MatterError(f"no answer from {cfg.url} within {timeout:g}s") from None
        return await work(hub)
    finally:
        link.cancel()
        await asyncio.gather(link, return_exceptions=True)


def cmd_check(cfg: Config) -> int:
    async def load() -> list[str]:
        rules = RuleSet(Hub(cfg, persist=False))
        return [label for w in rules.load(cfg) for label in w.labels]
    labels = asyncio.run(load())
    print(*sorted(labels), sep="\n")
    print(f"\n{len(labels)} handlers registered - the rules load.")
    return 0


def cmd_device(cfg: Config, a: argparse.Namespace) -> int:
    async def work(hub: Hub) -> int:
        nodes = [a.node] if a.node else cfg.of_kind(a.kind)
        if a.action == "status":
            for n in nodes:
                print(f"{n:>4}  {hub.devices[n].name:<26} {hub.devices[n].summary()}")
            return 0
        if a.node is None or a.action not in ACTIONS[a.kind]:
            print(f"usage: {a.kind} status | {' | '.join(ACTIONS[a.kind])} <node>", file=sys.stderr)
            return 2
        await ACTIONS[a.kind][a.action](hub.device(a.kind, a.node), a)
        print("ok")
        return 0
    return asyncio.run(session(cfg, work))


def cmd_monitor(cfg: Config, a: argparse.Namespace) -> int:
    """Print remote button events (and with --raw every attribute report) - to find a remote's real endpoints."""
    async def work(hub: Hub) -> int:
        stamp = lambda: datetime.now().strftime("%H:%M:%S")
        hub.bus.subs.append(Sub("button", lambda b: (not a.node or b.node == a.node) and print(
            f"{stamp()} node {b.node} endpoint {b.ep}: {EVENT_NAMES.get(b.event, b.event)} count={b.count} #{b.number}"), None, "monitor"))
        if a.raw:
            hub.bus.subs.append(Sub("attr", lambda e: (not a.node or e.node == a.node) and print(
                f"{stamp()} node {e.node} {e.ep}/{e.cluster:#06x}/{e.attr:#06x} = {e.value!r}"), None, "monitor"))
        print(f"Listening{f' for {a.duration:g}s' if a.duration else ''} (Ctrl-C to stop) ...")
        try:
            await asyncio.sleep(a.duration or 1e9)
        except asyncio.CancelledError:
            pass
        return 0
    try:
        return asyncio.run(session(cfg, work))
    except KeyboardInterrupt:
        return 0


def cmd_status(cfg: Config) -> int:
    try:
        data = json.loads(cfg.status_file.read_text("utf-8"))
    except (OSError, ValueError):
        print("No status yet: is the daemon running?", file=sys.stderr)
        return 1
    age = time.time() - cfg.status_file.stat().st_mtime
    state = {True: "up", False: "DOWN", None: "?"}[data["connected"]]
    print(f"Snapshot of {data['time']} (pid {data['pid']}{', STALE - is the daemon running?' if age > 120 else ''}), connection {state}\n")
    for node, d in data["devices"].items():
        print(f"{node:>5}  {d['name']:<28} {d['kind']:<10} {d['summary']}{'  (OFFLINE)' if d['available'] is False else ''}")
    for name, arb in data["arbiters"].items():
        if arb["overrides"] or arb["owed"]:
            print(f"\n{name}: base {arb['base']}{' (owed)' if arb['owed'] else ''}")
            for o in arb["overrides"]:
                print(f"    {o['source']}: {o['value']} (priority {o['priority']}{', enforced' if o['enforce'] else ''}{', until ' + o['until'] if o['until'] else ''})")
    for rule, report in data["rules"].items():
        print(f"\n[{rule}]\n" + json.dumps(report, indent=1, default=str))
    return 0


def cmd_history(cfg: Config, a: argparse.Namespace) -> int:
    since = None
    if a.since:
        m = re.fullmatch(r"(\d+)([smhd])", a.since)
        if not m:
            print("--since: like 30m, 6h or 2d", file=sys.stderr)
            return 2
        since = datetime.now() - timedelta(**{dict(s="seconds", m="minutes", h="hours", d="days")[m[2]]: int(m[1])})
    rows = [r for r in read_history(cfg.history_file)
            if (not a.node or r.get("node") == a.node) and (since is None or datetime.fromisoformat(r["t"]) >= since)]
    for r in rows[-a.n:]:
        print(r["t"].replace("T", " "), f"{r['type']:<12}", " ".join(f"{k}={v}" for k, v in r.items() if k not in ("t", "type")))
    return 0


def cmd_mode(cfg: Config, a: argparse.Namespace) -> int:
    """Switch `rule_settings.modes.active_mode` in the config file (only that value is touched) and reload the daemon."""
    text = cfg.path.read_text("utf-8")
    modes = cfg.settings.get("modes") or {}
    names = ["home", *[m for m in modes.get("definitions", {}) if m != "home"]]
    if a.name is None:
        print(f"active (config): {modes.get('active_mode', 'home')}\navailable:       {', '.join(names)}")
        return 0
    if a.name not in names:
        print(f"{a.name!r} is not defined. Available: {', '.join(names)}.", file=sys.stderr)
        return 2
    # search with the comments blanked (same positions), so a commented-out example is never edited
    current = re.search(r'("active_mode"\s*:\s*)"[^"]*"', jsonc.blank_comments(text))
    if current is None:
        print('rule_settings.modes has no "active_mode" key - add  "active_mode": "home"  there first.', file=sys.stderr)
        return 2
    new = text[:current.start()] + current.group(1) + json.dumps(a.name) + text[current.end():]
    jsonc.loads(new)  # refuse to write anything that is not valid
    tmp = cfg.path.with_name(cfg.path.name + ".tmp")
    tmp.write_text(new, "utf-8")
    os.replace(tmp, cfg.path)
    print(f"mode: {a.name}")
    try:
        os.kill(int(cfg.pid_file.read_text()), signal.SIGHUP)
        print("daemon reloaded (SIGHUP).")
    except (OSError, ValueError):
        print("No running daemon found - it picks the mode up at its next start (or reload it yourself).")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="matter_watchdog", description=__doc__)
    p.add_argument("-c", "--config", default="config.json")
    p.add_argument("--log-level", default="INFO")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("run", help="run the daemon (the default)")
    sub.add_parser("check", help="load the rules and list what they registered")
    sub.add_parser("status", help="what the running daemon is doing")
    h = sub.add_parser("history", help="what happened, and why")
    h.add_argument("-n", type=int, default=50)
    h.add_argument("--node", type=int)
    h.add_argument("--since", help="30m, 6h, 2d")
    m = sub.add_parser("mode", help="show or switch the active mode")
    m.add_argument("name", nargs="?")
    for kind in ACTIONS:
        d = sub.add_parser(kind, help=f"{kind}: status | {' | '.join(ACTIONS[kind])} <node>")
        d.set_defaults(kind=kind)
        d.add_argument("action")
        d.add_argument("node", nargs="?", type=int)
        d.add_argument("value", nargs="?", type=float, help="thermostat set: degrees C")
        d.add_argument("--brightness", type=float)
        d.add_argument("--kelvin", type=float)
        d.add_argument("--rgb", help="ff8800")
    mon = sub.add_parser("monitor", help="print remote button events")
    mon.add_argument("--node", type=int)
    mon.add_argument("--duration", type=float)
    mon.add_argument("--raw", action="store_true", help="also every attribute report")
    a = p.parse_args(argv)
    logging.basicConfig(level=a.log_level.upper(), format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    try:
        if a.cmd in (None, "run"):
            return asyncio.run(app.run(a.config))
        cfg = load_config(a.config)
        if a.cmd in ACTIONS:
            return cmd_device(cfg, a)
        return {"check": lambda: cmd_check(cfg), "status": lambda: cmd_status(cfg), "history": lambda: cmd_history(cfg, a),
                "mode": lambda: cmd_mode(cfg, a), "monitor": lambda: cmd_monitor(cfg, a)}[a.cmd]()
    except (SetupError, MatterError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
