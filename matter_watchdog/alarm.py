"""Core domain logic: when to raise, repeat and cancel alarms.

No websockets, sockets or JSON here -- only events in, notifications out --
which keeps the behaviour unit-testable with a fake notifier and fake clocks.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from time import monotonic

from .config import Config, NodeConfig
from .notifier import NotificationError, Notifier
from .protocol import SensorEvent
from .tasks import KeyedTasks

log = logging.getLogger(__name__)


class AlarmManager:
    def __init__(
        self,
        config: Config,
        notifier: Notifier,
        *,
        clock: Callable[[], float] = monotonic,
        now: Callable[[], datetime] = datetime.now,
        quiet_poll_interval: float = 60.0,
    ) -> None:
        self._nodes = config.nodes
        self._cancel_window = config.cancel_window
        self._notifier = notifier
        self._clock = clock
        self._now = now
        self._quiet_poll_interval = quiet_poll_interval

        self._tasks: KeyedTasks[int] = KeyedTasks()
        self._closed: dict[int, bool] = {}
        self._opened_at: dict[int, float] = {}

    # -- public API ----------------------------------------------------------

    def handle_event(self, event: SensorEvent) -> None:
        node = self._nodes.get(event.node_id)
        if node is None:
            log.debug("Ignoring event for unconfigured node %s", event.node_id)
            return
        if node.alert_timeout is None:
            log.debug("Ignoring event for %s: its alert is switched off.", node.label)
            return

        previous = self._closed.get(node.node_id)
        # Snapshots (state re-sync after reconnect) update state but are never a user gesture.
        is_cancel_gesture = self._track_gesture(node.node_id, event.is_closed) and not event.snapshot

        if event.is_closed:
            if self._tasks.cancel(node.node_id):
                log.info("Sensor on %s closed.", node.label)
        elif previous is not False and node.node_id not in self._tasks:
            log.info("Sensor on %s opened.", node.label)
            self._tasks.start(node.node_id, self._run_alarm(node, node.alert_timeout))

        if is_cancel_gesture:
            log.info(
                "Open/close within %g seconds detected on %s; cancelling all active alarms.",
                self._cancel_window,
                node.label,
            )
            self.cancel_all()

    def cancel_all(self) -> None:
        self._tasks.cancel_all()

    async def aclose(self) -> None:
        await self._tasks.aclose()

    # -- internals -----------------------------------------------------------

    def _track_gesture(self, node_id: int, is_closed: bool) -> bool:
        """Record state; True if the sensor was opened and re-closed quickly."""
        now = self._clock()
        previous = self._closed.get(node_id)
        self._closed[node_id] = is_closed

        if not is_closed:
            if previous is not False:
                self._opened_at[node_id] = now
            return False

        opened_at = self._opened_at.pop(node_id, None)
        return opened_at is not None and now - opened_at <= self._cancel_window

    async def _wait_until_allowed(self, node: NodeConfig) -> None:
        """Wait out quiet hours in short steps.

        One long sleep until the window's end would be wrong after a DST change or a clock
        adjustment, so the wall clock is re-checked every `quiet_poll_interval` seconds.
        """
        if node.quiet_hours is None:
            return
        announced = False
        while (remaining := node.quiet_hours.seconds_until_end(self._now())) > 0:
            if not announced:
                log.info("Alarm for %s is paused until its quiet hours end.", node.label)
                announced = True
            await asyncio.sleep(min(remaining, self._quiet_poll_interval))

    async def _run_alarm(self, node: NodeConfig, timeout: float) -> None:
        try:
            await asyncio.sleep(timeout)
            await self._wait_until_allowed(node)
            log.warning(
                "🚨 ALERT: sensor (%s) has been OPEN for %g seconds!",
                node.label,
                timeout,
            )
            for attempt in range(1, node.max_sends + 1):
                await self._wait_until_allowed(node)
                try:
                    await self._notifier.send(node.payload)
                    log.info(
                        "TCP payload sent for %s (attempt %d/%d).",
                        node.label, attempt, node.max_sends,
                    )
                except NotificationError as e:
                    log.error(
                        "Failed to send TCP payload for %s (attempt %d/%d): %s",
                        node.label, attempt, node.max_sends, e,
                    )
                if attempt < node.max_sends:
                    await asyncio.sleep(node.repeat_interval)
        except asyncio.CancelledError:
            log.info("✅ Timer cancelled for %s.", node.label)
            raise
        except Exception:
            log.exception("Unexpected error in alarm for %s", node.label)
