"""Composition root for the daemon: builds the components, wires them, owns the lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from .alarm import AlarmManager
from .availability import AvailabilityMonitor, watched_node_names
from .client import MatterClient
from .config import Config
from .connection_monitor import ConnectionMonitor
from .dispatch import EventDispatcher
from .history import JsonlHistory
from .lights import LightService, LightTracker
from .notifier import ScriptNotifier, TcpBuzzerNotifier
from .plugs import PlugService, PlugTracker
from .remote_control import RemoteController
from .state_store import SetpointMemory
from .thermostat import ThermostatService, ThermostatTracker
from .window_control import WindowController

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Daemon:
    client: MatterClient
    dispatcher: EventDispatcher
    thermostats: ThermostatTracker
    plugs: PlugTracker
    summary: str
    connection_monitor: ConnectionMonitor | None = None
    closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)

    def start(self) -> None:
        if self.connection_monitor is not None:
            self.connection_monitor.start()  # the link counts as down until the client connects

    async def pump(self) -> None:
        """Process events until cancelled."""
        async for event in self.client.events():
            self.dispatcher.dispatch(event)

    async def close(self) -> None:
        for close in self.closers:
            await close()
        self.thermostats.flush()
        self.plugs.flush()


def _build_history(config: Config, path: Path | None) -> JsonlHistory | None:
    if path is None:
        return None
    return JsonlHistory(path, max_bytes=config.history_max_bytes, backups=config.history_backups)


def _build_alerts(config: Config) -> tuple[ConnectionMonitor | None, AvailabilityMonitor | None]:
    """The e-mail alerts (connection lost, device offline); both need `alert_script`."""
    script = config.alert_script
    if script is None:
        return None, None
    if shutil.which(script.command[0]) is None:
        log.error("alert_script %r was not found or is not executable - alerts will fail!", script.command[0])
    notifier = ScriptNotifier(script.command, script.timeout)
    connection = (
        ConnectionMonitor(config.connection_alert, notifier, config.websocket_url)
        if config.connection_alert
        else None
    )
    availability = (
        AvailabilityMonitor(config.node_offline_alert, notifier, watched_node_names(config))
        if config.node_offline_alert
        else None
    )
    return connection, availability


def _summary(config: Config) -> str:
    text = f"Watching {len(config.nodes)} sensor(s) and {len(config.thermostats)} thermostat(s)"
    if config.lights or config.plugs or config.remotes:
        text += (
            f"; {len(config.lights)} light(s) and {len(config.plugs)} plug(s), "
            f"{len(config.remotes)} remote(s)"
        )
    if config.connection_alert:
        text += f"; alerting after {config.connection_alert.after:g}s without a connection"
    if config.node_offline_alert:
        text += f"; alerting when a device is offline for {config.node_offline_alert.after:g}s"
    return text


def build_daemon(config: Config) -> Daemon:
    notifier = TcpBuzzerNotifier(config.buzzer.host, config.buzzer.port) if config.buzzer else None
    alarms = AlarmManager(config, notifier) if config.nodes and notifier else None
    thermostats = ThermostatTracker(config, _build_history(config, config.history_file))
    plug_tracker = PlugTracker(config, _build_history(config, config.plug_history_file))
    light_tracker = LightTracker(config)
    client = MatterClient(config.websocket_url)

    window_controller = WindowController(
        config, ThermostatService(config, client, thermostats), SetpointMemory(config.state_file)
    )
    windows = window_controller if window_controller.enabled else None
    remote_controller = RemoteController(
        config, LightService(config, client, light_tracker), PlugService(config, client, plug_tracker)
    )
    remotes = remote_controller if remote_controller.enabled else None
    connection_monitor, availability = _build_alerts(config)

    dispatcher = EventDispatcher(
        sensor_handlers=[h.handle_event for h in (alarms, windows) if h is not None],
        attribute_handlers=[thermostats.handle_event, light_tracker.handle_event, plug_tracker.handle_event],
        switch_handlers=[remotes.handle_event] if remotes else [],
        availability_handlers=[availability.handle_event] if availability else [],
        connection_handlers=[m.set_connected for m in (connection_monitor, availability) if m is not None],
    )
    client.on_connection_change = dispatcher.dispatch_connection

    return Daemon(
        client=client,
        dispatcher=dispatcher,
        thermostats=thermostats,
        plugs=plug_tracker,
        summary=_summary(config),
        connection_monitor=connection_monitor,
        closers=[
            m.aclose for m in (alarms, windows, remotes, connection_monitor, availability) if m is not None
        ],
    )


async def run(config: Config) -> None:
    daemon = build_daemon(config)

    # Graceful shutdown on Ctrl-C and `systemctl stop` (SIGTERM).
    main_task = asyncio.current_task()
    assert main_task is not None
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # e.g. Windows
            loop.add_signal_handler(sig, main_task.cancel)

    log.info("%s.", daemon.summary)
    daemon.start()
    try:
        await daemon.pump()
    except asyncio.CancelledError:
        log.info("Shutting down.")
    finally:
        await daemon.close()
