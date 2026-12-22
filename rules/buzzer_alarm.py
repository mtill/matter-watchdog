"""Sound the TCP buzzer when a door / window / grille stays open too long (`rules.settings.buzzer_alarm`).

    "buzzer_alarm": { "default": { "alarms": [ {"after": 600, "months": [11, 12, 1, 2, 3]},
                                               {"after": 300, "hours": ["21:00", "06:00"]} ],
                                   "payload": "3,1000,1000", "max_sends": 540, "repeat_seconds": 20 },
                      "devices": { "40": { "alarms": [ {"after": 45} ] },
                                   "36": { "alarms": [ {"after": 5} ], "quiet": ["20:00", "06:30"] },
                                   "69": { "alarms": [] } } }

`alarms`: each sounds once the sensor has been open for `after` s, and - if given - only in these `months` / between
these `hours` (open long enough earlier: it sounds when they begin). A sensor's own list replaces the default one;
[] is silent. Alarms due together buzz once. `payload`, `max_sends` / `repeat_seconds` (repeats while open), `quiet`
(nothing sounds in this window; a waiting alarm sounds when it ends). Closing cancels a sensor's alarms; open + close
within CANCEL_WINDOW s cancels *all* ("I'm just airing").
"""

from matter_watchdog import SetupError, anything, obj, positive
from matter_watchdog.schedule import parse_time


def _months(v):
    if not isinstance(v, list) or not v or not all(type(m) is int and 1 <= m <= 12 for m in v):
        raise ValueError(f"a non-empty list of months 1-12, got {v!r}")
    return v


def _hours(v):
    if not isinstance(v, list) or len(v) != 2:
        raise ValueError(f'["HH:MM", "HH:MM"], got {v!r}')
    for text in v:
        parse_time(text)
    return v


ALARM = obj({"after": positive, "months": _months, "hours": _hours}, required=("after",))


def _alarms(v):
    if not isinstance(v, list):
        raise ValueError(f"a list of alarms, got {v!r}")
    return [ALARM(a) for a in v]


OPTIONS = {"alarms": _alarms, "payload": str, "max_sends": positive, "repeat_seconds": positive, "quiet": anything}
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

    def applies(alarm):
        return (("months" not in alarm or w.now().month in alarm["months"])
                and ("hours" not in alarm or w.between(*alarm["hours"])))

    async def watch(node, alarm):
        await w.sleep(alarm["after"])
        while not applies(alarm):
            await w.sleep(POLL)  # open long enough, but not the season / time of day yet
        if not sounding[node]:  # alarms due together buzz once
            w.log.warning("ALERT: %s is open (alarm after %gs).", name(node), alarm["after"])
            await sound(node)

    def cancel(node):
        for i in range(len(sensors[node].get("alarms") or [])):
            w.cancel(("alarm", node, i))

    @w.on_open(*[w.sensor(n) for n in sensors])
    def opened(change):
        node = change.node_id
        if not change.snapshot:  # a state re-sync (reload) is not somebody opening it
            opened_at[node] = w.now()
        for i, alarm in enumerate(sensors[node].get("alarms") or []):
            w.task(("alarm", node, i), watch(node, alarm))

    @w.on_close(*[w.sensor(n) for n in sensors])
    def closed(change):
        node = change.node_id
        cancel(node)
        since = opened_at.pop(node, None)
        if since and not change.snapshot and (w.now() - since).total_seconds() <= CANCEL_WINDOW:
            w.log.info("Open/close within %gs on %s: cancelling all alarms.", CANCEL_WINDOW, name(node))
            for other in sensors:
                cancel(other)
