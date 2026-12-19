"""Composition root for the daemon: builds the components, wires them, owns the lifecycle.

The daemon itself has no behaviour: it keeps the connection to matterjs-server, tracks device state and
hands every event to the Python rules (rules/). Handler failures are isolated (dispatch.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from .client import MatterClient
from .config import Config, ConfigError, load_config
from .dispatch import EventDispatcher
from .history import History
from .lights import LightService, LightTracker
from .notifier import (
    MultiNotifier,
    Notifier,
    NtfyNotifier,
    ScriptNotifier,
    TcpBuzzerNotifier,
    TelegramNotifier,
)
from .plugs import PlugService, PlugTracker
from .rules import RuleEngine, RulesError, load_rules
from .state_store import StateFile
from .thermostat import ThermostatService, ThermostatTracker

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Daemon:
    client: MatterClient
    dispatcher: EventDispatcher
    summary: str
    rules: RuleEngine | None = None
    closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    config: Config | None = None

    def reload(self, config_path: Path) -> bool:
        """Re-read the config file and swap in its rules / settings (SIGHUP). On any problem the running
        rules stay untouched. Returns True if the new rules are active."""
        if self.rules is None or self.config is None:
            log.warning("Reload: no rules are configured.")
            return False
        try:
            new = load_config(config_path)
            if replace(new, rules=None) != replace(self.config, rules=None):
                log.warning("Reload: only the 'rules' section is reloaded; restart to apply the other changes.")
            names = self.rules.reload(new)
        except (ConfigError, RulesError) as e:
            log.error("Reload failed - the previous rules keep running: %s", e)
            return False
        log.info("Reloaded %d rule file(s): %s.", len(names), ", ".join(names) or "-")
        return True

    def start(self) -> None:
        if self.rules is not None:
            self.rules.start()

    async def pump(self) -> None:
        """Process events until cancelled."""
        async for event in self.client.events():
            self.dispatcher.dispatch(event)

    async def close(self) -> None:
        for close in self.closers:
            await close()


def _alert_notifier(config: Config) -> MultiNotifier | None:
    """Every configured channel (script, ntfy, telegram); None if there is none."""
    channels: list[tuple[str, Notifier]] = []
    if (script := config.alert_script) is not None:
        if shutil.which(script.command[0]) is None:
            log.error("alerts.script %r was not found or is not executable - alerts will fail!", script.command[0])
        channels.append(("script", ScriptNotifier(script.command, script.timeout)))
    if (ntfy := config.alert_ntfy) is not None:
        channels.append(("ntfy", NtfyNotifier(ntfy.url, ntfy.topic, token=ntfy.token, priority=ntfy.priority, timeout=ntfy.timeout)))
    if (telegram := config.alert_telegram) is not None:
        channels.append(("telegram", TelegramNotifier(telegram.bot_token, telegram.chat_id, timeout=telegram.timeout)))
    return MultiNotifier(channels) if channels else None


def build_daemon(config: Config) -> Daemon:
    client = MatterClient(config.websocket_url)
    thermostats = ThermostatTracker(config)
    light_tracker = LightTracker(config)
    plug_tracker = PlugTracker(config)

    rules: RuleEngine | None = None
    if config.rules is not None:
        rules = RuleEngine(
            config,
            thermostats=(ThermostatService(config, client, thermostats), thermostats),
            lights=(LightService(config, client, light_tracker), light_tracker),
            plugs=(PlugService(config, client, plug_tracker), plug_tracker),
            state_file=StateFile(config.state_file),
            alert_notifier=_alert_notifier(config),
            history=History(config.history_file),
            buzzer=TcpBuzzerNotifier(config.buzzer.host, config.buzzer.port) if config.buzzer else None,
        )
        load_rules(rules, config.rules)

    # Trackers first, then the rules: a rule reads up-to-date state.
    dispatcher = EventDispatcher(
        sensor_handlers=[rules.handle_sensor] if rules else [],
        attribute_handlers=[thermostats.handle_event, light_tracker.handle_event, plug_tracker.handle_event]
        + ([rules.handle_attribute] if rules else []),
        switch_handlers=[rules.handle_switch] if rules else [],
        availability_handlers=[rules.handle_availability] if rules else [],
        connection_handlers=[rules.handle_connection] if rules else [],
    )
    client.on_connection_change = dispatcher.dispatch_connection

    devices = (config.sensors, config.thermostats, config.lights, config.plugs, config.remotes)
    summary = f"Watching {sum(len(d) for d in devices)} device(s)"
    summary += f"; {len(rules.modules)} rule file(s) loaded" if rules else "; no rules configured - nothing to do"
    return Daemon(client, dispatcher, summary, rules, closers=[rules.aclose] if rules else [], config=config)


def install_reload_handler(loop: asyncio.AbstractEventLoop, daemon: Daemon, config_path: Path) -> bool:
    """`kill -HUP <pid>` / `systemctl reload` re-reads the rules. False where signals are not available."""
    try:
        loop.add_signal_handler(signal.SIGHUP, daemon.reload, config_path)
    except (NotImplementedError, AttributeError, RuntimeError):
        return False
    return True


async def run(config: Config, config_path: Path | None = None) -> None:
    daemon = build_daemon(config)

    # Graceful shutdown on Ctrl-C and `systemctl stop` (SIGTERM).
    main_task = asyncio.current_task()
    assert main_task is not None
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # e.g. Windows
            loop.add_signal_handler(sig, main_task.cancel)

    if config_path is not None and daemon.rules is not None:
        install_reload_handler(loop, daemon, config_path)

    log.info("%s.", daemon.summary)
    daemon.start()
    try:
        await daemon.pump()
    except asyncio.CancelledError:
        log.info("Shutting down.")
    finally:
        await daemon.close()
