"""Message when matterjs-server or a device stays unreachable - and when it is back.

Short blips stay silent; the "restored" message is only sent if the "lost" one was, and always after it. Needs `alerts`
in the config. Every configured device is watched. A device outage is remembered in `w.state` (when it began, whether it
was reported), so the 3-day clock keeps running across a reconnect, a restart and a reload.
"""

import asyncio
import itertools
from datetime import datetime

CONNECTION_AFTER = 300  # seconds down before the message
DEVICE_AFTER = 259200  # 3 days


def setup(w):
    outages, ids = {}, itertools.count()  # key -> {"over": Event, "sent": bool}
    minutes = lambda s: f"{round(s / 60, 1):g}"
    url = w.hub.cfg.url

    async def run(key, outage, started, after, lost, restored):
        """One task per outage: grace period -> lost message -> wait until it is over -> restored message."""
        elapsed = lambda: (w.now() - started).total_seconds()
        if not outage["sent"]:
            if await w.wait(outage["over"], max(0.0, after - elapsed())):
                return  # recovered in time (or dropped: see `on_connection`)
            outage["sent"] = True
            if key[0] == "node":
                w.state[f"offline:{key[1]}"] = {"since": started.isoformat(), "sent": True}
            await w.notify(lost(elapsed()))
        await outage["over"].wait()
        await w.notify(restored(elapsed()))

    def begin(key, started, after, lost, restored, sent=False):
        if key not in outages:
            outage = outages[key] = {"over": asyncio.Event(), "sent": sent}
            w.task((key, next(ids)), run(key, outage, started, after, lost, restored))  # own task: never replaces an older "restored"

    def drop(key):
        """Stop watching without forgetting: the task finishes by itself and still sends "restored"."""
        if outage := outages.pop(key, None):
            outage["over"].set()

    def connection_down():
        begin(("connection",), w.now(), CONNECTION_AFTER,
              lambda s: f"matter_watchdog: {url} unreachable for {minutes(s)} minutes - NOT watching anything.",
              lambda s: f"matter_watchdog: {url} is back after {minutes(s)} minutes.")

    def device_down(node):
        name, key = w.names[node], f"offline:{node}"
        saved = w.state.get(key)
        try:
            started, sent = datetime.fromisoformat(saved["since"]), bool(saved["sent"])
        except (TypeError, KeyError, ValueError):
            started, sent = w.now(), False
            w.state[key] = {"since": started.isoformat(), "sent": False}
        begin(("node", node), started, DEVICE_AFTER,
              lambda s: f"matter_watchdog: {name} (node {node}) offline for {minutes(s)} minutes.",
              lambda s: f"matter_watchdog: {name} (node {node}) is back online.", sent)

    @w.on_startup
    def watching():
        if not w.connected:
            connection_down()  # the link counts as down until the first connection
        else:  # a reload while connected: pick up the device outages we know about
            for node in w.names:
                if f"offline:{node}" in w.state:
                    device_down(node)

    @w.on_connection
    def connection(up):
        if up:
            drop(("connection",))
            return
        connection_down()
        # while the link is down the devices' state is unknown: stop the clocks of outages not yet reported; they start
        # again, with their real start time, when the state arrives after the reconnect
        for key in [k for k, o in outages.items() if k[0] == "node" and not o["sent"]]:
            drop(key)

    @w.on_availability()
    def availability(event):
        if event.node not in w.names:
            return
        if event.available:
            drop(("node", event.node))
            w.state.pop(f"offline:{event.node}", None)
        else:
            device_down(event.node)
