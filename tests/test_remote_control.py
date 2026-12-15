import asyncio

import pytest

from helpers import eventually
from matter_watchdog.client import NotConnectedError
from matter_watchdog.config import parse_config
from matter_watchdog.lights import LightService, LightTracker, rgb_to_xy
from matter_watchdog.plugs import PlugService, PlugTracker
from matter_watchdog.protocol import (
    INITIAL_PRESS,
    LONG_PRESS,
    LONG_RELEASE,
    MULTI_PRESS_COMPLETE,
    MULTI_PRESS_ONGOING,
    SHORT_RELEASE,
    AttributeUpdate,
    SwitchEvent,
)
from matter_watchdog.remote_control import RemoteController

REMOTE = 30
# channel 1 (endpoints 1 = up, 2 = down, 3 = press) controls light 40; channel 2 (4/5/6) controls both lights
BASE = {
    "websocket_url": "ws://x",
    "lights": {"40": {"name": "A"}, "41": {"name": "B"}},
    "remotes": {"30": {"name": "Wheel", "channels": {"1": {"lights": [40]}, "2": {"lights": [40, 41]}}}},
}


class FakeSender:
    def __init__(self):
        self.calls = []
        self.fail = 0

    async def request(self, command, args=None):
        if self.fail:
            self.fail -= 1
            raise NotConnectedError("down")
        self.calls.append(args)

    def commands(self, node=None):
        return [(a["node_id"], a["command_name"], a["payload"]) for a in self.calls if node in (None, a["node_id"])]


def build(raw=None, **kw):
    controller, sender, tracker, _ = build_all(raw, **kw)
    return controller, sender, tracker


def build_all(raw=None, **kw):
    """(controller, sender, light tracker, plug tracker)"""
    cfg = parse_config(raw or BASE)
    sender, lights, plugs = FakeSender(), LightTracker(cfg), PlugTracker(cfg)
    controller = RemoteController(
        cfg, LightService(cfg, sender, lights), PlugService(cfg, sender, plugs), **kw
    )
    return controller, sender, lights, plugs


def ev(endpoint, kind, count=None, number=None, node=REMOTE):
    return SwitchEvent(node, endpoint, kind, count, number)


async def settle(sender, expected):
    await eventually(lambda: len(sender.calls) >= expected, timeout=2)
    await asyncio.sleep(0.02)          # nothing unexpected follows


def run(coro):
    return asyncio.run(coro)


def set_on(tracker, node, on):
    tracker.handle_event(AttributeUpdate(node, 1, 6, 0, on))


# ---------------------------------------------------------------- scroll wheel

def test_every_scroll_notch_is_applied_exactly_once():
    """InitialPress = first notch; MultiPressOngoing = running total; MultiPressComplete = final total."""
    async def scenario():
        controller, sender, _ = build()
        for event in (ev(1, INITIAL_PRESS), ev(1, MULTI_PRESS_ONGOING, 3), ev(1, MULTI_PRESS_ONGOING, 6),
                      ev(1, MULTI_PRESS_COMPLETE, 7)):
            controller.handle_event(event)
        await settle(sender, 4)
        await controller.aclose()
        return sender
    sender = run(scenario())
    sizes = [p["stepSize"] for _, name, p in sender.commands() if name == "StepWithOnOff"]
    assert sizes == [13, 26, 39, 13]                 # 1 + 2 + 3 + 1 = 7 notches of 13 (5 % of 254)
    assert all(p["stepMode"] == 0 for _, _, p in sender.commands())


def test_complete_without_missed_notches_adds_nothing_and_the_next_scroll_starts_fresh():
    async def scenario():
        controller, sender, _ = build()
        for event in (ev(1, INITIAL_PRESS), ev(1, MULTI_PRESS_COMPLETE, 1),     # one slow notch
                      ev(1, INITIAL_PRESS), ev(1, MULTI_PRESS_COMPLETE, 1)):    # and another one
            controller.handle_event(event)
        await settle(sender, 2)
        await asyncio.sleep(0.05)
        await controller.aclose()
        return [p["stepSize"] for _, _, p in sender.commands()]
    assert run(scenario()) == [13, 13]


