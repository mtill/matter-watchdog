"""Sound the TCP buzzer when a door / window / grille stays open too long.

Configured per sensor in `rules.settings.buzzer_alarm` (a `default` every sensor in the inventory inherits plus
`devices.<node_id>` overrides; lists replace, `null` switches an option off):

    "buzzer_alarm": {
      "default": { "payload": "3,1000,1000", "max_sends": 540, "repeat_seconds": 20 },
      "devices": {
        "40": { "timeout": 45 },                                   # open longer than 45 s -> buzzer
        "36": { "timeout": 5, "payload": "3,100,100", "quiet": ["20:00", "06:30"] },
        "67": { "extra": [ { "timeout": 600, "months": [11, 12, 1, 2, 3] },
                           { "timeout": 300, "hours": ["21:00", "06:00"] } ] }
      }
    }

`timeout` (seconds, none = no plain alarm), `payload` (ASCII), `max_sends` / `repeat_seconds` (how often it is
repeated while open), `quiet` (nothing sounds in this window; a waiting alarm sounds when it ends), `extra`
(open longer than `timeout` while the `months` / `hours` match).

Closing a sensor cancels its alarms; open + close within CANCEL_WINDOW seconds cancels *all* alarms (the "I'm
just airing" gesture). Every sensor in the inventory takes part.
"""

from matter_watchdog.notifier import NotificationError
from matter_watchdog.rules import check_keys

OPTIONS = ("timeout", "payload", "max_sends", "repeat_seconds", "quiet", "extra")
CANCEL_WINDOW = 2
POLL = 30  # clock checks while waiting for quiet hours / an extra alert's season or time of day


def setup(w):
    sensors = dict(w.device_settings("buzzer_alarm", OPTIONS, kind="sensor"))
    for node_id, cfg in sensors.items():
        if missing := [k for k in ("payload", "max_sends", "repeat_seconds") if k not in cfg]:
            raise ValueError(f"buzzer_alarm[{node_id}]: missing {', '.join(missing)} (put them in 'default').")
        for rule in cfg.get("extra") or []:
            check_keys(rule, ("timeout", "months", "hours"), f"buzzer_alarm[{node_id}].extra")
    if not sensors:
        return
    opened_at, sounding = {}, dict.fromkeys(sensors, 0)  # sounding: buzzer sequences running per sensor

    async def sound(node_id):
        cfg, name = sensors[node_id], w.names.get(node_id, node_id)
        sounding[node_id] += 1
        try:
            for attempt in range(1, cfg["max_sends"] + 1):
                while cfg.get("quiet") and w.between(*cfg["quiet"]):
                    await w.sleep(POLL)  # polled, so DST changes and clock adjustments cannot make it wrong
                try:
                    await w.buzz(cfg["payload"])
                    w.log.info("Buzzer sent for %s (%d/%d).", name, attempt, cfg["max_sends"])
                except NotificationError as e:
                    w.log.error("Buzzer failed for %s (%d/%d): %s", name, attempt, cfg["max_sends"], e)
                if attempt < cfg["max_sends"]:
                    await w.sleep(cfg["repeat_seconds"])
        finally:
            sounding[node_id] -= 1

    async def open_too_long(node_id, timeout):
        await w.sleep(timeout)
        w.log.warning("ALERT: %s has been open for %gs.", w.names.get(node_id, node_id), timeout)
        await sound(node_id)

    def applies(rule):
        return ("months" not in rule or w.now().month in rule["months"]) and (
            "hours" not in rule or w.between(*rule["hours"])
        )

    async def extra_alert(node_id, rule):
        await w.sleep(rule["timeout"])
        while not applies(rule):
            await w.sleep(POLL)  # open long enough, but not the season / time of day yet
        if not sounding[node_id]:  # alerts due together buzz once; not while it is already buzzing
            w.log.warning("EXTRA ALERT: %s is open.", w.names.get(node_id, node_id))
            await sound(node_id)

    def cancel(node_id):
        w.cancel(("alarm", node_id))
        for i in range(len(sensors[node_id].get("extra") or [])):
            w.cancel(("extra", node_id, i))

    @w.on_open(*sensors)
    def opened(event):
        if not event.snapshot:  # a state re-sync (reload) is not somebody opening it
            opened_at[event.node_id] = w.now()
        cfg = sensors[event.node_id]
        if cfg.get("timeout") is not None:
            w.task(("alarm", event.node_id), open_too_long(event.node_id, cfg["timeout"]))
        for i, rule in enumerate(cfg.get("extra") or []):
            w.task(("extra", event.node_id, i), extra_alert(event.node_id, rule))

    @w.on_close(*sensors)
    def closed(event):
        cancel(event.node_id)
        since = opened_at.pop(event.node_id, None)
        if since and (w.now() - since).total_seconds() <= CANCEL_WINDOW and not event.snapshot:  # not a re-sync
            w.log.info("Open/close within %gs on %s: cancelling all alarms.", CANCEL_WINDOW, event.node_id)
            for node_id in sensors:
                cancel(node_id)
