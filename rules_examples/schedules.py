"""Lights and plugs on a weekly schedule, configured per device (`rules.settings.schedules`).

    "schedules": {
      "lights": { "devices": { "40": { "schedule": [
          { "at": "07:00", "brightness": 80, "kelvin": 4000 },
          { "at": "20:00", "brightness": 40, "rgb": [255, 147, 41] },
          { "at": "23:00", "on": false } ] } } },
      "plugs":  { "default": { "catch_up": false },
                  "devices": { "50": { "schedule": [ { "at": "07:00", "on": true,  "weekdays": ["mon", "tue", "wed", "thu", "fri"] },
                                                     { "at": "22:00", "on": false } ] } } }
    }

An entry has `on` (true/false), and for lights `brightness` (1-100), `kelvin` and `rgb` ([r, g, b]);
`weekdays` and `catch_up` work like in `heating`. Only devices listed under `devices` are scheduled
(`default` supplies what they share). The schedule is the device's *base* value, so a rule that takes the
device over meanwhile (an open window for a plug, say) wins and the schedule's value returns afterwards.
"""

from matter_watchdog.rules import (
    Schedule,
    ScheduleRunner,
    check_keys,
)

OPTIONS = ("schedule", "catch_up")


def _light_entry(value):
    on, brightness, kelvin, rgb = (value.get(k) for k in ("on", "brightness", "kelvin", "rgb"))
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
        value = {**value, "rgb": tuple(rgb)}
    if on is False and len(value) > 1:
        raise ValueError("an entry that switches off carries nothing else")
    return value


def _plug_entry(value):
    if not isinstance(value["on"], bool):
        raise ValueError(f"on: true or false, got {value['on']!r}")
    return value


def _label(value):
    return ", ".join(f"{k}={v}" for k, v in value.items())


def setup(w):
    section = w.settings.get("schedules")
    if section is None:
        w.log.warning("No rules.settings.schedules in the config: this rule does nothing.")
        return
    check_keys(section, ("lights", "plugs"), "schedules")
    runner = ScheduleRunner(w)
    for kind, handle, keys, check in (
        ("light", w.light, ("on", "brightness", "kelvin", "rgb"), _light_entry),
        ("plug", w.plug, ("on",), _plug_entry),
    ):
        part = section.get(f"{kind}s")
        if not part:
            continue
        rule = f"schedules.{kind}s"
        for node_id, cfg in w.device_settings(rule, OPTIONS, kind=kind, listed_only=True, section=part):
            schedule = Schedule.parse_dicts(cfg.get("schedule"), keys=keys, check=check, where=f"{rule}[{node_id}].schedule")
            device = handle(node_id)
            runner.add(device, w.arbiter(device), schedule, catch_up=bool(cfg.get("catch_up", True)), label=_label)
