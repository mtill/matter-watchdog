"""Sanity checks for the heating - a message when something looks wrong (`rules.settings.heating_watch`).

    "heating_watch": {
      "default": {
        "stale_minutes": 120,                                   # no temperature report for this long
        "no_rise":     { "demand_percent": 50, "after_minutes": 90, "min_rise": 0.3 },
        "window_open": { "sensors": [13, 14], "after_minutes": 180, "months": [10, 11, 12, 1, 2, 3, 4] },
        "repeat_hours": 12                                      # remind at most this often
      },
      "devices": { "22": { "window_open": { "sensors": [13] } }, "23": { "enabled": false } }
    }

* stale: an online thermostat stops reporting its temperature (dead battery, lost link that was not noticed).
* no_rise: it has asked for heat (demand >= `demand_percent`) for `after_minutes` and the room did not warm
  up by `min_rise` degC: closed radiator valve, no boiler, wrong mode.
* window_open: a window stays open for `after_minutes` during the heating season (`months`).

Each check is optional (leave it out of the settings and it is off). Messages go out through `w.notify`.
"""


from matter_watchdog.notifier import NotificationError
from matter_watchdog.protocol import THERMOSTAT_CLUSTER
from matter_watchdog.rules import check_keys, node_ids, positive
from matter_watchdog.thermostat import ATTR_LOCAL_TEMPERATURE

OPTIONS = ("stale_minutes", "no_rise", "window_open", "repeat_hours")
NO_RISE = ("demand_percent", "after_minutes", "min_rise")
WINDOW_OPEN = ("sensors", "after_minutes", "months")
HEATING_SEASON = (10, 11, 12, 1, 2, 3, 4)
TICK = 60


def setup(w):
    checks = []  # coroutine functions run every TICK seconds
    for node_id, cfg in w.device_settings("heating_watch", OPTIONS, kind="thermostat"):
        checks += _checks_for(w, node_id, cfg)

    @w.every(TICK)
    async def tick():
        for check in checks:
            await check()


def _checks_for(w, node_id, cfg):
    where = f"heating_watch[{node_id}]"
    heater = w.thermostat(node_id)
    repeat = positive(cfg.get("repeat_hours", 12), f"{where}.repeat_hours") * 3600

    async def alert(topic, text):
        try:
            await w.notify(text, key=f"watch:{node_id}:{topic}", cooldown=repeat)
        except NotificationError as e:
            w.log.error("Could not send message: %s", e)

    checks = []
    if (minutes := cfg.get("stale_minutes")) is not None:
        checks.append(_stale(w, heater, positive(minutes, f"{where}.stale_minutes"), alert))
    if (options := cfg.get("no_rise")) is not None:
        checks.append(_no_rise(w, heater, options, f"{where}.no_rise", alert))
    if (options := cfg.get("window_open")) is not None:
        _window_open(w, heater, options, f"{where}.window_open", alert)  # event driven: no periodic check
    return checks


def _stale(w, heater, minutes, alert):
    """No temperature report from an online thermostat for `minutes`."""
    seen = {"at": w.now(), "online": True}

    @w.on_attribute(heater.node_id, THERMOSTAT_CLUSTER, ATTR_LOCAL_TEMPERATURE)
    def temperature_report(update):
        seen["at"] = w.now()

    @w.on_availability(heater.node_id)
    def availability(event):
        seen["online"] = event.available
        seen["at"] = w.now()  # a device that is back gets a fresh grace period

    async def check():
        if seen["online"] and (w.now() - seen["at"]).total_seconds() >= minutes * 60:
            await alert("stale", f"{heater.name}: no temperature report for {minutes:g} minutes.")

    return check


def _no_rise(w, heater, options, where, alert):
    """Asking for heat for `after_minutes` without the room warming up by `min_rise`."""
    check_keys(options, NO_RISE, where)
    demand_min = positive(options.get("demand_percent", 50), f"{where}.demand_percent")
    after = positive(options.get("after_minutes", 90), f"{where}.after_minutes") * 60
    min_rise = positive(options.get("min_rise", 0.3), f"{where}.min_rise")
    watch = {"since": None, "temp": None, "alerted": False}

    async def check():
        demand, temp = heater.heating_demand, heater.temperature
        if demand is None or temp is None or demand < demand_min:
            watch.update(since=None, temp=None, alerted=False)
            return
        now = w.now()
        if watch["since"] is None or temp - watch["temp"] >= min_rise:
            watch.update(since=now, temp=temp, alerted=False)  # started asking, or the room is warming up
        elif (now - watch["since"]).total_seconds() >= after and not watch["alerted"]:
            watch["alerted"] = True
            await alert(
                "no-rise",
                f"{heater.name}: asking for heat ({demand}%) for {after / 60:g} minutes, "
                f"but the room is not getting warmer ({watch['temp']:g} -> {temp:g} degC).",
            )

    return check


def _window_open(w, heater, options, where, alert):
    """A window open for `after_minutes` during the heating season."""
    check_keys(options, WINDOW_OPEN, where)
    sensors = node_ids(options.get("sensors"), f"{where}.sensors")
    wait = positive(options.get("after_minutes", 180), f"{where}.after_minutes") * 60
    months = tuple(options.get("months", HEATING_SEASON))
    key = ("open", heater.node_id)

    async def open_too_long():
        await w.sleep(wait)
        if w.any_open(*sensors) and w.now().month in months:
            await alert("window-open", f"{heater.name}: a window has been open for {wait / 60:g} minutes.")

    @w.on_sensor(*sensors)
    def window_changed(event):
        if not w.any_open(*sensors):
            w.cancel(key)
        elif not w.is_running(key):
            w.task(key, open_too_long())