def test_missed_ongoing_events_are_made_up_by_the_complete_total():
    async def scenario():
        controller, sender, _ = build()
        controller.handle_event(ev(1, INITIAL_PRESS))
        controller.handle_event(ev(1, MULTI_PRESS_COMPLETE, 5))                 # the ongoing events were lost
        await settle(sender, 2)
        await controller.aclose()
        return [p["stepSize"] for _, _, p in sender.commands()]
    assert run(scenario()) == [13, 52]


def test_scrolling_down_dims_without_ever_switching_the_light_off():
    async def scenario():
        controller, sender, _ = build()
        controller.handle_event(ev(2, INITIAL_PRESS))
        controller.handle_event(ev(2, MULTI_PRESS_ONGOING, 2))
        await settle(sender, 2)
        await controller.aclose()
        return sender.commands()
    commands = run(scenario())
    assert [(name, p["stepMode"], p["stepSize"]) for _, name, p in commands] == [("Step", 1, 13), ("Step", 1, 13)]


def test_up_and_down_are_independent_scrolls():
    async def scenario():
        controller, sender, _ = build()
        for event in (ev(1, INITIAL_PRESS), ev(2, INITIAL_PRESS), ev(1, MULTI_PRESS_ONGOING, 2),
                      ev(2, MULTI_PRESS_ONGOING, 3)):
            controller.handle_event(event)
        await settle(sender, 4)
        await controller.aclose()
        return sorted((name, p["stepSize"]) for _, name, p in sender.commands())
    assert run(scenario()) == [("Step", 13), ("Step", 26), ("StepWithOnOff", 13), ("StepWithOnOff", 13)]


def test_scroll_reversed_swaps_the_directions():
    raw = {**BASE, "remotes": {"30": {"channels": {"1": {"lights": [40], "scroll_reversed": True}}}}}

    async def scenario():
        controller, sender, _ = build(raw)
        controller.handle_event(ev(2, INITIAL_PRESS))          # endpoint 2 is "up" now
        await settle(sender, 1)
        await controller.aclose()
        return sender.commands()[0][1]
    assert run(scenario()) == "StepWithOnOff"


def test_scroll_controls_every_light_of_the_channel_with_its_own_step_size():
    raw = {**BASE, "remotes": {"30": {"channels": {"2": {"lights": [40, 41], "scroll_step_percent": 10}}}}}

    async def scenario():
        controller, sender, _ = build(raw)
        controller.handle_event(ev(4, INITIAL_PRESS))
        await settle(sender, 2)
        await controller.aclose()
        return sorted((node, p["stepSize"]) for node, _, p in sender.commands())
    assert run(scenario()) == [(40, 25), (41, 25)]


def test_scroll_in_colour_temperature_mode_up_is_cooler():
    raw = {**BASE, "remotes": {"30": {"channels": {"1": {"lights": [40], "scroll": "color_temperature",
                                                          "scroll_step_mireds": 20}}}}}

    async def scenario():
        controller, sender, _ = build(raw)
        controller.handle_event(ev(1, INITIAL_PRESS))
        controller.handle_event(ev(2, INITIAL_PRESS))
        await settle(sender, 2)
        await controller.aclose()
        return sorted((p["stepMode"], p["stepSize"]) for _, name, p in sender.commands()
                      if name == "StepColorTemperature")
    assert run(scenario()) == [(1, 20), (3, 20)]            # warmer = Up (more mireds); cooler = Down


def test_a_burst_is_capped_at_the_wheels_maximum():
    async def scenario():
        controller, sender, _ = build()
        controller.handle_event(ev(1, MULTI_PRESS_COMPLETE, 250))
        await settle(sender, 1)
        await controller.aclose()
        return sender.commands()[0][2]["stepSize"]
    assert run(scenario()) == 18 * 13


# ---------------------------------------------------------------- press button

