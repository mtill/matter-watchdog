"""Core domain logic: when to raise, repeat and cancel alarms.

Three kinds of buzzer alarm per sensor:

* the open-too-long alarm (`alert_timeout_seconds`): sensor open for N seconds -> buzzer;
* the evening warning (`evening_warning.times`): at each configured time of day, a sensor that is
  still open -> buzzer. It is independent of the first one: it also works with
  `alert_timeout_seconds: null`, and it is skipped while the first kind of alarm of that sensor is
  still running (that one is already buzzing, or about to).

* the winter alert (`winter_alert`: months + seconds): sensor open for N seconds, and that moment falls in
  one of the configured calendar months -> buzzer. Not repeated if the open-too-long alarm has already
  sounded for this opening.

Closing the sensor cancels all of them; the open/close cancel gesture cancels all active ones.

No websockets, sockets or JSON here -- only events in, notifications out --
which keeps the behaviour unit-testable with a fake notifier and fake clocks.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from time import monotonic

from .config import Config, NodeConfig, WinterAlert
from .notifier import NotificationError, Notifier
from .protocol import SensorEvent
from .schedule import last_due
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
        evening_poll_interval: float = 30.0,
    ) -> None:
        self._nodes = config.nodes
        self._cancel_window = config.cancel_window
        self._notifier = notifier
        self._clock = clock
        self._now = now
        self._quiet_poll_interval = quiet_poll_interval
        self._evening_poll_interval = evening_poll_interval

        self._tasks: KeyedTasks[int] = KeyedTasks()
        self._closed: dict[int, bool] = {}
        self._opened_at: dict[int, float] = {}
        # Evening warning: the sensor's last known state (kept even for sensors whose
        # open-too-long alarm is off), one clock-watching task per sensor, and the running warnings.
        self._is_open: dict[int, bool] = {}
        self._evening_clocks: KeyedTasks[int] = KeyedTasks()
        self._evening_warnings: KeyedTasks[int] = KeyedTasks()
        self._winter: KeyedTasks[int] = KeyedTasks()
        self._alarmed: set[int] = set()  # sensors whose open-too-long alarm sounded for this opening

    # -- public API ----------------------------------------------------------

    def start(self) -> None:
        """Start the daily clock of every sensor that has an evening warning."""
        for node in self._nodes.values():
            if node.evening_warning_times:
                self._evening_clocks.start(node.node_id, self._watch_evening(node))

    def handle_event(self, event: SensorEvent) -> None:
        node = self._nodes.get(event.node_id)
        if node is None:
            log.debug("Ignoring event for unconfigured node %s", event.node_id)
            return
        if event.is_closed:
            self._alarmed.discard(node.node_id)
        if node.evening_warning_times or node.winter_alert is not None:
            was_open = self._is_open.get(node.node_id)
            self._is_open[node.node_id] = not event.is_closed
            if event.is_closed:
                if self._evening_warnings.cancel(node.node_id):
                    log.info("Sensor on %s closed; evening warning stopped.", node.label)
                if self._winter.cancel(node.node_id):
                    log.info("Sensor on %s closed; winter alert cancelled.", node.label)
            elif (
                node.winter_alert is not None
                and was_open is not True
                and node.node_id not in self._winter
            ):
                self._winter.start(node.node_id, self._run_winter_alert(node, node.winter_alert))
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
        self._evening_warnings.cancel_all()
        self._winter.cancel_all()

    async def aclose(self) -> None:
        await asyncio.gather(
            self._tasks.aclose(),
            self._evening_warnings.aclose(),
            self._evening_clocks.aclose(),
            self._winter.aclose(),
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
            self._alarmed.add(node.node_id)
            await self._send_repeatedly(node)
        except asyncio.CancelledError:
            log.info("✅ Timer cancelled for %s.", node.label)
            raise
        except Exception:
            log.exception("Unexpected error in alarm for %s", node.label)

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

    # -- evening warning -----------------------------------------------------

    async def _watch_evening(self, node: NodeConfig) -> None:
        """Poll the wall clock (like the schedules do: DST changes and clock jumps cannot skip a time)."""
        last = self._now()
        while True:
            await asyncio.sleep(self._evening_poll_interval)
            now = self._now()
            due = last_due(node.evening_warning_times, last, now)
            last = now
            if due is None:
                continue
            try:
                self._evening_check(node, due.time.strftime("%H:%M"))
            except Exception:
                log.exception("Unexpected error in the evening check for %s", node.label)

    def _evening_check(self, node: NodeConfig, at: str) -> None:
        state = self._is_open.get(node.node_id)
        if state is None:
            log.warning("Evening check %s for %s: its state is not known yet - no warning.", at, node.label)
        elif not state:
            log.info("Evening check %s: %s is closed.", at, node.label)
        elif node.node_id in self._tasks:
            log.info(
                "Evening check %s: %s is open, but its open-too-long alarm is already running.", at, node.label
            )
        else:
            log.warning("🌙 Evening check %s: %s is still OPEN.", at, node.label)
            self._evening_warnings.start(node.node_id, self._run_evening_warning(node))

    async def _run_evening_warning(self, node: NodeConfig) -> None:
        try:
            await self._send_repeatedly(node)
        except asyncio.CancelledError:
            log.info("✅ Evening warning cancelled for %s.", node.label)
            raise
        except Exception:
            log.exception("Unexpected error in the evening warning for %s", node.label)

    # -- winter alert --------------------------------------------------------

    async def _run_winter_alert(self, node: NodeConfig, alert: WinterAlert) -> None:
        try:
            await asyncio.sleep(alert.timeout)
            if (month := self._now().month) not in alert.months:
                log.info("Winter alert for %s: month %d is not a winter month - no alert.", node.label, month)
                return
            if node.node_id in self._alarmed:
                log.info("Winter alert for %s: its open-too-long alarm has already sounded.", node.label)
                return
            log.warning(
                "❄ WINTER ALERT: sensor (%s) has been OPEN for %g seconds!", node.label, alert.timeout
            )
            await self._send_repeatedly(node)
        except asyncio.CancelledError:
            log.info("✅ Winter alert cancelled for %s.", node.label)
            raise
        except Exception:
            log.exception("Unexpected error in the winter alert for %s", node.label)
