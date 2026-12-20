"""Switch a plug off while a window is open, back on afterwards (only if it was on before).

`rules.settings.window_plug`, same shape as `heating`, but a plug is only handled when listed under `devices`:

    "window_plug": { "default": { "sensors": [12], "delay": 20 }, "devices": { "50": {}, "51": { "sensors": [13] } } }

`restore_state: false` leaves the plug off after the window closes. It goes through the plug's arbiter, so a schedule
or another rule that also switches it does not fight this one.
"""

from matter_watchdog import flag, ids, positive

OPTIONS = {"sensors": ids, "delay": positive, "settle": positive, "restore_state": flag}


def setup(w):
    for node, cfg in w.device_settings("window_plug", OPTIONS, kind="plug", listed_only=True):
        if "sensors" not in cfg:
            raise ValueError(f"window_plug[{node}].sensors: required")
        arbiter = w.arbiter(w.plug(node))

        def start(a=arbiter, restore=cfg.get("restore_state", True)):
            a.override("window", False, priority=50, enforce=True)
            if not restore:  # "off" becomes the base: the plug stays off after the window closes
                a.set_base(False)

        w.guard(f"plug-{node}", cfg["sensors"], delay=cfg.get("delay", 20), settle=cfg.get("settle", 3),
                on_start=start, on_stop=lambda a=arbiter: a.release("window"))
