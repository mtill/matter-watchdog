"""Thermostats: a time schedule. All options are config (`rule_settings.heating`: a `default` every thermostat
inherits, `per_device.<id>` on top). "Window open -> lower" is in window.py.

    "heating": { "default": { "schedule": [ {"time": "20:00", "temperature_c": 5.0}, {"time": "06:00", "temperature_c": 18, "weekdays": ["mon"]} ],
                              "apply_missed": false },
                 "per_device": { "wohnzimmer_thermostat": { "enabled": false } } }

`apply_missed` (default true): an entry missed while the daemon was down is applied when it is back.
`keep_manual_change_hours`: a change made by hand (at the dial, in the app) holds for that long - an override of priority 20 -
and then the schedule's value returns. Without it a manual value stays until the next schedule entry.
The schedule is the arbiter's base value.
"""

from matter_watchdog import Schedule, ScheduleRunner, anything, flag, positive

OPTIONS = {"schedule": anything, "apply_missed": flag, "keep_manual_change_hours": positive}


def setup(w):
    runner = ScheduleRunner(w)
    for node, cfg in w.device_settings("heating", OPTIONS, kind="thermostat"):
        heater = w.thermostat(node)
        arbiter = w.arbiter(heater)
        if hours := cfg.get("keep_manual_change_hours"):
            @w.on_change(heater, fields=("setpoint",), source="external")
            def manual(change, a=arbiter, seconds=hours * 3600):
                if not change.snapshot and change.old is not None:  # not a first report. snapshot=False: afterwards the *schedule's* value returns, not this one
                    a.override("manual", change.new, priority=20, duration=seconds, snapshot=False)

        try:
            schedule = Schedule.parse(cfg.get("schedule"), "temperature_c", convert=float)
        except ValueError as e:
            raise ValueError(f"heating[{node}].schedule{e}") from None
        runner.add(heater, arbiter, schedule, catch_up=cfg.get("apply_missed", True), label=lambda v: f"{v:g} degC")
