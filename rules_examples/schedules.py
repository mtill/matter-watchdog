"""Lights and plugs on a weekly schedule, per device (`rules.settings.schedules`).

    "schedules": {
      "lights": { "devices": { "40": { "schedule": [ { "at": "07:00", "brightness": 80, "kelvin": 4000 },
                                                     { "at": "20:00", "brightness": 40, "rgb": [255, 147, 41] },
                                                     { "at": "23:00", "on": false } ] } } },
      "plugs":  { "default": { "catch_up": false },
                  "devices": { "50": { "schedule": [ { "at": "07:00", "on": true, "weekdays": ["mon", "tue", "wed", "thu", "fri"] },
                                                     { "at": "22:00", "on": false } ] } } } }

An entry has `on`, and for lights `brightness` (1-100), `kelvin` or `rgb` ([r, g, b]); `weekdays` and `catch_up` work like in
`heating`. Only devices listed under `devices` are scheduled. The schedule is the device's *base* value, so a rule that takes the
device over meanwhile (an open window for a plug) wins, and the schedule's value returns afterwards.
"""

from matter_watchdog import Schedule, ScheduleRunner, SetupError, anything, flag
from matter_watchdog.config import check_keys

OPTIONS = {"schedule": anything, "catch_up": flag}


def light_entry(v):
    on, brightness, kelvin, rgb = (v.get(k) for k in ("on", "brightness", "kelvin", "rgb"))
    if on is not None and not isinstance(on, bool):
        raise ValueError(f"on: true or false, got {on!r}")
    if brightness is not None and (isinstance(brightness, bool) or not isinstance(brightness, (int, float)) or not 1 <= brightness <= 100):
        raise ValueError(f"brightness: 1-100, got {brightness!r}")
    if kelvin is not None and (isinstance(kelvin, bool) or not isinstance(kelvin, (int, float)) or kelvin <= 0):
        raise ValueError(f"kelvin: a positive number, got {kelvin!r}")
    if rgb is not None:
        if not (isinstance(rgb, list) and len(rgb) == 3 and all(isinstance(c, int) and 0 <= c <= 255 for c in rgb)):
            raise ValueError(f"rgb: [r, g, b] with 0-255, got {rgb!r}")
        if kelvin is not None:
            raise ValueError("give kelvin or rgb, not both")
        v = {**v, "rgb": tuple(rgb)}
    if on is False and len(v) > 1:
        raise ValueError("an entry that switches off carries nothing else")
    return v


def plug_entry(v):
    if not isinstance(v, bool):  # a plug's value is just on / off
        raise ValueError(f"on: true or false, got {v!r}")
    return v


def setup(w):
    if (section := w.settings.get("schedules")) is None:
        w.log.warning("No rules.settings.schedules in the config: this rule does nothing.")
        return
    check_keys(section, ("lights", "plugs"), "schedules")
    runner = ScheduleRunner(w)
    for kind, handle, keys, check in (("light", w.light, ("on", "brightness", "kelvin", "rgb"), light_entry),
                                      ("plug", w.plug, ("on",), plug_entry)):
        if not (part := section.get(f"{kind}s")):
            continue
        rule = f"schedules.{kind}s"
        for node, cfg in w.device_settings(rule, OPTIONS, kind=kind, listed_only=True, section=part):
            try:
                schedule = Schedule.parse(cfg.get("schedule"), *keys, convert=check)
            except ValueError as e:
                raise SetupError(f"{rule}[{node}].schedule{e}") from None
            device = handle(node)
            runner.add(device, w.arbiter(device), schedule, catch_up=cfg.get("catch_up", True),
                       label=lambda v: ", ".join(f"{k}={x}" for k, x in v.items()) if isinstance(v, dict) else ("on" if v else "off"))
