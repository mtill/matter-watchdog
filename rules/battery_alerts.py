"""Message when a sensor's battery runs low - a dead sensor otherwise looks exactly like a closed window.

`rule_settings.battery_alerts` (`default` + `per_device.<name>`):

    "battery_alerts": { "default": { "low_percent": 20, "critical_percent": 10, "remind_every_days": 7 } }

One message when the level drops to "low" (<= low_percent), one at "critically low" (<= critical_percent);
`remind_every_days` repeats it while it stays low (0 = never). It re-arms once the battery is MARGIN points better. The
device's own charge level and "replace" flag count too; the worst verdict wins. What was sent is in `w.state`, so a
restart or reload does not message again.
"""

from datetime import datetime

from matter_watchdog import SetupError, number, positive

OPTIONS = {"low_percent": positive, "critical_percent": positive, "remind_every_days": number}
OK, WARNING, CRITICAL = 0, 1, 2
LABEL = {WARNING: "low", CRITICAL: "critically low"}
MARGIN = 5
REMIND_CHECK = 6 * 3600


def setup(w):
    limits = {}
    for node, cfg in w.device_settings("battery_alerts", OPTIONS, kind="sensor"):
        warn, critical = cfg.get("low_percent"), cfg.get("critical_percent")
        if warn is None or critical is None or critical > warn or warn >= 100:
            raise SetupError(f"battery_alerts[{node}]: needs critical_percent <= low_percent < 100")
        limits[node] = (warn, critical, cfg.get("remind_every_days", 0) * 86400)

    if not limits:  # no settings: handle nothing (an empty device list in on_change would mean "every device")
        return

    def severity(node, margin=0):
        d, (warn, critical, _) = w.sensor(node), limits[node]
        found = OK
        if (p := d.battery_percent) is not None:
            found = CRITICAL if p <= critical + margin else WARNING if p <= warn + margin else OK
        if d.battery_level in (WARNING, CRITICAL):
            found = max(found, d.battery_level)
        return CRITICAL if d.battery_replace else found

    async def check(node, reminder=False):
        key, now = f"battery:{node}", w.now()
        info = dict(w.state.get(key) or {})
        notified, remind = info.get("notified", OK), limits[node][2]
        worse, better, text = severity(node), severity(node, MARGIN), None
        name, percent = w.names.get(node, node), w.sensor(node).battery_percent
        if worse > notified and not reminder:
            info.update(notified=worse, mailed_at=now.isoformat())
            text = f"{name} (node {node}): battery {LABEL[worse]}"
        elif better < notified and not reminder:
            info["notified"] = better
            w.log.info("%s: battery is fine again.", name)
            if better == OK:
                info.pop("mailed_at", None)
        elif notified > OK and remind and "mailed_at" in info and (now - datetime.fromisoformat(info["mailed_at"])).total_seconds() >= remind:
            info["mailed_at"] = now.isoformat()
            text = f"reminder - {name} (node {node}): battery {LABEL[notified]}"
        w.state[key] = info
        if text:
            await w.notify(f"matter_watchdog: {text}" + (f" ({percent:g} %)" if percent is not None else "") + " - replace it soon.")

    @w.on_change(*[w.sensor(n) for n in limits], fields=("battery_percent", "battery_level", "battery_replace"))
    async def reported(change):
        await check(change.node_id)

    @w.on_startup
    def start():
        async def reminders():
            while True:
                await w.sleep(REMIND_CHECK)
                for node in limits:
                    await check(node, reminder=True)
        w.task("battery-reminders", reminders())
