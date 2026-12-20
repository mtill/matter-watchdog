"""Mail when a sensor's battery runs low - a dead sensor otherwise looks exactly like a closed window.

Configured per sensor in `rules.settings.battery_alerts` (`default` + `devices.<node_id>`, like `heating`):

    "battery_alerts": {
      "default": { "warn_percent": 20, "critical_percent": 10, "remind_days": 7 },
      "devices": { "40": { "warn_percent": 30 } }          # e.g. the freezer sensor: warn earlier
    }

One mail when the level drops to "low" (<= warn_percent) and one when it drops to "critically low"
(<= critical_percent); `remind_days` repeats the mail while it stays low (0 = never). It re-arms once the
battery is clearly better again (+5 points, so a reading flickering around the limit does not mail twice).

What a device reports is up to the device (Matter "Power Source" cluster): percent remaining, a charge level
(ok / warning / critical) and/or "replacement needed" - all three are understood, the worst one counts.
What was mailed is kept in `w.state`, so a restart or reload does not mail again.
Sensors that have not reported anything 10 minutes after start are listed in the log (they may not report a battery).
"""

import asyncio
from datetime import datetime

from matter_watchdog.notifier import NotificationError
from matter_watchdog.protocol import POWER_SOURCE_CLUSTER
from matter_watchdog.rules import positive

OPTIONS = ("warn_percent", "critical_percent", "remind_days")
PERCENT, CHARGE_LEVEL, REPLACE = 0x000C, 0x000E, 0x000F  # attributes of the Power Source cluster
OK, WARNING, CRITICAL = 0, 1, 2
LABEL = {WARNING: "low", CRITICAL: "critically low"}
MARGIN = 5  # percentage points a battery has to be better than the limit to re-arm
REMIND_CHECK = 6 * 3600
SILENT_AFTER = 600


def _parse(text, default):
    try:
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return default


def setup(w):
    sensors = {}
    for node_id, cfg in w.device_settings("battery_alerts", OPTIONS, kind="sensor"):
        where = f"battery_alerts[{node_id}]"
        warn = positive(cfg.get("warn_percent"), f"{where}.warn_percent")
        critical = positive(cfg.get("critical_percent"), f"{where}.critical_percent")
        if critical > warn or warn >= 100:
            raise ValueError(f"{where}: needs critical_percent <= warn_percent < 100, got {critical} / {warn}.")
        remind = cfg.get("remind_days", 0)
        if not isinstance(remind, (int, float)) or isinstance(remind, bool) or remind < 0:
            raise ValueError(f"{where}.remind_days: days (0 = never), got {remind!r}.")
        sensors[node_id] = {"warn": warn, "critical": critical, "remind": remind * 86400}
    if not sensors:
        return
    lock = asyncio.Lock()  # attribute reports arrive as concurrent tasks: one check at a time

    def severity(info, limits, margin=0):
        found = OK
        percent = info.get("percent")
        if percent is not None:
            if percent <= limits["critical"] + margin:
                found = CRITICAL
            elif percent <= limits["warn"] + margin:
                found = WARNING
        if info.get("level") in (WARNING, CRITICAL):  # the device's own verdict (enum 0 ok, 1 warning, 2 critical)
            found = max(found, info["level"])
        if info.get("replace"):
            found = CRITICAL
        return found

    async def mail(text):
        try:
            await w.notify(text)
        except NotificationError as e:
            w.log.error("Could not send mail: %s", e)

    async def check(node_id, *, remind_only=False):
        limits, key = sensors[node_id], f"battery:{node_id}"
        async with lock:
            info = dict(w.state.get(key) or {})
            notified, now = info.get("notified", OK), w.now()
            worse, better = severity(info, limits), severity(info, limits, MARGIN)
            text = None
            if worse > notified and not remind_only:
                info["notified"], info["mailed_at"] = worse, now.isoformat()
                text = f"matter-watchdog: {w.names[node_id]} (node {node_id}): battery {LABEL[worse]}"
            elif better < notified and not remind_only:
                info["notified"] = better
                w.log.info("%s: battery is fine again.", w.names[node_id])
                if better == OK:
                    info.pop("mailed_at", None)
            elif notified > OK and limits["remind"] and "mailed_at" in info:
                if (now - _parse(info["mailed_at"], now)).total_seconds() >= limits["remind"]:
                    info["mailed_at"] = now.isoformat()
                    text = f"matter-watchdog: reminder - {w.names[node_id]} (node {node_id}): battery {LABEL[notified]}"
            w.state[key] = info
            if text:
                percent = info.get("percent")
                await mail(text + (f" ({percent:g} %)" if percent is not None else "") + " - replace it soon.")

    for node_id in sensors:

        @w.on_attribute(node_id, cluster=POWER_SOURCE_CLUSTER)
        async def reported(update, node_id=node_id):
            field = {PERCENT: "percent", CHARGE_LEVEL: "level", REPLACE: "replace"}.get(update.attribute)
            value = update.value
            if field is None or value is None:
                return
            if field == "percent":  # half-percent units: 0..200
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 200:
                    return
                value = value / 2
            elif field == "level":
                if isinstance(value, bool) or value not in (0, 1, 2):
                    return
            elif not isinstance(value, bool):
                return
            info = dict(w.state.get(f"battery:{node_id}") or {})
            if info.get(field) != value:
                info[field] = value
                w.state[f"battery:{node_id}"] = info
            await check(node_id)

    async def background():
        await w.sleep(SILENT_AFTER)
        if silent := [w.names[n] for n in sensors if not any(k in (w.state.get(f"battery:{n}") or {})
                                                              for k in ("percent", "level", "replace"))]:
            w.log.info("No battery report from: %s (these devices may not report one).", ", ".join(silent))
        while True:
            await w.sleep(REMIND_CHECK)
            for node_id in sensors:
                await check(node_id, remind_only=True)

    @w.on_startup
    def start():
        w.task("battery-background", background())
