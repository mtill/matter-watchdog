"""The daemon: connect, track, run the rules. Handles signals (TERM/INT stop, HUP reloads the rules) and keeps a
status file for `matter_watchdog status`."""

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import signal
from pathlib import Path
from typing import Any

from . import api, ble, dashboard
from .config import Config, load_config, prepare_data_dir
from .errors import SetupError
from .hub import Hub
from .rules import RuleSet
from .tasks import Tasks

log = logging.getLogger("matter_watchdog")
HEARTBEAT = 60.0  # the status file is rewritten when something changed, and otherwise once a minute (SD-card friendly)


def _write_json(path: Path, data: Any) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(data, indent=1, default=str), "utf-8")
    os.replace(tmp, path)


async def keep_status(hub: Hub, rules: RuleSet, path: Path, check_every: float = 15.0) -> None:
    """Writes the snapshot when something other than the clock changed, and at least every HEARTBEAT seconds - which is
    how `status` tells a stopped daemon from a quiet one."""
    last: str | None = None
    written = 0.0
    loop = asyncio.get_running_loop()
    while True:
        data = {**hub.snapshot(), "rules": rules.reports(), "pid": os.getpid()}
        key = json.dumps({k: v for k, v in data.items() if k != "time"}, sort_keys=True, default=str)
        if key != last or loop.time() - written >= HEARTBEAT:
            try:
                _write_json(path, data)
                last, written = key, loop.time()
            except OSError as e:
                log.warning("Cannot write the status file %s: %s", path, e)
        await asyncio.sleep(check_every)


def _static(cfg: Config) -> Config:
    """What a reload cannot change (it only swaps rules and their settings)."""
    return dataclasses.replace(cfg, rules_dir=None, rules_files=(), settings={})


async def run(config_path: str | Path) -> int:
    try:
        cfg = load_config(config_path)
        prepare_data_dir(cfg)  # before the hub reads the state file
        hub = Hub(cfg)
        rules = RuleSet(hub)
        rules.start(cfg)
    except SetupError as e:
        log.error("%s", e)
        return 2
    log.info("Rules: %s", ", ".join(w.name for w in rules.rules) or "none")

    loop, stop, tasks = asyncio.get_running_loop(), asyncio.Event(), Tasks()
    current = cfg

    def reload() -> None:
        """SetupError: nothing changed."""
        nonlocal current
        new = load_config(config_path)
        if _static(new) != _static(current):
            log.warning("Reload: only the rules and their settings are reloaded; restart to apply the other changes.")
        rules.reload(new)
        current = new
        log.info("Reloaded the rules: %s", ", ".join(w.name for w in rules.rules) or "none")

    def on_hup() -> None:
        try:
            reload()
        except SetupError as e:
            log.error("Reload failed, the running rules are untouched: %s", e)

    for sig, handler in ((signal.SIGTERM, stop.set), (signal.SIGINT, stop.set), (signal.SIGHUP, on_hup)):
        loop.add_signal_handler(sig, handler)
    cfg.pid_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.pid_file.write_text(str(os.getpid()))
    tasks.start(hub.link.run(hub.on_event, hub.on_state), label="link")
    tasks.start(keep_status(hub, rules, cfg.status_file), label="status")
    if cfg.of_kind("hygrometer"):
        tasks.start(ble.run(hub), label="bluetooth")
    web = None
    if cfg.dashboard is not None:
        colors = {s.name.replace("/", "_"): s.options["color"] for s in cfg.devices.values() if s.options.get("color")}
        try:
            web = dashboard.serve(cfg.hygrometer_data, colors, **cfg.dashboard)
            log.info("Dashboard on port %d.", web.server_port)
        except OSError as e:  # the rules matter more than the chart
            log.error("Cannot start the dashboard: %s", e)
    rest = None
    if cfg.api is not None:
        try:
            rest = api.serve(hub, loop, rules=rules, reload=reload, **cfg.api)
            log.info("REST API on port %d.", rest.server_port)
        except OSError as e:  # the rules matter more than the API
            log.error("Cannot start the REST API: %s", e)
    log.info("matter_watchdog running (pid %d).", os.getpid())

    await stop.wait()
    log.info("Shutting down ...")
    for server in (rest, web):  # first: no new commands while shutting down
        if server:
            server.shutdown()
            server.server_close()
    await tasks.aclose()
    await rules.shutdown()
    await hub.aclose()
    with contextlib.suppress(OSError):
        cfg.pid_file.unlink()
    return 0
