"""Thermostats: a time schedule. All options are config (`rule_settings.heating`: a `default` every thermostat
inherits, `per_device.<id>` on top). "Window open -> lower" is in window.py.

    "heating": { "default": { "schedule": [ {"time": "20:00", "temperature_c": 5.0}, {"time": "06:00", "temperature_c": 18, "weekdays": ["mon"]} ],
                              "apply_missed": false },
                 "per_device": { "wohnzimmer_thermostat": { "enabled": false } } }

`apply_missed` (default true): an entry missed while the daemon was down is applied when it is back.
`manual_timeout_minutes` (default 90): this long after a change made by hand (at the dial, in the app) the thermostat
goes to its minimum. Every further change restarts the countdown; a schedule entry that starts meanwhile ends it.
`null`: off, a manual value stays until the next schedule entry. The countdown survives a restart or reload.
`keep_manual_change_hours` (instead of the above, not both): a manual change holds for that long - an override of
priority 20 - and then the schedule's value returns.
The schedule is the arbiter's base value.
"""

from datetime import datetime, timedelta

from matter_watchdog import Schedule, ScheduleRunner, SetupError, anything, flag, positive

OPTIONS = {"schedule": anything, "apply_missed": flag, "keep_manual_change_hours": positive,
           "manual_timeout_minutes": positive}
DEFAULT_TIMEOUT_MINUTES = 90


def setup(w):
    runner = ScheduleRunner(w)
    timeouts = {}  # node -> seconds
    # "or {}": the manual timeout applies even without any rule_settings.heating
    for node, cfg in w.device_settings("heating", OPTIONS, kind="thermostat", section=w.settings.get("heating") or {}):
        heater = w.thermostat(node)
        arbiter = w.arbiter(heater)
        hours = cfg.get("keep_manual_change_hours")
        if hours and cfg.get("manual_timeout_minutes"):
            raise SetupError(f"heating[{node}]: set manual_timeout_minutes or keep_manual_change_hours, not both")
        minutes = cfg.get("manual_timeout_minutes", None if hours else DEFAULT_TIMEOUT_MINUTES)
        if minutes:
            timeouts[node] = minutes * 60
        if hours:
            @w.on_change(heater, fields=("setpoint",), source="external")
            def manual(change, a=arbiter, seconds=hours * 3600):
                if not change.snapshot and change.old is not None:  # not a first report. snapshot=False: afterwards the *schedule's* value returns, not this one
                    a.override("manual", change.new, priority=20, duration=seconds, snapshot=False)

        try:
            schedule = Schedule.parse(cfg.get("schedule"), "temperature_c", convert=float)
        except ValueError as e:
            raise ValueError(f"heating[{node}].schedule{e}") from None
        runner.add(heater, arbiter, schedule, catch_up=cfg.get("apply_missed", True), label=lambda v: f"{v:g} degC",
                   on_apply=lambda n=node: _forget(w, n))

    _manual_timeout(w, timeouts)


def _forget(w, node):
    """Stop the countdown of a thermostat (if one runs)."""
    w.cancel(("manual", node))
    w.state.pop(f"manual:{node}", None)


def _manual_timeout(w, timeouts):
    """`timeouts` (node -> seconds) after a manual change: down to the minimum."""

    async def countdown(node):
        heater, pending = w.thermostat(node), w.state[f"manual:{node}"]
        value, due = pending["value"], datetime.fromisoformat(pending["since"]) + timedelta(seconds=timeouts[node])
        await w.sleep(max(0.0, (due - w.now()).total_seconds()))
        while not w.connected or heater.setpoint is None:  # due right after a restart: wait for the state
            await w.sleep(10)
        arbiter = w.arbiter(heater)

        def has_value(v):
            return v is not None and heater.same(v, value)

        # Is the manual value still there: on the device, or remembered for when a window closes / a mode ends?
        on_device = has_value(heater.setpoint)
        if on_device or (arbiter.overridden and has_value(arbiter.base)):
            w.log.info("%s: manual setpoint %g degC timed out -> minimum.", heater.name, value)
            w.record("manual_timeout", device=heater.name, node=node, value=value)
            arbiter.set_base(heater.minimum)  # written now, or once the overrides have ended
            if on_device and arbiter.overridden and not arbiter.enforced:  # e.g. changed by hand during "away"
                await w.retry(lambda: heater.set_setpoint(heater.minimum))
        w.state.pop(f"manual:{node}", None)

    if timeouts:
        @w.on_change(*[w.thermostat(n) for n in timeouts], fields=("setpoint",), source="external")
        def manual(change):
            heater, node = change.device, change.node_id
            if change.old is None or w.arbiter(heater).enforced:  # a first report / the change is undone anyway
                return
            if heater.sent is not None and heater.same(change.new, heater.sent):
                return  # our own write, reported too late to be recognised as such
            if heater.same(change.new, heater.minimum):
                _forget(w, node)
                return
            w.state[f"manual:{node}"] = {"value": change.new, "since": w.now().isoformat()}
            w.task(("manual", node), countdown(node))

    @w.on_startup
    def resume():  # after a restart or reload
        for node in w.inventory("thermostat"):
            if f"manual:{node}" not in w.state:
                continue
            if node in timeouts:
                w.task(("manual", node), countdown(node))
            else:
                _forget(w, node)  # switched off meanwhile

    def status():
        out = {}
        for node, seconds in timeouts.items():
            if pending := w.state.get(f"manual:{node}"):
                due = datetime.fromisoformat(pending["since"]) + timedelta(seconds=seconds)
                out[f"manual {node}"] = {"name": w.thermostat(node).name, "value": pending["value"],
                                         "minimum_at": due.isoformat(timespec="seconds")}
        return out

    w.report(status)
