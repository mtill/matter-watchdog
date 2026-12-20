"""Sanity checks for the heating - a message when something looks wrong (`rules.settings.heating_watch`).

    "heating_watch": { "default": {
        "stale_minutes": 120,                                    # no temperature report for this long
        "no_rise":     { "demand_percent": 50, "after_minutes": 90, "min_rise": 0.3 },
        "window_open": { "sensors": [13, 14], "after_minutes": 180, "months": [10, 11, 12, 1, 2, 3, 4] },
        "repeat_hours": 12 },                                    # remind at most this often
      "devices": { "22": { "window_open": { "sensors": [13] } }, "23": { "enabled": false } } }

stale: an online thermostat stops reporting its temperature. no_rise: it asked for heat (demand >= `demand_percent`) for
`after_minutes` and the room did not warm up by `min_rise` degC (closed valve, no boiler, wrong mode). window_open: a window
stays open for `after_minutes` during the heating season. Each check is optional: leave it out and it is off.
"""

from matter_watchdog import anything, ids, obj, positive
from matter_watchdog.devices import THERMOSTAT

OPTIONS = {
    "stale_minutes": positive, "repeat_hours": positive,
    "no_rise": obj({"demand_percent": positive, "after_minutes": positive, "min_rise": positive}),
    "window_open": obj({"sensors": ids, "after_minutes": positive, "months": anything}, required=("sensors",)),
}
HEATING_SEASON = (10, 11, 12, 1, 2, 3, 4)
TICK = 60


def setup(w):
    checks = []  # coroutine functions run every TICK seconds
    for node, cfg in w.device_settings("heating_watch", OPTIONS, kind="thermostat"):
        checks += checks_for(w, w.thermostat(node), cfg)

    @w.every(TICK)
    async def tick():
        for check in checks:
            await check()


def checks_for(w, heater, cfg):
    repeat, checks = cfg.get("repeat_hours", 12) * 3600, []

    def alert(topic, text):
        return w.notify(text, key=f"watch:{heater.node}:{topic}", cooldown=repeat)

    if (minutes := cfg.get("stale_minutes")) is not None:
        checks.append(stale(w, heater, minutes, alert))
    if (options := cfg.get("no_rise")) is not None:
        checks.append(no_rise(w, heater, options, alert))
    if (options := cfg.get("window_open")) is not None:
        window_open(w, heater, options, alert)  # event driven: no periodic check
    return checks


def stale(w, heater, minutes, alert):
    """No temperature report from an online thermostat for `minutes`."""
    seen = {"at": w.now(), "online": True}

    @w.on_attribute(heater.node, THERMOSTAT, 0x00)  # every report, also an unchanged one
    def report(attr):
        seen["at"] = w.now()

    @w.on_availability(heater.node)
    def availability(event):
        seen.update(online=event.available, at=w.now())  # a device that is back gets a fresh grace period

    async def check():
        if seen["online"] and (w.now() - seen["at"]).total_seconds() >= minutes * 60:
            await alert("stale", f"{heater.name}: no temperature report for {minutes:g} minutes.")

    return check


def no_rise(w, heater, options, alert):
    """Asking for heat for `after_minutes` without the room warming up by `min_rise`."""
    demand_min, after, min_rise = options.get("demand_percent", 50), options.get("after_minutes", 90) * 60, options.get("min_rise", 0.3)
    watch = {"since": None, "temp": None, "alerted": False}

    async def check():
        demand, temp = heater.demand, heater.temperature
        if demand is None or temp is None or demand < demand_min:
            watch.update(since=None, temp=None, alerted=False)
            return
        now = w.now()
        if watch["since"] is None or temp - watch["temp"] >= min_rise:
            watch.update(since=now, temp=temp, alerted=False)  # started asking, or the room is warming up
        elif (now - watch["since"]).total_seconds() >= after and not watch["alerted"]:
            watch["alerted"] = True
            await alert("no-rise", f"{heater.name}: asking for heat ({demand}%) for {after / 60:g} minutes, "
                                   f"but the room is not getting warmer ({watch['temp']:g} -> {temp:g} degC).")

    return check


def window_open(w, heater, options, alert):
    """A window open for `after_minutes` during the heating season."""
    sensors = [w.sensor(n) for n in options["sensors"]]
    wait, months, key = options.get("after_minutes", 180) * 60, tuple(options.get("months", HEATING_SEASON)), ("open", heater.node)

    async def open_too_long():
        await w.sleep(wait)
        if w.any_open(*sensors) and w.now().month in months:
            await alert("window-open", f"{heater.name}: a window has been open for {wait / 60:g} minutes.")

    @w.on_change(*sensors, fields=("closed",))
    def changed(change):
        if not w.any_open(*sensors):
            w.cancel(key)
        elif not w.is_running(key):
            w.task(key, open_too_long())
