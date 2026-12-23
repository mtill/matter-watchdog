"""Window / door open -> a thermostat goes down, a plug goes off.

`rule_settings.window`: only the thermostats and plugs listed under `devices` are handled:

    "window": { "default": { "open_for_seconds": 20, "restore_when_closed": false },
                "devices": { "bad_unten_thermostat": { "sensors": ["haustuer_sensor"], "lower_to_c": 16 } } }

`sensors`: any of them open for `open_for_seconds`. `lower_to_c` (thermostats only): "min" (default) or a temperature,
which is raised to the lowest the thermostat can do if that is higher (5.0 on a thermostat whose minimum is 5.5 gives 5.5);
a plug is switched off. `closed_for_seconds` (default 3): pause after the last one closed. `restore_when_closed`
(default true): the device returns to what it was (a heating schedule's current value, a plug's earlier state);
false: it stays down / off.
It goes through the device's arbiter (priority 50, enforced), so schedules and modes do not fight it.
"""

from matter_watchdog import SetupError, flag, number, positive, validate

OPTIONS = {"open_for_seconds": positive, "closed_for_seconds": positive, "restore_when_closed": flag}  # and "sensors"
EXTRA = {"thermostat": {"lower_to_c": lambda v: v if v == "min" else number(v)}, "plug": {}}


def setup(w):
    if (section := w.settings.get("window")) is None:
        w.log.warning("No rule_settings.window in the config: this rule does nothing.")
        return
    validate(section, {"default": dict, "devices": dict}, "window")  # a typo here would otherwise go unnoticed
    listed = section.get("devices") or {}
    known = {w.hub.cfg.devices[n].id for kind in EXTRA for n in w.inventory(kind)}
    if unknown := [k for k in listed if k not in known]:
        raise SetupError(f"window.devices: {unknown[0]!r} is not the id of a configured thermostat or plug")

    for kind, extra in EXTRA.items():
        ids = {w.hub.cfg.devices[n].id for n in w.inventory(kind)}
        part = {"default": section.get("default") or {},
                "per_device": {k: v for k, v in listed.items() if k in ids}}
        if kind == "plug":  # a "lower_to_c" in the default is meant for the thermostats
            part["default"] = {k: v for k, v in part["default"].items() if k != "lower_to_c"}
        schema = {**OPTIONS, "sensors": w.node_list("sensor"), **extra}
        for node, cfg in w.device_settings("window", schema, kind=kind, listed_only=True, section=part):
            if not cfg.get("sensors"):
                raise SetupError(f"window[{node}].sensors: required")
            device = getattr(w, kind)(node)
            _watch(w, node, device, cfg)


def _watch(w, node, device, cfg):
    arbiter = w.arbiter(device)
    target = cfg.get("lower_to_c", "min")

    def value():
        if device.kind == "plug":
            return False
        low, high = device.limits  # what this thermostat accepts: the target is clamped, never refused
        return low if target == "min" else min(high, max(low, float(target)))

    def start():
        arbiter.override("window", value if device.kind == "thermostat" else False, priority=50, enforce=True)
        if not cfg.get("restore_when_closed", True):  # the lowered value becomes the base: it stays after the window closes
            arbiter.set_base(value())

    w.guard(str(node), cfg["sensors"], delay=cfg.get("open_for_seconds", 20), settle=cfg.get("closed_for_seconds", 3),
            on_start=start, on_stop=lambda: arbiter.release("window"))
