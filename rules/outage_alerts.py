"""Message when matterjs-server or a device stays unreachable - and when it is back.

`rule_settings.outage_alerts` (these are the defaults, also used without this block):

    "outage_alerts": {
      "server_after_minutes": 5,
      "default": { "offline_after_days": 3, "dead_after_days": 7, "remind_every_days": 7 },
      "per_device": { "kellergitter_sensor": { "offline_after_days": 1 }, "bad_plug": { "enabled": false } }
    }

Every configured device is watched. It is "offline" after `offline_after_days`, "probably dead" after
`dead_after_days` (then repeated every `remind_every_days`), and one message says when it is back. 0 switches a step
off. Short blips stay silent; "back" is only sent if something was reported before. When an outage began and what was
sent are in `w.state`, so a restart or reload does not restart the clock. Nothing is judged about Matter devices while
matterjs-server is unreachable. Needs `alerts` in the config.
"""

from datetime import datetime

from matter_watchdog import SetupError, number, validate

DEVICE_KINDS = ("sensor", "thermostat", "light", "plug", "remote", "hygrometer")
MAINS = ("light", "plug")  # everything else runs on a battery
OPTIONS = {"offline_after_days": number, "dead_after_days": number, "remind_every_days": number}
DEFAULTS = {"offline_after_days": 3, "dead_after_days": 7, "remind_every_days": 7}
SERVER_AFTER_MINUTES = 5
DAY = 86400
CHECK_EVERY = 60
RETRY_AFTER = 3600  # a message that could not be delivered
OK, OFFLINE, DEAD = 0, 1, 2


def setup(w):
    section = validate(w.settings.get("outage_alerts") or {},
                       {"server_after_minutes": number, "default": dict, "per_device": dict}, "outage_alerts")
    per_device = {"default": {**DEFAULTS, **(section.get("default") or {})}, "per_device": section.get("per_device") or {}}
    limits = {}  # node -> (offline after s, dead after s, remind every s)
    for node, cfg in w.device_settings("outage_alerts", OPTIONS, kind=DEVICE_KINDS, section=per_device):
        values = [cfg.get(option) or 0 for option in OPTIONS]
        if min(values) < 0:
            raise SetupError(f"outage_alerts[{node}]: days must not be negative")
        limits[node] = tuple(days * DAY for days in values)
    server_after = (section.get("server_after_minutes", SERVER_AFTER_MINUTES) or 0) * 60
    kind = {node: spec.kind for node, spec in w.hub.cfg.devices.items()}
    retry_at = {}  # node -> when to try a failed message again
    server = {"since": None, "sent": False}

    def age(iso):
        return (w.now() - datetime.fromisoformat(iso)).total_seconds()

    # -- devices ------------------------------------------------------------------------------------

    def went_offline(node):
        """The record of the running outage (started now, if there is none yet)."""
        key = f"offline:{node}"
        if key not in w.state:
            w.state[key] = {"since": w.now().isoformat(), "stage": OK}
        record = w.state[key]
        return {**record, "stage": record.get("stage", OFFLINE if record.get("sent") else OK)}  # "sent": older format

    async def came_back(node):
        retry_at.pop(node, None)
        record = w.state.pop(f"offline:{node}", None)
        if record and (record.get("stage") or record.get("sent")):
            await w.notify(f"matter_watchdog: {w.names[node]} (node {node}) is back online.")

    async def check(node):
        if kind[node] != "hygrometer" and not w.connected:
            return
        if w.hub.available.get(node) is True:
            await came_back(node)
            return
        record = went_offline(node)
        offline_after, dead_after, remind = limits[node]
        stage, silent = record["stage"], age(record["since"])
        reminder = False
        if dead_after and silent >= dead_after:
            reminder = stage == DEAD
            if reminder and not (remind and age(record["mailed_at"]) >= remind):
                return
            new_stage = DEAD
        elif offline_after and silent >= offline_after and stage == OK:
            new_stage = OFFLINE
        else:
            return
        if node in retry_at and w.now().timestamp() < retry_at[node]:
            return
        duration = f"{round(silent / DAY, 1):g} days"
        if new_stage == DEAD:
            what = f"has been offline for {duration} - probably dead (check the {'power' if kind[node] in MAINS else 'battery'})."
        else:
            what = f"offline for {duration}."
        text = f"matter_watchdog: {'reminder - ' if reminder else ''}{w.names[node]} (node {node}) {what}"
        key = f"offline:{node}"
        before = w.state[key]
        sent = w.state[key] = {"since": record["since"], "stage": new_stage, "mailed_at": w.now().isoformat()}
        w.log.warning("ALERT: %s", text)
        if not await w.notify(text):
            retry_at[node] = w.now().timestamp() + RETRY_AFTER
            if w.state.get(key) is sent:  # still the same outage
                w.state[key] = before

    @w.on_availability(*limits) if limits else (lambda fn: fn)
    async def availability(event):
        if event.available:
            await came_back(event.node)
        else:
            went_offline(event.node)

    @w.every(CHECK_EVERY)
    async def watch():
        for node in limits:
            await check(node)

    # -- matterjs-server ----------------------------------------------------------------------------

    def minutes():
        return f"{round((w.now() - server['since']).total_seconds() / 60, 1):g} minutes"

    async def lost():
        server["sent"] = True
        await w.notify(f"matter_watchdog: {w.hub.cfg.url} unreachable for {minutes()} - NOT watching Matter devices.")

    def server_down():
        if server["since"] is None and server_after:
            server["since"] = w.now()
            w.after(server_after, lost, key="server")

    @w.on_startup
    def start():
        if not w.connected:
            server_down()  # the link counts as down until the first connection

    @w.on_connection
    async def connection(up):
        if not up:
            server_down()
            return
        w.cancel("server")
        if server["sent"]:
            await w.notify(f"matter_watchdog: {w.hub.cfg.url} is back after {minutes()}.")
        server.update(since=None, sent=False)