def test_single_press_toggles_the_group_by_its_state():
    async def scenario():
        controller, sender, tracker = build()
        set_on(tracker, 40, True)
        controller.handle_event(ev(6, MULTI_PRESS_COMPLETE, 1))                 # channel 2: lights 40 + 41
        await settle(sender, 2)
        await controller.aclose()
        return sorted((node, name) for node, name, _ in sender.commands())
    assert run(scenario()) == [(40, "Off"), (41, "Off")]                        # any on -> all off


def test_double_and_triple_press_cycle_the_colour_presets():
    async def scenario():
        controller, sender, tracker = build()
        set_on(tracker, 40, True)
        for count in (2, 2, 3, 3, 3):                          # next, next, previous, previous, previous
            controller.handle_event(ev(3, MULTI_PRESS_COMPLETE, count))
            await asyncio.sleep(0.03)
        await settle(sender, 5)
        await controller.aclose()
        return [(name, p.get("colorTemperatureMireds") or (p["colorX"], p["colorY"])) for _, name, p in sender.commands()]
    blue, green = rgb_to_xy(0, 0, 255), rgb_to_xy(0, 255, 0)
    assert run(scenario()) == [
        ("MoveToColorTemperature", 455),       # next:     candle      (2200 K)
        ("MoveToColorTemperature", 370),       # next:     warm white  (2700 K)
        ("MoveToColorTemperature", 455),       # previous: candle
        ("MoveToColor", blue),                 # previous: wraps around to the last preset (blue) ...
        ("MoveToColor", green),                # ... and keeps going backwards
    ]


def test_preset_cycle_wraps_and_applies_to_every_light():
    raw = {**BASE, "color_presets": [{"kelvin": 2700}, {"rgb": "#ff0000"}],
           "remotes": {"30": {"channels": {"2": {"lights": [40, 41]}}}}}

    async def scenario():
        controller, sender, tracker = build(raw)
        set_on(tracker, 40, True)
        set_on(tracker, 41, True)
        for count in (2, 2, 2):                      # next x3 over two presets: 0, 1, 0
            controller.handle_event(ev(6, MULTI_PRESS_COMPLETE, count))
            await asyncio.sleep(0.03)
        await settle(sender, 6)
        await controller.aclose()
        return [(node, name) for node, name, _ in sender.commands()]
    names = run(scenario())
    assert sorted(names[:2]) == [(40, "MoveToColorTemperature"), (41, "MoveToColorTemperature")]
    assert sorted(names[2:4]) == [(40, "MoveToColor"), (41, "MoveToColor")]
    assert sorted(names[4:]) == [(40, "MoveToColorTemperature"), (41, "MoveToColorTemperature")]


def test_previous_color_starts_from_the_last_preset():
    raw = {**BASE, "color_presets": [{"kelvin": 2700}, {"rgb": "#00ff00"}]}

    async def scenario():
        controller, sender, tracker = build(raw)
        set_on(tracker, 40, True)
        controller.handle_event(ev(3, MULTI_PRESS_COMPLETE, 3))
        await settle(sender, 1)
        await controller.aclose()
        return sender.commands()[0]
    node, name, payload = run(scenario())
    assert name == "MoveToColor" and (payload["colorX"], payload["colorY"]) == rgb_to_xy(0, 255, 0)


def test_more_than_three_presses_and_unused_events_do_nothing():
    async def scenario():
        controller, sender, _ = build()
        for event in (ev(3, MULTI_PRESS_COMPLETE, 4), ev(3, INITIAL_PRESS), ev(3, SHORT_RELEASE),
                      ev(3, MULTI_PRESS_ONGOING, 2), ev(3, LONG_PRESS), ev(3, LONG_RELEASE)):     # long = none
            controller.handle_event(event)
        await asyncio.sleep(0.1)
        await controller.aclose()
        return sender.calls
    assert run(scenario()) == []


