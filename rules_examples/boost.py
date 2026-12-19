"""A "boost" button for the heating: one press = warm for a while, then the schedule takes over again.

Configuration (`rules.settings.boost`):

    "boost": { "remote": 30, "channel": 3, "thermostats": [21, 22], "setpoint": 22, "hours": 2, "step": 0.5 }

Press: start the boost (press again to end it early). Scroll: raise / lower the boost temperature by `step`
per notch while it runs. The boost is an override of priority 30 on the thermostat's arbiter with a
duration: an open window (priority 50) still wins, and when the time is up the schedule's value returns -
even across a restart of the daemon.
"""

from matter_watchdog.rules import check_keys, node_ids, positive

OPTIONS = ("remote", "channel", "thermostats", "setpoint", "hours", "step")
PRIORITY = 30


def _settings(w):
    cfg = w.settings.get("boost")
    if cfg is None:
        return None
    check_keys(cfg, OPTIONS, "boost")
    remote, ids = cfg.get("remote"), cfg.get("thermostats")
    if not isinstance(remote, int):
        raise ValueError("boost: needs 'remote' (the remote's node id).")
    inventory = w.inventory("thermostat")
    for node_id in node_ids(ids, "boost.thermostats"):
        if node_id not in inventory:
            raise ValueError(f"boost.thermostats: node {node_id} is not in the config's 'thermostats'.")
    return {
        "remote": remote,
        "channel": cfg.get("channel", 3),
        "thermostats": ids,
        "setpoint": float(cfg.get("setpoint", 22)),
        "seconds": positive(cfg.get("hours", 2), "boost.hours") * 3600,
        "step": positive(cfg.get("step", 0.5), "boost.step"),
    }


def setup(w):
    cfg = _settings(w)
    if cfg is None:
        w.log.warning("No rules.settings.boost in the config: this rule does nothing.")
        return
    heaters = [(w.thermostat(n), w.arbiter(w.thermostat(n))) for n in cfg["thermostats"]]
    target = {"value": cfg["setpoint"]}

    def active():
        return any(arbiter.has("boost") for _, arbiter in heaters)

    def start(seconds):
        for heater, arbiter in heaters:
            arbiter.override("boost", target["value"], priority=PRIORITY, duration=seconds)
            w.record("boost", device=heater.name, setpoint=target["value"], seconds=round(seconds))
        w.log.info("Boost: %g degC for %g min.", target["value"], seconds / 60)

    @w.on_gesture(cfg["remote"], channel=cfg["channel"])
    def boost_gesture(g):
        if g.kind == "single":
            if active():
                for _, arbiter in heaters:
                    arbiter.release("boost")
                w.log.info("Boost ended.")
            else:
                start(cfg["seconds"])
        elif g.kind == "scroll" and active():
            target["value"] = round(target["value"] + g.notches * cfg["step"], 2)
            left = min((a.remaining("boost") for _, a in heaters if a.has("boost")), default=None)
            start(left if left is not None else cfg["seconds"])  # a new temperature, the same end time

    w.report(lambda: {"boost": {"active": active(), "setpoint": target["value"]}})
