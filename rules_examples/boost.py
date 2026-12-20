"""A "boost" button for the heating: one press = warm for a while, then the schedule takes over again.

    "boost": { "remote": 30, "channel": 3, "thermostats": [21, 22], "setpoint": 22, "hours": 2, "step": 0.5 }

Press: start the boost (press again to end it early). Scroll: raise / lower the boost temperature by `step` per notch
while it runs. The boost is an override of priority 30 with a duration: an open window (50) still wins, and when the
time is up the schedule's value returns - even across a restart of the daemon.
"""

from matter_watchdog import SetupError, ids, number, positive

SCHEMA = {"remote": int, "channel": int, "thermostats": ids, "setpoint": number, "hours": positive, "step": positive}
PRIORITY = 30


def setup(w):
    if (cfg := w.section("boost", SCHEMA, required=("remote", "thermostats"))) is None:
        return
    for node in cfg["thermostats"]:
        if node not in w.inventory("thermostat"):
            raise SetupError(f"boost.thermostats: node {node} is not in the config's 'thermostats'")
    heaters = [(w.thermostat(n), w.arbiter(w.thermostat(n))) for n in cfg["thermostats"]]
    seconds, step, target = cfg.get("hours", 2) * 3600, cfg.get("step", 0.5), [float(cfg.get("setpoint", 22))]
    active = lambda: any(a.has("boost") for _, a in heaters)

    def start(duration):
        for heater, arbiter in heaters:
            arbiter.override("boost", target[0], priority=PRIORITY, duration=duration)
            w.record("boost", device=heater.name, setpoint=target[0], seconds=round(duration))
        w.log.info("Boost: %g degC for %g min.", target[0], duration / 60)

    @w.on_gesture(cfg["remote"], channel=cfg.get("channel", 3))
    def gesture(g):
        if g.kind == "single":
            if active():
                for _, arbiter in heaters:
                    arbiter.release("boost")
                w.log.info("Boost ended.")
            else:
                start(seconds)
        elif g.kind == "scroll" and active():
            target[0] = round(target[0] + g.notches * step, 2)
            left = min((a.remaining("boost") for _, a in heaters if a.has("boost")), default=None)
            start(left if left is not None else seconds)  # a new temperature, the same end time

    w.report(lambda: {"boost": {"active": active(), "setpoint": target[0]}})
