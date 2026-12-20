"""Sound the TCP buzzer when a door / window / grille stays open too long (`rules.settings.buzzer_alarm`).

    "buzzer_alarm": { "default": { "payload": "3,1000,1000", "max_sends": 540, "repeat_seconds": 20 },
                      "devices": { "40": { "timeout": 45 },
                                   "36": { "timeout": 5, "quiet": ["20:00", "06:30"] },
                                   "67": { "extra": [ {"timeout": 600, "months": [11, 12, 1, 2, 3]},
                                                      {"timeout": 300, "hours": ["21:00", "06:00"]} ] } } }

`timeout` (s; none = no plain alarm), `payload`, `max_sends` / `repeat_seconds` (repeats while open), `quiet` (nothing
sounds in this window; a waiting alarm sounds when it ends), `extra` (open longer than `timeout` while `months` / `hours`
match). Closing cancels a sensor's alarms; open + close within CANCEL_WINDOW s cancels *all* ("I'm just airing").
"""

from matter_watchdog import SetupError, anything, positive

OPTIONS = {"timeout": positive, "payload": str, "max_sends": positive, "repeat_seconds": positive, "quiet": anything, "extra": anything}
CANCEL_WINDOW = 2
POLL = 30  # clock checks while waiting for quiet hours / an extra alert's season or time of day


def setup(w):
    sensors = dict(w.device_settings("buzzer_alarm", OPTIONS, kind="sensor"))
    if not sensors:
        return
    if not w.has_buzzer:
        raise SetupError("needs a buzzer in the config")
    for node, cfg in sensors.items():
        if missing := [k for k in ("payload", "max_sends", "repeat_seconds") if k not in cfg]:
            raise SetupError(f"buzzer_alarm[{node}]: missing {', '.join(missing)} (put them in 'default')")
    opened_at, sounding = {}, dict.fromkeys(sensors, 0)  # sounding: buzzer sequences running per sensor
    name = lambda node: w.names.get(node, node)

    async def sound(node):
        cfg = sensors[node]
        sounding[node] += 1
        try:
            for attempt in range(1, int(cfg["max_sends"]) + 1):
                while cfg.get("quiet") and w.between(*cfg["quiet"]):
                    await w.sleep(POLL)  # polled, so DST changes and clock adjustments cannot make it wrong
                if await w.buzz(cfg["payload"]):
                    w.log.info("Buzzer sent for %s (%d/%d).", name(node), attempt, cfg["max_sends"])
                if attempt < cfg["max_sends"]:
                    await w.sleep(cfg["repeat_seconds"])
        finally:
            sounding[node] -= 1

    async def open_too_long(node, timeout):
        await w.sleep(timeout)
        w.log.warning("ALERT: %s has been open for %gs.", name(node), timeout)
        await sound(node)

    def applies(rule):
        return ("months" not in rule or w.now().month in rule["months"]) and ("hours" not in rule or w.between(*rule["hours"]))

    async def extra_alert(node, rule):
        await w.sleep(rule["timeout"])
        while not applies(rule):
            await w.sleep(POLL)  # open long enough, but not the season / time of day yet
        if not sounding[node]:  # alerts due together buzz once
            w.log.warning("EXTRA ALERT: %s is open.", name(node))
            await sound(node)

    def cancel(node):
        w.cancel(("alarm", node))
        for i in range(len(sensors[node].get("extra") or [])):
            w.cancel(("extra", node, i))

    @w.on_open(*[w.sensor(n) for n in sensors])
    def opened(change):
        node = change.node_id
        if not change.snapshot:  # a state re-sync (reload) is not somebody opening it
            opened_at[node] = w.now()
        if (timeout := sensors[node].get("timeout")) is not None:
            w.task(("alarm", node), open_too_long(node, timeout))
        for i, rule in enumerate(sensors[node].get("extra") or []):
            w.task(("extra", node, i), extra_alert(node, rule))

    @w.on_close(*[w.sensor(n) for n in sensors])
    def closed(change):
        node = change.node_id
        cancel(node)
        since = opened_at.pop(node, None)
        if since and not change.snapshot and (w.now() - since).total_seconds() <= CANCEL_WINDOW:
            w.log.info("Open/close within %gs on %s: cancelling all alarms.", CANCEL_WINDOW, name(node))
            for other in sensors:
                cancel(other)
