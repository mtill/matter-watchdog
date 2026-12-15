import asyncio

import pytest

from matter_watchdog.commands import gather_all
from matter_watchdog.config import parse_config
from matter_watchdog.device_config import ColorPreset
from matter_watchdog.lights import (
    LightError,
    LightService,
    LightTracker,
    kelvin_to_mireds,
    mireds_to_kelvin,
    rgb_to_xy,
)
from matter_watchdog.protocol import AttributeUpdate


class FakeSender:
    def __init__(self):
        self.calls = []

    async def request(self, command, args=None):
        self.calls.append((command, args))

    def commands(self, node=None):
        return [(a["cluster_id"], a["command_name"], a["payload"]) for c, a in self.calls
                if c == "device_command" and node in (None, a["node_id"])]


def build(**light):
    cfg = parse_config({"websocket_url": "ws://x", "lights": {"40": {"name": "A", **light}, "41": {"name": "B"}}})
    tracker, sender = LightTracker(cfg), FakeSender()
    return LightService(cfg, sender, tracker), sender, tracker


def run(coro):
    return asyncio.run(coro)


def update(tracker, node, cluster, attribute, value, endpoint=1):
    tracker.handle_event(AttributeUpdate(node, endpoint, cluster, attribute, value))


# ---------------------------------------------------------------- conversions

def test_unit_conversions():
    assert (kelvin_to_mireds(2200), kelvin_to_mireds(6500)) == (455, 154)
    assert mireds_to_kelvin(370) == 2703
    x, y = rgb_to_xy(255, 0, 0)
    assert (round(x / 65536, 2), round(y / 65536, 2)) == (0.64, 0.33)           # sRGB red
    x, y = rgb_to_xy(255, 255, 255)
    assert (round(x / 65536, 3), round(y / 65536, 3)) == (0.313, 0.329)         # D65 white
    assert rgb_to_xy(0, 0, 0) == (0, 0)
    assert max(rgb_to_xy(0, 255, 0) + rgb_to_xy(0, 0, 255)) <= 65279            # never above the allowed maximum


# ---------------------------------------------------------------- state

def test_tracker_follows_attribute_updates_and_ignores_the_rest():
    service, _, tracker = build()
    update(tracker, 40, 6, 0, True)
    update(tracker, 40, 8, 0, 127)
    update(tracker, 40, 768, 7, 370)
    update(tracker, 40, 768, 8, 2)
    update(tracker, 40, 768, 0x400B, 154)
    update(tracker, 40, 768, 0x400C, 455)
    state = tracker.state(40)
    assert (state.on, state.level, state.brightness_percent, state.mireds, state.kelvin) == (True, 127, 50, 370, 2703)
    assert (state.min_mireds, state.max_mireds, state.color_mode) == (154, 455, 2)

    update(tracker, 99, 6, 0, True)                       # not a configured light
    update(tracker, 40, 6, 0, True, endpoint=2)           # wrong endpoint
    update(tracker, 40, 8, 0, "garbage")
    update(tracker, 40, 6, 0, 1)                          # not a boolean
    assert tracker.state(99) is None and tracker.state(40).on is True and tracker.state(40).level == 127


# ---------------------------------------------------------------- commands

def test_on_off_toggle_use_the_onoff_cluster_on_the_configured_endpoint():
    service, sender, _ = build(endpoint=2)
    for operation in (service.on, service.off, service.toggle):
        run(operation(40))
    assert sender.calls[0] == ("device_command", {"node_id": 40, "endpoint_id": 2, "cluster_id": 6,
                                                  "command_name": "On", "payload": {}})
    assert [name for _, name, _ in sender.commands()] == ["On", "Off", "Toggle"]


def test_brightness_steps_up_with_onoff_and_down_without():
    service, sender, _ = build()
    run(service.step_brightness(40, +1, 5))
    run(service.step_brightness(40, -3, 5))
    run(service.step_brightness(40, 0, 5))                 # nothing to do
    (c1, n1, p1), (c2, n2, p2) = sender.commands()
    assert (c1, n1, p1["stepMode"], p1["stepSize"]) == (8, "StepWithOnOff", 0, 13)      # 5 % of 254
    assert (c2, n2, p2["stepMode"], p2["stepSize"]) == (8, "Step", 1, 39)               # 3 notches down: never switches off
    assert p1["optionsMask"] == p1["optionsOverride"] == 0 and p1["transitionTime"] == 2


