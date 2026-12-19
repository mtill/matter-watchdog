"""Switch a plug off while a window is open, back on afterwards (only if it was on before).

Configuration (`rules.settings.window_plug`), same shape as `heating`: a `default` and per-plug `devices`.
Unlike thermostats a plug is only handled when it is listed under `devices` (most plugs have nothing to
do with windows); the `default` supplies what the listed plugs share.

    "window_plug": {
      "default": { "sensors": [12], "delay": 20 },
      "devices": { "50": {}, "51": { "sensors": [13] } }
    }

`restore_state: false` leaves the plug off after the window closes (default true: back on if it was on).

The plug goes through its arbiter, so a schedule or another rule that also switches it does not fight
this one: the window wins while it is open, afterwards the plug returns to what it was.
"""

from matter_watchdog.rules import node_ids, positive

OPTIONS = ("sensors", "delay", "settle", "restore_state")
PRIORITY = 50


def setup(w):
    for node_id, cfg in w.device_settings("window_plug", OPTIONS, kind="plug", listed_only=True):
        where = f"window_plug[{node_id}]"
        sensors = node_ids(cfg.get("sensors"), f"{where}.sensors")
        arbiter = w.arbiter(w.plug(node_id))
        restore = cfg.get("restore_state", True)
        if not isinstance(restore, bool):
            raise ValueError(f"{where}.restore_state: true or false, got {restore!r}.")

        def start(a=arbiter, restore=restore):
            a.override("window", False, priority=PRIORITY, enforce=True)
            if not restore:  # "off" becomes the base: the plug stays off after the window closes
                a.set_base(False)

        w.guard(
            f"plug-{node_id}",
            sensors,
            delay=positive(cfg.get("delay", 20), f"{where}.delay"),
            settle=positive(cfg.get("settle", 3), f"{where}.settle"),
            on_start=start,
            on_stop=lambda a=arbiter: a.release("window"),
        )
