"""Alerts when the link to matterjs-server stays down - and when it is back.

While the websocket is down, no sensor or thermostat event is seen - the watchdog is blind.
The escalation (grace period, "lost" message, "restored" message) is in outage_alerts.py.
"""

from __future__ import annotations

from collections.abc import Callable
from time import monotonic

from .config import ConnectionAlertConfig
from .notifier import Notifier
from .outage_alerts import AlertPolicy, OutageTracker

_KEY = "connection"
_SUBJECT = "No connection to matterjs-server - sensors and thermostats are NOT being watched!"


class ConnectionMonitor:
    def __init__(
        self,
        config: ConnectionAlertConfig,
        notifier: Notifier,
        url: str,
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        policy = AlertPolicy(
            after=config.after,
            lost_message=config.message,
            restored_message=config.restored_message,
            max_sends=config.max_sends,
            repeat_interval=config.repeat_interval,
        )
        self._tracker: OutageTracker[str] = OutageTracker(policy, notifier, clock=clock)
        self._fields = {"url": url}
        self._closed = False

    def start(self) -> None:
        """Begin watching. The link counts as down until `set_connected(True)`."""
        self._tracker.begin(_KEY, _SUBJECT, self._fields)

    def set_connected(self, connected: bool) -> None:
        if self._closed:
            return
        if connected:
            self._tracker.end(_KEY)
        else:
            self._tracker.begin(_KEY, _SUBJECT, self._fields)  # no-op if the outage is already open

    async def aclose(self) -> None:
        self._closed = True
        await self._tracker.aclose()
