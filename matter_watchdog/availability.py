"""Alerts when a watched device (door/window sensor, thermostat) goes offline - and when it is back.

A dead battery or a Thread network problem makes a device silently stop reporting while the
websocket stays healthy - so its alarm or window logic would quietly stop working. matterjs-server
tells us via the node's `available` flag.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from time import monotonic

from .config import Config, NodeOfflineConfig
from .notifier import Notifier
from .outage_alerts import AlertPolicy, OutageTracker
from .protocol import NodeAvailability


def watched_node_names(config: Config) -> dict[int, str]:
    """Every node whose silence matters: alarm/window sensors, thermostats, lights, plugs and remotes."""
    names = {t.node_id: t.name for t in config.thermostats.values()}
    names.update({light.node_id: light.name for light in config.lights.values()})
    names.update({plug.node_id: plug.name for plug in config.plugs.values()})
    names.update({remote.node_id: remote.name for remote in config.remotes.values()})
    window_sensors = [s for t in config.thermostats.values() for s in t.window_sensors]
    window_sensors += [s for p in config.plugs.values() for s in p.window_sensors]
    for sensor_id in window_sensors:
        names.setdefault(sensor_id, f"window sensor {sensor_id}")
    names.update({n.node_id: n.name for n in config.nodes.values()})
    return names


class AvailabilityMonitor:
    def __init__(
        self,
        config: NodeOfflineConfig,
        notifier: Notifier,
        names: Mapping[int, str],
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        policy = AlertPolicy(
            after=config.after, lost_message=config.message, restored_message=config.restored_message
        )
        self._tracker: OutageTracker[int] = OutageTracker(policy, notifier, clock=clock)
        self._names = dict(names)

    def handle_event(self, event: NodeAvailability) -> None:
        name = self._names.get(event.node_id)
        if name is None:
            return
        if event.available:
            self._tracker.end(event.node_id)
        else:
            self._tracker.begin(
                event.node_id,
                f"{name} (node {event.node_id}) is offline - it is NOT being watched!",
                {"name": name, "node_id": str(event.node_id)},
            )

    def set_connected(self, connected: bool) -> None:
        """While the websocket is down the devices' state is unknown: no new alerts from it.

        (Offline alerts already sent stay open; after reconnecting, the fresh state of every
        node arrives and settles them.)
        """
        if not connected:
            self._tracker.drop_unalerted()

    async def aclose(self) -> None:
        await self._tracker.aclose()
