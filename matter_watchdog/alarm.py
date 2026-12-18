"""Core domain logic: when to raise, repeat and cancel alarms.

Two kinds of buzzer alarm per sensor:

* the open-too-long alarm (`alert_timeout_seconds`): sensor open for N seconds -> buzzer;
* extra alerts (`extra_alerts`, a list of rules; each: seconds + months and/or hours): sensor open for
  at least N seconds *while the rule's filters match* -> buzzer. Typical: one rule for the winter months
  ("window open longer than N s in winter") and one for the night hours ("... at night, summer or
  winter"). A window that has been open since the afternoon sounds when a rule's filters start to match.
  Independent of the first alarm (works with `alert_timeout_seconds: null`). Rules that
  become due at the same moment buzz once; a rule is skipped while the buzzer of that sensor is sounding.

Closing the sensor cancels all of them; the open/close cancel gesture cancels all active ones.

No websockets, sockets or JSON here -- only events in, notifications out --
which keeps the behaviour unit-testable with a fake notifier and fake clocks.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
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
        extra_poll_interval: float = 30.0,
    ) -> None:
        self._nodes = config.nodes
        self._cancel_window = config.cancel_window
        self._notifier = notifier
        self._clock = clock
        self._now = now
        self._quiet_poll_interval = quiet_poll_interval
        self._extra_poll_interval = extra_poll_interval

        self._tasks: KeyedTasks[int] = KeyedTasks()
        self._closed: dict[int, bool] = {}
        self._opened_at: dict[int, float] = {}
        # Extra alerts: the sensor's last known state (kept even for sensors whose open-too-long
        # alarm is off) and one task per open sensor that watches all of its rules.
        self._is_open: dict[int, bool] = {}
        self._extra: KeyedTasks[int] = KeyedTasks()
        self._sending: Counter[int] = Counter()  # per sensor: buzzer sequences running right now

    # -- public API ----------------------------------------------------------

    def handle_event(self, event: SensorEvent) -> None:
        node = self._nodes.get(event.node_id)
        if node is None:
            log.debug("Ignoring event for unconfigured node %s", event.node_id)
            return
        if node.extra_alerts:
            was_open = self._is_open.get(node.node_id)
            self._is_open[node.node_id] = not event.is_closed
            if event.is_closed:
                if self._extra.cancel(node.node_id):
                    log.info("Sensor on %s closed; extra alerts cancelled.", node.label)
            elif was_open is not True and node.node_id not in self._extra:
                self._extra.start(node.node_id, self._run_extra_alerts(node))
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
        self._extra.cancel_all()

    async def aclose(self) -> None:
        await asyncio.gather(
            self._tasks.aclose(),
            self._extra.aclose(),
        )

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
            await self._send_sequence(node)
        except asyncio.CancelledError:
            log.info("✅ Timer cancelled for %s.", node.label)
            raise
        except Exception:
            log.exception("Unexpected error in alarm for %s", node.label)

    async def _send_sequence(self, node: NodeConfig) -> None:
        """`_send_repeatedly`, marking the sensor as "buzzing" meanwhile (extra alerts do not pile on)."""
        self._sending[node.node_id] += 1
        try:
            await self._send_repeatedly(node)
        finally:
            self._sending[node.node_id] -= 1

    async def _send_repeatedly(self, node: NodeConfig) -> None:
        """Send the payload up to `max_sends` times, `repeat_interval` apart (quiet hours respected)."""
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

    # -- extra alerts --------------------------------------------------------

    async def _run_extra_alerts(self, node: NodeConfig) -> None:
        """One task per open sensor for all its rules (so rules due together buzz only once)."""
        opened = self._clock()
        pending = list(node.extra_alerts)
        waiting_logged = False
        try:
            while pending:
                elapsed = self._clock() - opened
                # a rule is due when the sensor was open long enough AND its months/hours match now
                due = [r for r in pending if elapsed >= r.timeout and r.active(self._now())]
                if due:
                    pending = [r for r in pending if r not in due]
                    if self._sending[node.node_id] > 0:
                        log.info("Extra alert for %s: the buzzer of this sensor is already sounding.", node.label)
                    else:
                        log.warning("🔔 EXTRA ALERT: sensor (%s) is OPEN (months/hours match)!", node.label)
                        await self._send_sequence(node)
                    continue
                not_yet = [r.timeout - elapsed for r in pending if elapsed < r.timeout]
                if not not_yet and not waiting_logged:
                    log.info("Extra alert for %s: open long enough, waiting for its months/hours.", node.label)
                    waiting_logged = True
                # sleep until the next timeout runs out, but poll the clock for the months/hours filters
                await asyncio.sleep(min([*not_yet, self._extra_poll_interval]))
        except asyncio.CancelledError:
            log.info("✅ Extra alerts cancelled for %s.", node.label)
            raise
        except Exception:
            log.exception("Unexpected error in the extra alerts for %s", node.label)