def test_press_actions_are_configurable():
    raw = {**BASE, "remotes": {"30": {"channels": {"1": {"lights": [40], "single": "off", "double": "on",
                                                          "triple": "none", "long": "on"}}}}}

    async def scenario():
        controller, sender, _ = build(raw)
        for event in (ev(3, MULTI_PRESS_COMPLETE, 1), ev(3, MULTI_PRESS_COMPLETE, 2),
                      ev(3, MULTI_PRESS_COMPLETE, 3), ev(3, LONG_PRESS)):
            controller.handle_event(event)
        await settle(sender, 3)
        await controller.aclose()
        return sorted(name for _, name, _ in sender.commands())
    assert run(scenario()) == ["Off", "On", "On"]                 # triple = none -> no command


def test_a_long_press_acts_once_and_its_trailing_press_report_is_not_a_second_gesture():
    raw = {**BASE, "remotes": {"30": {"channels": {"1": {"lights": [40], "long": "off", "single": "on"}}}}}

    async def scenario():
        controller, sender, _ = build(raw)
        for event in (ev(3, INITIAL_PRESS), ev(3, LONG_PRESS), ev(3, LONG_RELEASE),
                      ev(3, MULTI_PRESS_COMPLETE, 1)):               # (some devices still report this)
            controller.handle_event(event)
        await settle(sender, 1)
        await asyncio.sleep(0.05)
        await controller.aclose()
        return [name for _, name, _ in sender.commands()]
    assert run(scenario()) == ["Off"]


def test_holding_a_dimming_button_repeats_until_it_is_released():
    raw = {**BASE, "remotes": {"30": {"type": "dual_button", "buttons": {"1": {"lights": [40]}}}}}   # long = brightness_up

    async def scenario():
        controller, sender, _ = build(raw, hold_repeat=0.02)
        controller.handle_event(ev(1, INITIAL_PRESS))
        controller.handle_event(ev(1, LONG_PRESS))
        await eventually(lambda: len(sender.calls) >= 4)
        controller.handle_event(ev(1, LONG_RELEASE))
        await asyncio.sleep(0.03)
        at_release = len(sender.calls)
        await asyncio.sleep(0.1)
        await controller.aclose()
        return at_release, len(sender.calls), {name for _, name, _ in sender.commands()}
    at_release, after, names = run(scenario())
    assert at_release >= 4 and after == at_release and names == {"StepWithOnOff"}


def test_holding_stops_by_itself_if_the_release_is_never_seen():
    raw = {**BASE, "remotes": {"30": {"type": "dual_button", "buttons": {"2": {"lights": [40]}}}}}   # long = brightness_down

    async def scenario():
        controller, sender, _ = build(raw, hold_repeat=0.01, hold_timeout=0.1)
        controller.handle_event(ev(2, LONG_PRESS))
        await asyncio.sleep(0.3)
        count = len(sender.calls)
        await asyncio.sleep(0.1)
        await controller.aclose()
        return count, len(sender.calls)
    count, later = run(scenario())
    assert 2 <= count < 30 and later == count            # a lost LongRelease cannot dim forever


def test_dual_button_defaults():
    raw = {**BASE, "remotes": {"30": {"type": "dual_button", "buttons": {"1": {"lights": [40]}, "2": {"lights": [41]}}}}}

    async def scenario():
        controller, sender, _ = build(raw)
        controller.handle_event(ev(1, MULTI_PRESS_COMPLETE, 1))
        controller.handle_event(ev(2, MULTI_PRESS_COMPLETE, 1))
        await settle(sender, 2)
        await controller.aclose()
        return sorted(sender.commands())
    assert run(scenario()) == [(40, "On", {}), (41, "Off", {})]


# ---------------------------------------------------------------- robustness

def test_replayed_and_stale_events_are_dropped_by_event_number():
    async def scenario():
        controller, sender, _ = build()
        for number in (10, 10, 9, 11):                     # a replay, an old one, then a new one
            controller.handle_event(ev(1, MULTI_PRESS_COMPLETE, 1, number=number))
        await settle(sender, 2)
        await asyncio.sleep(0.05)
        await controller.aclose()
        return len(sender.calls)
    assert run(scenario()) == 2


