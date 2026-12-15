"""Escalation of an outage: "lost" message after a grace period, "restored" message afterwards.

Shared by the connection monitor (one outage: the websocket) and the availability monitor
(one outage per offline node). For each outage:

* nothing is sent while it is shorter than `after` seconds - brief blips stay silent;
* then the lost message goes out (up to `max_sends` times, `repeat_interval` apart);
* when it ends, the restored message follows - but only if the lost message was sent.

Each outage is its own object, so a new outage can never be confused with the previous one.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass, field
from time import monotonic
from typing import Generic, TypeVar

from .notifier import NotificationError, Notifier
from .tasks import KeyedTasks

log = logging.getLogger(__name__)

K = TypeVar("K", bound=Hashable)


@dataclass(frozen=True, slots=True)
class AlertPolicy:
    after: float
    lost_message: str  # template: {seconds}, {minutes} plus the fields given to `begin`
    restored_message: str | None  # None = no "restored" message
    max_sends: int = 1
    repeat_interval: float = 0.0


@dataclass(slots=True)
class _Outage:
    subject: str
    fields: Mapping[str, str]
    down_since: float
    stop: asyncio.Event = field(default_factory=asyncio.Event)  # set when the outage is over
    alerted: bool = False  # True once the grace period passed and the lost message goes out
    task: asyncio.Task[None] | None = None


async def _wait(stop: asyncio.Event, seconds: float) -> bool:
    """Sleep up to `seconds`; True if `stop` was set meanwhile."""
    try:
        await asyncio.wait_for(stop.wait(), seconds)
        return True
    except TimeoutError:
        return False


class OutageTracker(Generic[K]):
    def __init__(
        self,
        policy: AlertPolicy,
        notifier: Notifier,
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._policy = policy
        self._notifier = notifier
        self._clock = clock
        self._outages: dict[K, _Outage] = {}
        self._tasks: KeyedTasks[int] = KeyedTasks()
        self._ids = itertools.count()

    def begin(self, key: K, subject: str, fields: Mapping[str, str] | None = None) -> None:
        """An outage starts. Repeated reports for an outage already open are ignored."""
        if key in self._outages:
            return
        outage = _Outage(subject, fields or {}, self._clock())
        self._outages[key] = outage
        outage.task = self._tasks.start(next(self._ids), self._alert(outage))

    def end(self, key: K) -> None:
        """The outage is over."""
        outage = self._outages.pop(key, None)
        if outage is None:
            return
        outage.stop.set()  # ends the "lost" task gracefully: a message already being sent is not cut off
        if outage.alerted:
            down_for = self._clock() - outage.down_since
            log.info("Recovered after %s: %s", self._duration(down_for), outage.subject)
            self._tasks.start(next(self._ids), self._send_restored(outage, down_for))

    def drop_unalerted(self) -> None:
        """Forget outages whose alert has not fired yet (their status became unknown)."""
        for key, outage in list(self._outages.items()):
            if not outage.alerted:
                outage.stop.set()
                del self._outages[key]

    async def aclose(self) -> None:
        await self._tasks.aclose()

    # -- internals -----------------------------------------------------------

    @staticmethod
    def _duration(seconds: float) -> str:
        return f"{round(seconds / 60, 1):g} min"

    def _format(self, template: str, outage: _Outage, down_for: float) -> str:
        return template.format(
            seconds=f"{down_for:.0f}",
            minutes=f"{round(down_for / 60, 1):g}",
            **outage.fields,
        )

    async def _alert(self, outage: _Outage) -> None:
        policy = self._policy
        if await _wait(outage.stop, policy.after):
            return  # recovered in time
        outage.alerted = True  # (no await between the wait and this line)
        log.error("%s (for %g seconds)", outage.subject, policy.after)
        for attempt in range(1, policy.max_sends + 1):
            message = self._format(policy.lost_message, outage, self._clock() - outage.down_since)
            try:
                await self._notifier.send(message)
                log.info("Alert sent for '%s' (attempt %d/%d).", outage.subject, attempt, policy.max_sends)
            except NotificationError as e:
                log.error(
                    "Failed to send alert for '%s' (attempt %d/%d): %s",
                    outage.subject, attempt, policy.max_sends, e,
                )
            if attempt < policy.max_sends and await _wait(outage.stop, policy.repeat_interval):
                break

    async def _send_restored(self, outage: _Outage, down_for: float) -> None:
        template = self._policy.restored_message
        if template is None:
            return
        if outage.task is not None:  # a "lost" message may still be in flight: let it finish, keep the order
            await asyncio.gather(outage.task, return_exceptions=True)
        try:
            await self._notifier.send(self._format(template, outage, down_for))
            log.info("Restored message sent for '%s'.", outage.subject)
        except NotificationError as e:
            log.error("Failed to send restored message for '%s': %s", outage.subject, e)