def test_step_size_is_capped_at_the_full_range():
    service, sender, _ = build()
    run(service.step_brightness(40, 18, 50))
    assert sender.commands()[0][2]["stepSize"] == 254


def test_absolute_brightness_is_validated_and_converted():
    service, sender, _ = build()
    run(service.set_brightness(40, 50))
    run(service.set_brightness(40, 1))
    assert [p["level"] for _, _, p in sender.commands()] == [127, 3]
    assert sender.commands()[0][1] == "MoveToLevelWithOnOff"
    for bad in (0, 101, -5):
        with pytest.raises(LightError):
            run(service.set_brightness(40, bad))


def test_colour_temperature_steps_cooler_is_fewer_mireds():
    service, sender, _ = build()
    run(service.step_color_temperature(40, +2, 15))        # cooler
    run(service.step_color_temperature(40, -1, 15))        # warmer
    (_, n1, p1), (_, _, p2) = sender.commands()
    assert n1 == "StepColorTemperature"
    assert (p1["stepMode"], p1["stepSize"]) == (3, 30)     # Down = fewer mireds = cooler
    assert (p2["stepMode"], p2["stepSize"]) == (1, 15)     # Up = more mireds = warmer
    assert (p1["colorTemperatureMinimumMireds"], p1["colorTemperatureMaximumMireds"]) == (154, 455)   # 6500 K .. 2200 K


def test_the_bulbs_own_limits_narrow_the_configured_range():
    service, sender, tracker = build()
    update(tracker, 40, 768, 0x400B, 200)
    update(tracker, 40, 768, 0x400C, 400)
    run(service.step_color_temperature(40, 1, 15))
    p = sender.commands()[0][2]
    assert (p["colorTemperatureMinimumMireds"], p["colorTemperatureMaximumMireds"]) == (200, 400)


def test_white_temperature_is_clamped_and_switches_an_off_light_on_first():
    service, sender, tracker = build()
    run(service.set_color_temperature(40, 2700))
    run(service.set_color_temperature(40, 9000))           # beyond the range -> clamped to 6500 K
    names = [(name, p.get("colorTemperatureMireds")) for _, name, p in sender.commands()]
    assert names == [("On", None), ("MoveToColorTemperature", 370), ("On", None), ("MoveToColorTemperature", 154)]

    update(tracker, 40, 6, 0, True)                        # now known to be on: no extra On
    sender.calls.clear()
    run(service.set_color_temperature(40, 2700))
    assert [name for _, name, _ in sender.commands()] == ["MoveToColorTemperature"]


def test_colour_command_uses_xy():
    service, sender, tracker = build()
    update(tracker, 40, 6, 0, True)
    run(service.set_color(40, (255, 0, 0)))
    (_, name, payload), = sender.commands()
    assert name == "MoveToColor" and (payload["colorX"], payload["colorY"]) == rgb_to_xy(255, 0, 0)


def test_presets():
    service, sender, tracker = build()
    update(tracker, 40, 6, 0, True)
    run(service.apply_preset(40, ColorPreset("warm", kelvin=2700)))
    run(service.apply_preset(40, ColorPreset("red", rgb=(255, 0, 0))))
    assert [name for _, name, _ in sender.commands()] == ["MoveToColorTemperature", "MoveToColor"]


# ---------------------------------------------------------------- groups

def test_one_failing_light_does_not_stop_the_others():
    service, sender, _ = build()
    real = sender.request

    async def flaky(command, args=None):
        if args["node_id"] == 40:
            raise OSError("bulb unreachable")
        await real(command, args)

    sender.request = flaky
    with pytest.raises(OSError):
        run(gather_all([service.on(40), service.on(41)]))
    assert [c["node_id"] for _, c in sender.calls] == [41]       # 41 still got its command


def test_is_on_reports_the_last_known_state():
    service, _, tracker = build()
    assert service.is_on(40) is None
    update(tracker, 40, 6, 0, True)
    update(tracker, 41, 6, 0, False)
    assert (service.is_on(40), service.is_on(41), service.is_on(99)) == (True, False, None)


def test_unknown_lights_are_rejected():
    service, sender, _ = build()
    for operation in (service.on, service.toggle):
        with pytest.raises(LightError, match="not a configured light"):
            run(operation(99))
    assert sender.calls == []