def test_events_without_a_number_are_always_processed():
    async def scenario():
        controller, sender, _ = build()
        controller.handle_event(ev(1, MULTI_PRESS_COMPLETE, 1))
        controller.handle_event(ev(1, MULTI_PRESS_COMPLETE, 1))
        await settle(sender, 2)
        await controller.aclose()
        return len(sender.calls)
    assert run(scenario()) == 2


def test_other_devices_and_unconfigured_endpoints_are_ignored():
    async def scenario():
        controller, sender, _ = build()
        controller.handle_event(ev(1, INITIAL_PRESS, node=99))        # some other node's button
        controller.handle_event(ev(77, INITIAL_PRESS))                # an endpoint that is not configured
        controller.handle_event(ev(9, MULTI_PRESS_COMPLETE, 1))       # channel 3 is not configured
        await asyncio.sleep(0.1)
        await controller.aclose()
        return sender.calls
    assert run(scenario()) == []


def test_a_failing_command_is_logged_and_later_gestures_still_work(caplog):
    async def scenario():
        controller, sender, _ = build()
        sender.fail = 1                                           # first command fails ...
        controller.handle_event(ev(1, INITIAL_PRESS))
        await eventually(lambda: sender.fail == 0)
        await asyncio.sleep(0.05)
        controller.handle_event(ev(2, INITIAL_PRESS))             # ... the next one must still go out
        await settle(sender, 1)
        await controller.aclose()
        return len(sender.calls)
    with caplog.at_level("ERROR"):
        assert run(scenario()) == 1
    assert "failed" in caplog.text and "down" in caplog.text


def test_controller_is_disabled_without_remotes():
    cfg = parse_config({"websocket_url": "ws://x", "lights": {"40": {}}})
    controller = RemoteController(
        cfg, LightService(cfg, FakeSender(), LightTracker(cfg)), PlugService(cfg, FakeSender(), PlugTracker(cfg))
    )
    assert not controller.enabled


# ---------------------------------------------------------------- plugs (IKEA TOFSMYGGA) next to lights

PLUG_BASE = {
    "websocket_url": "ws://x",
    "lights": {"40": {"name": "Bulb"}},
    "plugs": {"50": {"name": "Garden plug"}, "51": {"name": "Patio plug"}},
    "remotes": {"30": {"name": "Wheel", "channels": {
        "1": {"plugs": [50]},                       # press toggles the plug; scrolling does nothing
        "2": {"lights": [40], "plugs": [50, 51]},   # a mixed group
    }}},
}


def set_plug(plugs, node, on):
    plugs.handle_event(AttributeUpdate(node, 1, 6, 0, on))


def commands_by_node(sender):
    return sorted((node, name) for node, name, _ in sender.commands())


def test_a_press_toggles_a_plug():
    async def scenario():
        controller, sender, _, plugs = build_all(PLUG_BASE)
        set_plug(plugs, 50, True)
        controller.handle_event(ev(3, MULTI_PRESS_COMPLETE, 1))
        await settle(sender, 1)
        await controller.aclose()
        return sender.calls
    (call,) = run(scenario())
    assert (call["node_id"], call["cluster_id"], call["command_name"]) == (50, 6, "Off")


def test_a_plug_with_unknown_state_gets_a_plain_toggle():
    async def scenario():
        controller, sender, _, _ = build_all(PLUG_BASE)
        controller.handle_event(ev(3, MULTI_PRESS_COMPLETE, 1))
        await settle(sender, 1)
        await controller.aclose()
        return commands_by_node(sender)
    assert run(scenario()) == [(50, "Toggle")]


