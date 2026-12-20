"""E-mail when matterjs-server or a device stays unreachable - and when it is back.

Short blips stay silent; the "restored" mail is only sent if the "lost" mail was, and always after it.
JSON needs:  "alerts": { "script": [...] }.  Every device in the JSON inventory is watched.

A device outage is remembered in `w.state` (when it began, whether it was mailed), so the 3-day clock keeps
running across a reconnect to matterjs-server, a daemon restart and a reload - it is not started over each time.
"""

import asyncio
import itertools
from datetime import datetime

from matter_watchdog.notifier import NotificationError

SERVER_URL = "ws://127.0.0.1:5580/ws"  # only used in the texts below
CONNECTION_AFTER = 300  # seconds down before the mail
DEVICE_AFTER = 259200  # 3 days


def setup(w):
    outages = {}  # key -> {"over": Event, "mailed": bool}
    task_ids = itertools.count()

    async def mail(text):
        try:
            await w.notify(text)
        except NotificationError as e:
            w.log.error("Could not send mail: %s", e)

    def minutes(seconds):
        return f"{round(seconds / 60, 1):g}"

    async def run(key, outage, started, after, lost, restored):
        """One task per outage: grace period -> lost mail -> wait until it is over -> restored mail."""
        def elapsed():
            return (w.now() - started).total_seconds()

        if not outage["mailed"]:
            if await w.wait(outage["over"], max(0.0, after - elapsed())):
                return  # recovered in time (or dropped: see `connection`)
            outage["mailed"] = True
            if key[0] == "node":
                w.state[f"offline:{key[1]}"] = {"since": started.isoformat(), "mailed": True}
            await mail(lost(elapsed()))
        await outage["over"].wait()
        await mail(restored(elapsed()))

    def begin(key, started, after, lost, restored, mailed=False):
        if key in outages:
            return
        outage = outages[key] = {"over": asyncio.Event(), "mailed": mailed}
        # a task of its own per outage: a new outage must never replace (cancel) the old one's "restored" mail
        w.task((key, next(task_ids)), run(key, outage, started, after, lost, restored))

    def drop(key):
        """Stop watching without forgetting: the task finishes by itself (the 'restored' mail is not cancelled)."""
        if outage := outages.pop(key, None):
            outage["over"].set()

    # -- the websocket ------------------------------------------------------------
    def connection_down():
        begin(
            ("connection",), w.now(), CONNECTION_AFTER,
            lambda s: f"matter-watchdog: {SERVER_URL} unreachable for {minutes(s)} minutes - NOT watching anything.",
            lambda s: f"matter-watchdog: {SERVER_URL} is back after {minutes(s)} minutes.",
        )  # fmt: skip

    @w.on_startup
    def watching():
        if not w.connected:
            connection_down()  # the link counts as down until the first connection
            return
        for node_id in w.names:  # a reload while connected: pick up the device outages we know about
            if f"offline:{node_id}" in w.state:
                device_down(node_id)

    @w.on_connection
    def connection(connected):
        if connected:
            drop(("connection",))
            return
        connection_down()
        # while the link is down the devices' state is unknown: stop the clocks of outages not yet mailed.
        # They start again - with their real start time - when the state arrives after the reconnect.
        for key in [k for k, o in outages.items() if k[0] == "node" and not o["mailed"]]:
            drop(key)

    # -- devices --------------------------------------------------------------------
    def device_down(node_id):
        key, name, state_key = ("node", node_id), w.names[node_id], f"offline:{node_id}"
        if key in outages:
            return
        try:
            saved = w.state.get(state_key)
            started, mailed = datetime.fromisoformat(saved["since"]), bool(saved["mailed"])
        except (TypeError, KeyError, ValueError):
            started, mailed = w.now(), False
            w.state[state_key] = {"since": started.isoformat(), "mailed": False}
        begin(
            key, started, DEVICE_AFTER,
            lambda s: f"matter-watchdog: {name} (node {node_id}) offline for {minutes(s)} minutes.",
            lambda s: f"matter-watchdog: {name} (node {node_id}) is back online.",
            mailed,
        )  # fmt: skip

    @w.on_availability()
    def availability(event):
        if event.node_id not in w.names:
            return
        if event.available:
            drop(("node", event.node_id))
            w.state.pop(f"offline:{event.node_id}", None)
        else:
            device_down(event.node_id)
