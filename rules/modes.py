"""Home / away / vacation / ...: one mode at a time, each a bundle of effects (`rule_settings.modes`).

    "modes": { "active_mode": "home",                                   # see `matter_watchdog mode`
               "calendar": [ {"mode": "vacation", "from": "2026-12-27", "to": "2027-01-03"} ],  # wins over active_mode
               "definitions": { "home": {},
                                "away": { "heating_c": 12, "turn_off": ["esstisch_light"],
                                          "alert_when_opened": ["haustuer_sensor"] } } }

`heating_c`: all thermostats' setpoint: a number, "min", or per thermostat { "default": 16, "<id>": "min" }.
`turn_off`: plugs / lights switched off. `undo_manual_changes`: a hand-made change is put back a few seconds after the device reports it.
`alert_when_opened`: sensors that send a message when they open. `calendar` dates are "2026-12-27" (`to`: that whole
day) or "2026-12-27 18:30"; the first matching period wins.

A mode is an *override* (priority 10) in the device arbiters: below a manual change, a boost and an open window (50). When it
ends, every device returns to what it would be without it. Applied on connect, when it changes and after a reload.
"""

from datetime import datetime, timedelta

from matter_watchdog import SetupError, anything, flag, obj

SOURCE, PRIORITY, TICK = "mode", 10, 30
SCHEMA = {"active_mode": str, "calendar": anything, "definitions": anything}


def _when(text, end=False):
    try:
        moment = datetime.fromisoformat(str(text))
    except ValueError:
        raise SetupError(f'modes.calendar: a date "2026-12-27" or "2026-12-27 18:30", got {text!r}') from None
    return moment + timedelta(days=1) if end and len(str(text).strip()) <= 10 else moment


def setup(w):
    if (cfg := w.settings.get("modes")) is None:
        w.log.warning("modes: no rule_settings.modes - nothing to do.")
        return
    unknown = set(cfg) - set(SCHEMA)
    if unknown:
        raise SetupError(f"modes: unknown option {sorted(unknown)[0]!r}")
    heaters = set(w.inventory("thermostat"))
    mode_schema = obj({"heating_c": anything, "turn_off": w.node_list("plug", "light"),
                       "alert_when_opened": w.node_list("sensor"), "undo_manual_changes": flag})
    modes = {"home": {}}
    for name, raw in (cfg.get("definitions") or {}).items():
        where = f"modes.definitions.{name}"
        try:
            mode = modes[name] = mode_schema(raw)
        except ValueError as e:
            path = "".join(f".{p}" for p in getattr(e, "path", ()))
            raise SetupError(f"{where}{path}: {getattr(e, 'msg', e)}") from None
        heating = mode.get("heating_c")
        for v in heating.values() if isinstance(heating, dict) else [heating]:
            if v not in (None, "min") and (isinstance(v, bool) or not isinstance(v, (int, float))):
                raise SetupError(f'{where}.heating_c: a temperature or "min", got {v!r}')
        if isinstance(heating, dict):  # thermostat names -> node ids
            try:
                mode["heating_c"] = {k if k == "default" else w.node(k, "thermostat"): v for k, v in heating.items()}
            except SetupError as e:
                raise SetupError(f"{where}.heating_c: {e}") from None
    current = cfg.get("active_mode", "home")
    auto = []
    for i, entry in enumerate(cfg.get("calendar") or []):
        if entry.get("mode") not in modes:
            raise SetupError(f"modes.calendar[{i}].mode: {entry.get('mode')!r} is not defined (modes: {', '.join(modes)})")
        start, stop = _when(entry.get("from")), _when(entry.get("to"), end=True)
        if stop <= start:
            raise SetupError(f"modes.calendar[{i}]: 'to' is not after 'from'")
        auto.append((start, stop, entry["mode"]))
    if current not in modes:
        raise SetupError(f"modes.active_mode: {current!r} is not defined (modes: {', '.join(modes)})")

    # every device any mode touches is released when the active mode does not want it
    heated = heaters if any(m.get("heating_c") is not None for m in modes.values()) else set()
    switched = {n for m in modes.values() for n in m.get("turn_off", [])}
    applied = {"mode": None}

    def active():
        now = w.now()
        return next((m for start, stop, m in auto if start <= now < stop), current)

    def apply(name):
        mode, enforce = modes[name], bool(modes[name].get("undo_manual_changes", False))
        for node in sorted(heated):
            heater, spec = w.thermostat(node), mode.get("heating_c")
            value = spec.get(node, spec.get("default")) if isinstance(spec, dict) else spec
            if value is None:
                w.arbiter(heater).release(SOURCE)
            else:
                w.arbiter(heater).override(SOURCE, (lambda h=heater: h.minimum) if value == "min" else float(value),
                                           priority=PRIORITY, enforce=enforce)
        for node in sorted(switched):
            arbiter = w.arbiter(w.plug(node) if node in w.inventory("plug") else w.light(node))
            if node in mode.get("turn_off", []):
                arbiter.override(SOURCE, False, priority=PRIORITY, enforce=enforce)
            else:
                arbiter.release(SOURCE)
        w.log.info("Mode: %s -> %s.", applied["mode"] or "(start)", name)
        applied["mode"] = name

    def refresh():
        if w.connected and (name := active()) != applied["mode"]:
            apply(name)

    w.on_connection(lambda up: up and refresh())

    # shown by `matter_watchdog status`, and what the REST API reads (GET /api/mode)
    w.report(lambda: {"active": active(), "selected": current, "available": list(modes),
                      "calendar": [{"mode": m, "from": start.isoformat(" ", "minutes"), "until": stop.isoformat(" ", "minutes")}
                                   for start, stop, m in auto if stop > w.now()]})

    @w.on_startup
    def start():
        refresh()  # a reload while connected: apply again with the new settings

    w.every(TICK)(refresh)

    alerting = sorted({n for m in modes.values() for n in m.get("alert_when_opened", [])})
    if alerting:
        @w.on_open(*[w.sensor(n) for n in alerting])
        async def opened(change):
            name = active()
            if not change.snapshot and change.node_id in modes[name].get("alert_when_opened", []):
                text = f"matter_watchdog: {w.names[change.node_id]} (node {change.node_id}) was opened - mode {name}."
                w.log.warning("ALERT: %s", text)
                await w.notify(text, key=f"mode-open:{change.node_id}")
