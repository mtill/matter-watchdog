#!/usr/bin/env python3
"""Switch the active mode (home / away / vacation / ...).

    ./set_mode.py away                 # edit "current" in config.json, then reload the running daemon (SIGHUP)
    ./set_mode.py                      # show the active mode, the available ones and the auto periods
    ./set_mode.py away --no-reload     # only edit the file
    ./set_mode.py away --pid 1234      # reload this process (default: find the running matter-watchdog)

Only the value of "current" in rules.settings.modes is replaced - the rest of the file (formatting) stays as it is.
A mode name that is not defined, or a file that would no longer be valid JSON, is refused and nothing is changed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
from pathlib import Path


def load(path: Path) -> tuple[str, dict]:
    text = path.read_text(encoding="utf-8")
    try:
        modes = json.loads(text)["rules"]["settings"]["modes"]
    except (KeyError, TypeError, ValueError) as e:
        sys.exit(f"{path}: no rules.settings.modes section ({e!r}).")
    return text, modes


def available(modes: dict) -> list[str]:
    return ["home", *[m for m in (modes.get("modes") or {}) if m != "home"]]


def with_current(text: str, mode: str) -> str:
    """The text with the value of "current" inside the "modes" settings section replaced."""
    section = re.search(r'"modes"\s*:\s*\{', text)
    current = re.compile(r'("current"\s*:\s*)"[^"]*"').search(text, section.end()) if section else None
    if current is None:
        sys.exit('rules.settings.modes has no "current" key - add  "current": "home"  there first.')
    return text[: current.start()] + current.group(1) + json.dumps(mode) + text[current.end():]


def daemon_pids() -> list[int]:
    """Running matter-watchdog daemons (Linux /proc): `matter-watchdog` or `python -m matter_watchdog`, no subcommand."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            args = entry.joinpath("cmdline").read_bytes().decode(errors="replace").split("\0")
        except OSError:
            continue
        names = [Path(a).name for a in args if a]
        if any(n in ("matter-watchdog", "matter_watchdog") or n.endswith("matter_watchdog") for n in names) and not any(
            sub in names for sub in ("rules", "thermostat", "light", "plug")
        ):
            found.append(int(entry.name))
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", nargs="?", help="the mode to switch to (none: show the state)")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("config.json"))
    parser.add_argument("--pid", type=int, help="the daemon to reload")
    parser.add_argument("--no-reload", action="store_true", help="only edit the file")
    args = parser.parse_args(argv)

    text, modes = load(args.config)
    names = available(modes)
    if args.mode is None:
        print(f"active (config): {modes.get('current', 'home')}")
        print(f"available:       {', '.join(names)}")
        for period in modes.get("auto") or []:
            print(f"auto:            {period.get('mode')} from {period.get('from')} to {period.get('to')}")
        return 0
    if args.mode not in names:
        sys.exit(f"{args.mode!r} is not defined. Available: {', '.join(names)}.")
    new = with_current(text, args.mode)
    try:
        assert json.loads(new)["rules"]["settings"]["modes"]["current"] == args.mode
    except (ValueError, KeyError, AssertionError):
        sys.exit("refusing to write: the edit would not give a valid config.")
    if new != text:
        tmp = args.config.with_name(args.config.name + ".tmp")
        tmp.write_text(new, encoding="utf-8")
        os.replace(tmp, args.config)
    print(f"mode: {args.mode}" + ("" if new != text else " (was already set)"))
    if args.no_reload:
        return 0
    pids = [args.pid] if args.pid else daemon_pids()
    if len(pids) != 1:
        print("Could not tell which process to reload - " + ("none found" if not pids else f"several: {pids}")
              + ". Reload it yourself (kill -HUP <pid> / systemctl reload ...) or pass --pid.")
        return 1
    try:
        os.kill(pids[0], signal.SIGHUP)
    except OSError as e:
        print(f"Could not signal process {pids[0]}: {e}")
        return 1
    print(f"reloaded (SIGHUP to {pids[0]}) - see the log for 'Mode: ... -> {args.mode}'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
