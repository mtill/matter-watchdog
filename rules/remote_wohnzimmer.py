"""Fernbedienung Wohnzimmer (BILRESA dual button, node 66) -> Esstisch Leuchte (node 57).

Converted from the old JSON `remotes[].buttons`:
    button 1: single = next colour,     long = brighter (hold), double = reset (default brightness + colour temperature)
    button 2: single = previous colour, long = dimmer (hold),   double = toggle on/off
The colour presets (old `color_presets`) are PRESETS, the light's `default` is DEFAULT.
"""

import asyncio

REMOTE = 66
LIGHT = 57
DEFAULT = {"brightness": 100, "kelvin": 2700}
PRESETS = [
    {"name": "warm white", "kelvin": 2700},
    {"name": "daylight", "kelvin": 6500},
    {"name": "Candlelight", "rgb": "#FF9329"},
    {"name": "Warm Tungsten", "rgb": "#FFC58F"},
    {"name": "Soft Peach", "rgb": "#FFB478"},
    {"name": "Sunset Glow", "rgb": "#FF5E3A"},
    {"name": "Daylight White", "rgb": "#FFFAF4"},
    {"name": "Cool Sky Blue", "rgb": "#87CEFA"},
    {"name": "Arctic White", "rgb": "#DCF0FF"},
    {"name": "Mint Fresh", "rgb": "#98FF98"},
    {"name": "Soft Lavender", "rgb": "#C8A2C8"},
    {"name": "Deep Ocean Blue", "rgb": "#006994"},
    {"name": "Sage Green", "rgb": "#8FBC8F"},
    {"name": "Teal Breeze", "rgb": "#008080"},
    {"name": "Cyberpunk Magenta", "rgb": "#FF0080"},
    {"name": "Electric Cyan", "rgb": "#00FFFF"},
    {"name": "Neon Purple", "rgb": "#B400FF"},
    {"name": "Laser Lime", "rgb": "#32FF32"},
    {"name": "green", "rgb": "#00ff00"},
    {"name": "blue", "rgb": "#0000ff"},
]


def setup(w):
    light = w.light(LIGHT)
    # Gesture handlers run as concurrent tasks. One command at a time, in the order the gestures arrived: a short
    # hold would otherwise send "stop dimming" before "start dimming" is through (the light keeps dimming), and
    # two quick colour presses would abort each other.
    busy = asyncio.Lock()
    current = {"index": -1}  # nothing chosen yet: "next" gives the first preset, "previous" the last

    async def step(direction):  # called with `busy` held
        current["index"] = (current["index"] + direction) % len(PRESETS)
        preset = PRESETS[current["index"]]
        w.log.info("%s: colour %s.", light.name, preset["name"])
        await light.apply(**{k: v for k, v in preset.items() if k != "name"})

    async def reset():  # called with `busy` held
        current["index"] = 0  # DEFAULT's 2700 K is the first preset
        await light.apply(**DEFAULT)

    @w.on_gesture(REMOTE, button=1)
    async def button1(g):
        async with busy:
            if g.kind == "single":
                await step(+1)
            elif g.kind == "double":
                await reset()
            elif g.kind == "long":
                await light.start_dimming(up=True)  # one Move command ...
            elif g.kind == "release":
                await light.stop_dimming()  # ... and one Stop

    @w.on_gesture(REMOTE, button=2)
    async def button2(g):
        async with busy:
            if g.kind == "single":
                await step(-1)
            elif g.kind == "double":
                await light.toggle()
            elif g.kind == "long":
                await light.start_dimming(up=False)
            elif g.kind == "release":
                await light.stop_dimming()
