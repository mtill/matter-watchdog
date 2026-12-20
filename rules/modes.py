"""Home / away / vacation / ... : one mode at a time, each one a bundle of effects.

Everything is configuration (`rules.settings.modes`):

    "modes": {
      "current": "home",                                           # the mode that is active (see set_mode.py)
      "auto": [ { "mode": "vacation", "from": "2026-12-27", "to": "2027-01-03" } ],   # wins over "current" in that period
      "modes": {
        "home": {},
        "away":     { "heating": 12,  "off": [55, 57], "alert_on_open": [84, 69] },
        "vacation": { "heating": "min", "enforce": true, "off": [55, 57], "alert_on_open": [84, 69, 67, 68, 70, 83] }
      }
    }

Mode names are free ("night", "guests", ...); `home` always exists (and does nothing unless you define it).
`auto`: `from` / `to` are dates ("2026-12-27", `to` = that whole day) or "2026-12-27 18:30"; the first period that
contains the current time wins.

What a mode can do:
  heating        the setpoint of all thermostats: a number, "min" (the thermostat's minimum), or per thermostat
                 { "default": 16, "50": "min" }.
  off            plugs / lights that are switched off while the mode is active.
  enforce        true: a value changed by hand is put back (every 30 s); false (default): written once.
  alert_on_open  contact sensors that send a mail when they open while the mode is active (entry doors ...).

A mode is an *override* in the device arbiters, below a manual change (20), a boost (30) and an open window (50):
an open window still lowers the heating, and when the mode ends every device returns to what it would be without
it - the schedule's value, or what it had when the mode began. The schedule keeps running underneath.
The mode is applied when the daemon connects, when it changes (reload after editing `current`, or `auto` kicks in)
and re-applied after a reload.
"""

from datetime import datetime, timedelta

from matter_watchdog.notifier import NotificationError
from matter_watchdog.rules import check_keys

SETTINGS = ("current", "auto", "modes")
MODE_OPTIONS = ("heating", "off", "alert_on_open", "enforce")
SOURCE = "mode"
PRIORITY = 10  # above the schedule, below manual (20), boost (30), window (50)
TICK = 30  # how often `auto` is checked


def _when(text, where, *, end=False):
    try:
        moment = datetime.fromisoformat(str(text))
    except ValueError:
        raise ValueError(f'{where}: a date "2026-12-27" or "2026-12-27 18:30", got {text!r}.') from None
    if end and len(str(text).strip()) <= 10:  # a bare date: the whole day
        moment += timedelta(days=1)
    return moment


def setup(w):
    cfg = w.settings.get("modes")
    if not cfg:
        w.log.warning("modes: no rules.settings.modes - nothing to do.")
        return
    check_keys(cfg, SETTINGS, "modes")
    definitions = {"home": {}, **(cfg.get("modes") or {})}
    thermostats, plugs, lights = (set(w.inventory(k)) for k in ("thermostat", "plug", "light"))
    sensors = set(w.inventory("sensor"))
    for name, mode in definitions.items():
        where = f"modes.modes.{name}"
        check_keys(mode, MODE_OPTIONS, where)
        heating = mode.get("heating")
        if isinstance(heating, dict):
            for key in heating:
                if key != "default" and not (key.isdigit() and int(key) in thermostats):
                    raise ValueError(f'{where}.heating: "default" or a thermostat node id, got {key!r}.')
        for value in heating.values() if isinstance(heating, dict) else [heating]:
            if value is not None and value != "min" and (isinstance(value, bool) or not isinstance(value, (int, float))):
                raise ValueError(f'{where}.heating: a temperature or "min", got {value!r}.')
        for node_id in mode.get("off", []):
            if node_id not in plugs | lights:
                raise ValueError(f"{where}.off: node {node_id} is not a plug or light in the inventory.")
        for node_id in mode.get("alert_on_open", []):
            if node_id not in sensors:
                raise ValueError(f"{where}.alert_on_open: node {node_id} is not a sensor in the inventory.")
        if not isinstance(mode.get("enforce", False), bool):
            raise ValueError(f"{where}.enforce: true or false.")
    current = cfg.get("current", "home")
    if current not in definitions:
        raise ValueError(f"modes.current: {current!r} is not defined (modes: {', '.join(definitions)}).")
    auto = []
    for i, entry in enumerate(cfg.get("auto") or []):
        where = f"modes.auto[{i}]"
        check_keys(entry, ("mode", "from", "to"), where)
        if entry.get("mode") not in definitions:
            raise ValueError(f"{where}.mode: {entry.get('mode')!r} is not defined (modes: {', '.join(definitions)}).")
        start, stop = _when(entry.get("from"), f"{where}.from"), _when(entry.get("to"), f"{where}.to", end=True)
        if stop <= start:
            raise ValueError(f"{where}: 'to' is not after 'from'.")
        auto.append((start, stop, entry["mode"]))

    # the devices any mode touches: all of them are released when the active mode does not want them
    heated = thermostats if any(m.get("heating") is not None for m in definitions.values()) else set()
    switched = {n for m in definitions.values() for n in m.get("off", [])}
    alert_sensors = sorted({n for m in definitions.values() for n in m.get("alert_on_open", [])})
    applied = {"mode": None}

    def active():
        now = w.now()
        return next((mode for start, stop, mode in auto if start <= now < stop), current)

    def target(spec, node_id, heater):
        value = spec.get(str(node_id), spec.get("default")) if isinstance(spec, dict) else spec
        if value is None:
            return None
        return (lambda: heater.minimum) if value == "min" else float(value)

    def apply(name):
        mode, enforce = definitions[name], bool(definitions[name].get("enforce", False))
        for node_id in sorted(heated):
            heater = w.thermostat(node_id)
            arbiter = w.arbiter(heater)
            value = target(mode.get("heating"), node_id, heater)
            if value is None:
                arbiter.release(SOURCE)
            else:
                arbiter.override(SOURCE, value, priority=PRIORITY, enforce=enforce)
        for node_id in sorted(switched):
            device = w.plug(node_id) if node_id in plugs else w.light(node_id)
            arbiter = w.arbiter(device)
            if node_id in mode.get("off", []):
                arbiter.override(SOURCE, False, priority=PRIORITY, enforce=enforce)
            else:
                arbiter.release(SOURCE)
        w.log.info("Mode: %s -> %s.", applied["mode"] or "(start)", name)
        applied["mode"] = name

    def refresh():
        if w.connected and (name := active()) != applied["mode"]:
            apply(name)

    @w.on_connection
    def connection(connected):
        if connected:
            refresh()

    async def ticker():
        while True:
            await w.sleep(TICK)
            refresh()

    @w.on_startup
    def start():
        refresh()  # a reload while connected: apply again with the new settings
        w.task("modes-ticker", ticker())

    if alert_sensors:

        @w.on_open(*alert_sensors)
        async def opened(event):
            name = active()
            if event.snapshot or event.node_id not in definitions[name].get("alert_on_open", []):
                return
            text = f"matter-watchdog: {w.names[event.node_id]} (node {event.node_id}) was opened - mode {name}."
            w.log.warning("ALERT: %s", text)
            try:
                await w.notify(text, key=f"mode-open:{event.node_id}")
            except NotificationError as e:
                w.log.error("Could not send mail: %s", e)
