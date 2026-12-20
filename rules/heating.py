"""Thermostats: a time schedule, and "window open -> lower to the minimum". All options are config
(`rules.settings.heating`: a `default` every thermostat inherits, `devices.<node>` on top):

    "heating": { "default": { "schedule": [ {"at": "20:00", "setpoint": 5.5}, {"at": "06:00", "setpoint": 18, "weekdays": ["mon"]} ],
                              "catch_up": false,
                              "window": { "sensors": [13, 14], "delay": 20, "restore_setpoint": false } },
                 "devices": { "22": { "window": null } } }

`catch_up` (default true): an entry missed while the daemon was down is applied when it is back.
`window`: open for `delay` s -> the thermostat goes to `setpoint` ("min" by default). `restore_setpoint` (default true):
when it closes, the schedule's current value returns; false: the lowered value stays until the next entry.
`manual_hold` (hours): a change made by hand (at the dial, in the app) holds for that long - an override of priority 20 -
and then the schedule's value returns. Without it a manual value stays until the next schedule entry.
The schedule is the arbiter's base value, an open window an enforced override.
"""

from matter_watchdog import Schedule, ScheduleRunner, anything, flag, ids, number, obj, positive

WINDOW = obj({"sensors": ids, "delay": positive, "setpoint": lambda v: v if v == "min" else number(v), "restore_setpoint": flag},
             required=("sensors",))
OPTIONS = {"schedule": anything, "catch_up": flag, "window": WINDOW, "manual_hold": positive}


def setup(w):
    runner = ScheduleRunner(w)
    for node, cfg in w.device_settings("heating", OPTIONS, kind="thermostat"):
        heater = w.thermostat(node)
        arbiter = w.arbiter(heater)
        if window := cfg.get("window"):
            target = window.get("setpoint", "min")
            value = (lambda h=heater: h.minimum) if target == "min" else float(target)
            restore = window.get("restore_setpoint", True)

            def start(a=arbiter, value=value, restore=restore):
                a.override("window", value, priority=50, enforce=True)
                if not restore:  # the lowered value becomes the base: it stays after the window closes
                    a.set_base(value() if callable(value) else value)

            w.guard(f"window-{node}", window["sensors"], delay=window.get("delay", 20),
                    on_start=start, on_stop=lambda a=arbiter: a.release("window"))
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
