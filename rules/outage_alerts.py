"""E-mail when matterjs-server or a device stays unreachable - and when it is back.

Short blips stay silent; the "restored" mail is only sent if the "lost" mail was, and always after it.
JSON needs:  "alerts": { "script": ["/opt/scripts/send-mail.sh", "--to", "me@example.com"] }
Every device in the JSON inventory is watched.
"""

import asyncio
import time

from matter_watchdog.notifier import NotificationError

SERVER_URL = "ws://127.0.0.1:5580/ws"  # only used in the texts below
CONNECTION_AFTER = 300  # seconds down before the first mail
DEVICE_AFTER = 259200  # 3 days


def setup(w):
    outages = {}  # key -> {"stop": Event, "alerted": bool}

    async def mail(text):
        try:
            await w.notify(text)
        except NotificationError as e:
            w.log.error("Could not send mail: %s", e)

    async def outage(key, after, lost, restored):
        """One task per outage: grace period -> lost mail -> wait until it is over -> restored mail."""
        state = outages[key]
        started = time.monotonic()
        if await w.wait(state["stop"], after):
            return  # recovered in time
        state["alerted"] = True
        await mail(lost(time.monotonic() - started))
        await state["stop"].wait()
        await mail(restored(time.monotonic() - started))

    def begin(key, *args):
        if key not in outages:
            outages[key] = {"stop": asyncio.Event(), "alerted": False}
            w.task(key, outage(key, *args))

    def end(key):
        if state := outages.pop(key, None):
            state["stop"].set()  # the task finishes (and sends "restored") by itself; do not cancel it

    def minutes(seconds):
        return f"{round(seconds / 60, 1):g}"

    # -- the websocket ------------------------------------------------------------
    @w.on_startup
    def watching():
        down()  # the link counts as down until the first connection

    def down():
        begin(
            "connection", CONNECTION_AFTER,
            lambda s: f"matter-watchdog: {SERVER_URL} unreachable for {minutes(s)} minutes - NOT watching anything.",
            lambda s: f"matter-watchdog: {SERVER_URL} is back after {minutes(s)} minutes.",
        )  # fmt: skip

    @w.on_connection
    def connection(connected):
        if connected:
            end("connection")
            return
        down()
        for key in [k for k, o in outages.items() if k != "connection" and not o["alerted"]]:
            end(key)  # while the link is down the devices' state is unknown: drop device outages not yet mailed

    # -- devices --------------------------------------------------------------------
    @w.on_availability()
    def availability(event):
        name = w.names.get(event.node_id)
        if name is None:
            return
        key = ("node", event.node_id)
        if event.available:
            end(key)
        else:
            begin(
                key, DEVICE_AFTER,
                lambda s: f"matter-watchdog: {name} (node {event.node_id}) offline for {minutes(s)} minutes.",
                lambda s: f"matter-watchdog: {name} (node {event.node_id}) is back online.",
            )  # fmt: skip
