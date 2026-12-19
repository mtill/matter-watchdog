"""BILRESA scroll wheel -> lights and plugs, as rules.

Channel 1: scroll = brightness, press = toggle, double = back to a warm default, hold = dim (one Move+Stop).
Channel 2: scroll = colour temperature, double / triple = next / previous colour.
Any logic fits here (time-of-day brightness, only when a plug draws power ...): it is just Python.
"""

REMOTE = 30
PRESETS = [{"kelvin": 2200}, {"kelvin": 2700}, {"kelvin": 4000}, {"kelvin": 6500}, {"rgb": "#ff8800"}]


def setup(w):
    bulb = w.light(40)
    plug = w.plug(50)
    colour = {"index": -1}

    # ---- channel 1: brightness ------------------------------------------------
    @w.on_gesture(REMOTE, channel=1)
    async def channel1(g):
        if g.kind == "scroll":
            await bulb.step_brightness(g.notches, step_percent=5)  # exact: every notch once
        elif g.kind == "single":
            if bulb.is_on:
                await bulb.turn_off()
            else:
                await bulb.turn_on()
        elif g.kind == "double":
            await bulb.apply(brightness=60, kelvin=2700)
        elif g.kind == "long":
            await bulb.start_dimming(up=False)  # one Move command ...
        elif g.kind == "release":
            await bulb.stop_dimming()  # ... and one Stop

    # ---- channel 2: colour, and the plug together with the bulb -----------------
    @w.on_gesture(REMOTE, channel=2)
    async def channel2(g):
        if g.kind == "scroll":
            await bulb.step_kelvin(g.notches)
        elif g.kind == "single":
            # decide for the whole group, so a mixed group does not stay mixed
            if bulb.is_on or plug.is_on:
                await bulb.turn_off()
                await plug.turn_off()
            else:
                await bulb.turn_on()
                await plug.turn_on()
        elif g.kind in ("double", "triple"):
            colour["index"] = (colour["index"] + (1 if g.kind == "double" else -1)) % len(PRESETS)
            await bulb.apply(**PRESETS[colour["index"]])
