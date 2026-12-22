"""Thermostats: a time schedule. All options are config (`rules.settings.heating`: a `default` every thermostat
inherits, `devices.<node>` on top). "Window open -> lower" is in window.py.

    "heating": { "default": { "schedule": [ {"at": "20:00", "setpoint": 5.5}, {"at": "06:00", "setpoint": 18, "weekdays": ["mon"]} ],
                              "catch_up": false },
                 "devices": { "22": { "enabled": false } } }

`catch_up` (default true): an entry missed while the daemon was down is applied when it is back.
`manual_hold` (hours): a change made by hand (at the dial, in the app) holds for that long - an override of priority 20 -
and then the schedule's value returns. Without it a manual value stays until the next schedule entry.
The schedule is the arbiter's base value.
"""

from matter_watchdog import Schedule, ScheduleRunner, anything, flag, positive

OPTIONS = {"schedule": anything, "catch_up": flag, "manual_hold": positive}


def setup(w):
    runner = ScheduleRunner(w)
    for node, cfg in w.device_settings("heating", OPTIONS, kind="thermostat"):
        heater = w.thermostat(node)
        arbiter = w.arbiter(heater)
        if hours := cfg.get("manual_hold"):
            @w.on_change(heater, fields=("setpoint",), source="external")
            def manual(change, a=arbiter, seconds=hours * 3600):
                if not change.snapshot and change.old is not None:  # not a first report. snapshot=False: afterwards the *schedule's* value returns, not this one
                    a.override("manual", change.new, priority=20, duration=seconds, snapshot=False)

        try:
            schedule = Schedule.parse(cfg.get("schedule"), "setpoint", convert=float)
        except ValueError as e:
            raise ValueError(f"heating[{node}].schedule{e}") from None
        runner.add(heater, arbiter, schedule, catch_up=cfg.get("catch_up", True), label=lambda v: f"{v:g} degC")
