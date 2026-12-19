"""Thermostats: a time schedule and "window open -> lower it to the minimum", per device with a default.

Everything is configuration (`rules.settings.heating` in the JSON), nothing is edited here:

    "heating": {
      "default": {                                       # every thermostat in the inventory gets this ...
        "schedule": [ { "at": "20:00", "setpoint": 5.5 },
                      { "at": "06:00", "setpoint": 18, "weekdays": ["mon", "tue", "wed", "thu", "fri"] } ],
        "catch_up": false,
        "window":   { "sensors": [13, 14], "delay": 20, "restore_setpoint": false }
      },
      "devices": {                                       # ... unless overridden (dicts merge, lists replace)
        "21": { "window": { "sensors": [12, 14] } },
        "22": { "schedule": [ { "at": "22:00", "setpoint": 16 } ], "window": null },
        "23": { "enabled": false }
      }
    }

`schedule` entries: `at`, `setpoint`, optional `weekdays`. `catch_up` (default true): an entry missed while the
daemon was down is applied when it is back; false: only entries that start while it runs.
`window`: after `delay` seconds (20) open the thermostat goes to its minimum (or to `setpoint`, a number). `restore_setpoint` (default true):
when it closes, put back the schedule's current value; false: the lowered value stays until the next entry.
A value set by hand stays until the next schedule entry.

The schedule is the thermostat's *base* value, an open window an enforced *override* (see the README on arbiters).
"""

from matter_watchdog.rules import Schedule, ScheduleRunner, node_ids, positive

OPTIONS = ("schedule", "window", "catch_up")


def setup(w):
    runner = ScheduleRunner(w)
    for node_id, cfg in w.device_settings("heating", OPTIONS, kind="thermostat"):
        where = f"heating[{node_id}]"
        heater = w.thermostat(node_id)
        arbiter = w.arbiter(heater)
        if window := cfg.get("window"):
            _window(w, heater, arbiter, window, f"{where}.window")
        schedule = Schedule.parse(cfg.get("schedule"), value_key="setpoint", convert=float, where=f"{where}.schedule")
        runner.add(heater, arbiter, schedule, catch_up=bool(cfg.get("catch_up", True)), label=lambda v: f"{v:g} degC")


def _window(w, heater, arbiter, window, where):
    unknown = set(window) - {"sensors", "delay", "setpoint", "restore_setpoint"}
    if unknown:
        raise ValueError(f"{where}: unknown option {sorted(unknown)[0]!r} (allowed: sensors, delay, setpoint, restore_setpoint).")
    sensors = node_ids(window.get("sensors"), f"{where}.sensors")
    restore = window.get("restore_setpoint", True)
    if not isinstance(restore, bool):
        raise ValueError(f"{where}.restore_setpoint: true or false, got {restore!r}.")

    target = window.get("setpoint", "min")
    if target == "min":
        value = lambda: heater.minimum  # noqa: E731
    else:
        try:
            value = float(target)
        except (TypeError, ValueError):
            raise ValueError(f'{where}.setpoint: "min" or a temperature, got {target!r}.') from None

    def start():
        arbiter.override("window", value, priority=50, enforce=True)
        if not restore:  # the lowered value becomes the base: it stays after the window closes
            arbiter.set_base(value() if callable(value) else value)

    w.guard(
        f"window-{heater.node_id}",
        sensors,
        delay=positive(window.get("delay", 20), f"{where}.delay"),
        on_start=start,
        on_stop=lambda: arbiter.release("window"),
    )
