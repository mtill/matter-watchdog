"""Home / away / vacation / ...: one mode at a time, each a bundle of effects (`rules.settings.modes`).

    "modes": { "current": "home",                                       # see `matter_watchdog mode`
               "auto": [ {"mode": "vacation", "from": "2026-12-27", "to": "2027-01-03"} ],   # wins over "current"
               "modes": { "home": {},
                          "away":     { "heating": 12, "off": [55, 57], "alert_on_open": [84, 69] },
                          "vacation": { "heating": "min", "enforce": true, "off": [55, 57], "alert_on_open": [84, 69] } } }

`heating`: all thermostats' setpoint: a number, "min", or per thermostat { "default": 16, "50": "min" }. `off`: plugs / lights
switched off. `enforce`: a hand-made change is put back (every 30 s). `alert_on_open`: sensors that send a message when
they open. `auto` dates are "2026-12-27" (`to`: that whole day) or "2026-12-27 18:30"; the first matching period wins.

A mode is an *override* (priority 10) in the device arbiters: below a manual change, a boost and an open window (50). When it
ends, every device returns to what it would be without it. Applied on connect, when it changes and after a reload.
"""

from datetime import datetime, timedelta

from matter_watchdog import SetupError, anything, flag, ids, obj

SOURCE, PRIORITY, TICK = "mode", 10, 30
MODE = obj({"heating": anything, "off": ids, "alert_on_open": ids, "enforce": flag})
SCHEMA = {"current": str, "auto": anything, "modes": anything}


def _when(text, end=False):
    try:
        moment = datetime.fromisoformat(str(text))
    except ValueError:
        raise SetupError(f'modes.auto: a date "2026-12-27" or "2026-12-27 18:30", got {text!r}') from None
    return moment + timedelta(days=1) if end and len(str(text).strip()) <= 10 else moment


def setup(w):
    if (cfg := w.settings.get("modes")) is None:
        w.log.warning("modes: no rules.settings.modes - nothing to do.")
        return
    unknown = set(cfg) - set(SCHEMA)
    if unknown:
        raise SetupError(f"modes: unknown option {sorted(unknown)[0]!r}")
    modes = {"home": {}}
    for name, mode in (cfg.get("modes") or {}).items():
        try:
            modes[name] = MODE(mode)
        except ValueError as e:
            raise SetupError(f"modes.modes.{name}: {getattr(e, 'msg', e)}") from None
    heaters, switches = set(w.inventory("thermostat")), set(w.inventory("plug")) | set(w.inventory("light"))
    sensors = set(w.inventory("sensor"))
    for name, mode in modes.items():
        for node in mode.get("off") or []:
            if node not in switches:
                raise SetupError(f"modes.modes.{name}.off: node {node} is not a plug or light in the config")
        for node in mode.get("alert_on_open") or []:
            if node not in sensors:
                raise SetupError(f"modes.modes.{name}.alert_on_open: node {node} is not a sensor in the config")
        heating = mode.get("heating")
        for v in heating.values() if isinstance(heating, dict) else [heating]:
            if v not in (None, "min") and (isinstance(v, bool) or not isinstance(v, (int, float))):
                raise SetupError(f'modes.modes.{name}.heating: a temperature or "min", got {v!r}')
    current = cfg.get("current", "home")
    auto = []
    for i, entry in enumerate(cfg.get("auto") or []):
        if entry.get("mode") not in modes:
            raise SetupError(f"modes.auto[{i}].mode: {entry.get('mode')!r} is not defined (modes: {', '.join(modes)})")
        start, stop = _when(entry.get("from")), _when(entry.get("to"), end=True)
        if stop <= start:
            raise SetupError(f"modes.auto[{i}]: 'to' is not after 'from'")
        auto.append((start, stop, entry["mode"]))
    if current not in modes:
        raise SetupError(f"modes.current: {current!r} is not defined (modes: {', '.join(modes)})")

    # every device any mode touches is released when the active mode does not want it
    heated = heaters if any(m.get("heating") is not None for m in modes.values()) else set()
    switched = {n for m in modes.values() for n in m.get("off", [])}
    applied = {"mode": None}

    def active():
        now = w.now()
        return next((m for start, stop, m in auto if start <= now < stop), current)

    def apply(name):
        mode, enforce = modes[name], bool(modes[name].get("enforce", False))
        for node in sorted(heated):
            heater, spec = w.thermostat(node), mode.get("heating")
            value = spec.get(str(node), spec.get("default")) if isinstance(spec, dict) else spec
            if value is None:
                w.arbiter(heater).release(SOURCE)
            else:
                w.arbiter(heater).override(SOURCE, (lambda h=heater: h.minimum) if value == "min" else float(value),
                                           priority=PRIORITY, enforce=enforce)
        for node in sorted(switched):
            arbiter = w.arbiter(w.plug(node) if node in w.inventory("plug") else w.light(node))
            if node in mode.get("off", []):
                arbiter.override(SOURCE, False, priority=PRIORITY, enforce=enforce)
            else:
                arbiter.release(SOURCE)
        w.log.info("Mode: %s -> %s.", applied["mode"] or "(start)", name)
        applied["mode"] = name

    def refresh():
        if w.connected and (name := active()) != applied["mode"]:
            apply(name)

    w.on_connection(lambda up: up and refresh())

    @w.on_startup
    def start():
        refresh()  # a reload while connected: apply again with the new settings

    w.every(TICK)(refresh)

    alerting = sorted({n for m in modes.values() for n in m.get("alert_on_open", [])})
    if alerting:
        @w.on_open(*[w.sensor(n) for n in alerting])
        async def opened(change):
            name = active()
            if not change.snapshot and change.node_id in modes[name].get("alert_on_open", []):
                text = f"matter_watchdog: {w.names[change.node_id]} (node {change.node_id}) was opened - mode {name}."
                w.log.warning("ALERT: %s", text)
                await w.notify(text, key=f"mode-open:{change.node_id}")
