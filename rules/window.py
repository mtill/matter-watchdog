"""Window / door open -> a thermostat goes down, a plug goes off.

`rules.settings.window`: only the thermostats and plugs listed under `devices` are handled:

    "window": { "default": { "delay": 20, "restore": false },
                "devices": { "21": { "sensors": [14, 15] }, "22": { "sensors": [14], "setpoint": 16 },
                             "50": { "sensors": [13] } } }

`sensors`: any of them open for `delay` s. `setpoint` (thermostats only): "min" (default) or a temperature; a plug is
switched off. `settle` (s, default 3): pause after the last one closed. `restore` (default true): when it closes, the
device returns to what it was (a heating schedule's current value, a plug's earlier state); false: it stays down / off.
It goes through the device's arbiter (priority 50, enforced), so schedules and modes do not fight it.
"""

from matter_watchdog import SetupError, flag, ids, number, positive, validate

OPTIONS = {"sensors": ids, "delay": positive, "settle": positive, "restore": flag}
EXTRA = {"thermostat": {"setpoint": lambda v: v if v == "min" else number(v)}, "plug": {}}


def setup(w):
    if (section := w.settings.get("window")) is None:
        w.log.warning("No rules.settings.window in the config: this rule does nothing.")
        return
    validate(section, {"default": dict, "devices": dict}, "window")  # a typo here would otherwise go unnoticed
    listed = section.get("devices") or {}
    known = {str(n) for kind in EXTRA for n in w.inventory(kind)}
    if unknown := [k for k in listed if k not in known]:
        raise SetupError(f"window.devices: {unknown[0]!r} is not the node id of a configured thermostat or plug")

    for kind, extra in EXTRA.items():
        nodes = {str(n) for n in w.inventory(kind)}
        part = {"default": section.get("default") or {},
                "devices": {k: v for k, v in listed.items() if k in nodes}}
        if kind == "plug":  # a "setpoint" in the default is meant for the thermostats
            part["default"] = {k: v for k, v in part["default"].items() if k != "setpoint"}
        for node, cfg in w.device_settings("window", {**OPTIONS, **extra}, kind=kind, listed_only=True, section=part):
            if not cfg.get("sensors"):
                raise SetupError(f"window[{node}].sensors: required")
            device = getattr(w, kind)(node)
            _watch(w, node, device, cfg)


def _watch(w, node, device, cfg):
    arbiter = w.arbiter(device)
    target = cfg.get("setpoint", "min")

    def value():
        if device.kind == "plug":
            return False
        return device.minimum if target == "min" else float(target)

    def start():
        arbiter.override("window", value if device.kind == "thermostat" else False, priority=50, enforce=True)
        if not cfg.get("restore", True):  # the lowered value becomes the base: it stays after the window closes
            arbiter.set_base(value())

    w.guard(str(node), cfg["sensors"], delay=cfg.get("delay", 20), settle=cfg.get("settle", 3),
            on_start=start, on_stop=lambda: arbiter.release("window"))
