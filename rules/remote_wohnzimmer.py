"""Fernbedienung Wohnzimmer (BILRESA dual button) -> Esstisch Leuchte.

    button 1: single = next colour,     long = brighter (hold), double = reset (default brightness + colour temperature)
    button 2: single = previous colour, long = dimmer (hold),   double = toggle on/off
"""

REMOTE, LIGHT = "wohnzimmer_remote", "esstisch_light"  # device ids from the config
DEFAULT = {"brightness": 100, "kelvin": 2700}
PRESETS = [
    {"name": "warm white", "kelvin": 2700}, {"name": "daylight", "kelvin": 6500},
    {"name": "Candlelight", "rgb": "#FF9329"}, {"name": "Warm Tungsten", "rgb": "#FFC58F"},
    {"name": "Soft Peach", "rgb": "#FFB478"}, {"name": "Sunset Glow", "rgb": "#FF5E3A"},
    {"name": "Daylight White", "rgb": "#FFFAF4"}, {"name": "Cool Sky Blue", "rgb": "#87CEFA"},
    {"name": "Arctic White", "rgb": "#DCF0FF"}, {"name": "Mint Fresh", "rgb": "#98FF98"},
    {"name": "Soft Lavender", "rgb": "#C8A2C8"}, {"name": "Deep Ocean Blue", "rgb": "#006994"},
    {"name": "Sage Green", "rgb": "#8FBC8F"}, {"name": "Teal Breeze", "rgb": "#008080"},
    {"name": "Cyberpunk Magenta", "rgb": "#FF0080"}, {"name": "Electric Cyan", "rgb": "#00FFFF"},
    {"name": "Neon Purple", "rgb": "#B400FF"}, {"name": "Laser Lime", "rgb": "#32FF32"},
    {"name": "green", "rgb": "#00ff00"}, {"name": "blue", "rgb": "#0000ff"},
]


def setup(w):
    light, remote = w.light(LIGHT), w.remote(REMOTE)
    # Gestures arrive as concurrent tasks; one command at a time, in order: a short hold would otherwise send "stop"
    # before "start" is through, and two quick colour presses would abort each other.
    busy, index = w.lock("remote"), [-1]  # nothing chosen yet: "next" gives the first preset, "previous" the last

    async def step(direction):
        index[0] = (index[0] + direction) % len(PRESETS)
        preset = PRESETS[index[0]]
        w.log.info("%s: colour %s.", light.name, preset["name"])
        await light.apply(**{k: v for k, v in preset.items() if k != "name"})

    async def reset():
        index[0] = 0  # DEFAULT's 2700 K is the first preset
        await light.apply(**DEFAULT)

    def button(number, direction, up):
        @w.on_gesture(remote, button=number)
        async def handle(g):
            async with busy:
                match g.kind:
                    case "single": await step(direction)
                    case "double": await (reset() if number == 1 else light.toggle())
                    case "long": await light.start_dimming(up=up)
                    case "release": await light.stop_dimming()

    button(1, +1, True)
    button(2, -1, False)