def test_a_mixed_group_of_bulb_and_plugs_is_toggled_as_one():
    async def scenario():
        controller, sender, lights, plugs = build_all(PLUG_BASE)
        set_plug(plugs, 50, False)
        set_plug(plugs, 51, False)
        lights.handle_event(AttributeUpdate(40, 1, 6, 0, True))          # only the bulb is on
        controller.handle_event(ev(6, MULTI_PRESS_COMPLETE, 1))          # channel 2: bulb + both plugs
        await settle(sender, 3)
        first = commands_by_node(sender)
        sender.calls.clear()
        lights.handle_event(AttributeUpdate(40, 1, 6, 0, False))         # now everything is off
        controller.handle_event(ev(6, MULTI_PRESS_COMPLETE, 1))
        await settle(sender, 3)
        await controller.aclose()
        return first, commands_by_node(sender)
    first, second = run(scenario())
    assert first == [(40, "Off"), (50, "Off"), (51, "Off")]              # any on -> all off
    assert second == [(40, "On"), (50, "On"), (51, "On")]                # all off -> all on


def test_on_and_off_actions_reach_lights_and_plugs():
    raw = {**PLUG_BASE, "remotes": {"30": {"channels": {"2": {"lights": [40], "plugs": [50], "single": "on",
                                                              "double": "off"}}}}}

    async def scenario():
        controller, sender, _, _ = build_all(raw)
        controller.handle_event(ev(6, MULTI_PRESS_COMPLETE, 1))
        controller.handle_event(ev(6, MULTI_PRESS_COMPLETE, 2))
        await settle(sender, 4)
        await controller.aclose()
        return commands_by_node(sender)
    assert run(scenario()) == [(40, "Off"), (40, "On"), (50, "Off"), (50, "On")]


def test_brightness_and_colour_only_ever_touch_lights():
    async def scenario():
        controller, sender, lights, _ = build_all(PLUG_BASE)
        lights.handle_event(AttributeUpdate(40, 1, 6, 0, True))
        controller.handle_event(ev(4, INITIAL_PRESS))                    # scroll up on the mixed channel
        controller.handle_event(ev(6, MULTI_PRESS_COMPLETE, 2))          # next colour
        await settle(sender, 2)
        await asyncio.sleep(0.05)
        await controller.aclose()
        return commands_by_node(sender)
    commands = run(scenario())
    assert commands == [(40, "MoveToColorTemperature"), (40, "StepWithOnOff")]       # no command for 50 / 51


def test_scrolling_a_plug_only_channel_does_nothing():
    async def scenario():
        controller, sender, _, _ = build_all(PLUG_BASE)
        controller.handle_event(ev(1, INITIAL_PRESS))
        controller.handle_event(ev(2, MULTI_PRESS_ONGOING, 3))
        controller.handle_event(ev(3, MULTI_PRESS_COMPLETE, 2))          # next_color on plugs only: nothing to colour
        await asyncio.sleep(0.1)
        await controller.aclose()
        return sender.calls
    assert run(scenario()) == []


def test_holding_a_button_on_a_plug_and_a_bulb_dims_only_the_bulb():
    raw = {**PLUG_BASE, "remotes": {"30": {"type": "dual_button", "buttons": {"1": {"lights": [40], "plugs": [50]}}}}}

    async def scenario():
        controller, sender, _, _ = build_all(raw, hold_repeat=0.02)
        controller.handle_event(ev(1, LONG_PRESS))
        await eventually(lambda: len(sender.calls) >= 3)
        controller.handle_event(ev(1, LONG_RELEASE))
        await asyncio.sleep(0.05)
        await controller.aclose()
        return {node for node, _, _ in sender.commands()}
    assert run(scenario()) == {40}


def test_a_failing_plug_command_does_not_stop_the_bulb_and_is_logged(caplog):
    async def scenario():
        controller, sender, _, _ = build_all(PLUG_BASE)
        real = sender.request

        async def flaky(command, args=None):
            if args["node_id"] == 50:
                raise NotConnectedError("plug unreachable")
            await real(command, args)

        sender.request = flaky
        controller.handle_event(ev(6, MULTI_PRESS_COMPLETE, 1))
        await eventually(lambda: {c["node_id"] for c in sender.calls} == {40, 51})
        await asyncio.sleep(0.05)
        await controller.aclose()
    with caplog.at_level("ERROR"):
        run(scenario())
    assert "plug unreachable" in caplog.text
