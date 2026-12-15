import copy
from pathlib import Path

import pytest

from matter_watchdog.config import ConfigError, parse_config

BASE = {
    "websocket_url": "ws://x/ws",
    "buzzer_host": "h",
    "buzzer_port": 1234,
    "default_payload": "BUZZ",
    "default_max_tcp_sends": 2,
    "nodes": {"1": {"name": "door"}, "2": {"payload": "X", "alert_timeout_seconds": 5,
                                          "no_alarm_between": ["22:00", "07:00"]}},
}


def test_valid_config_and_defaults():
    cfg = parse_config(BASE)
    assert cfg.nodes[1].alert_timeout == 45 and cfg.nodes[1].payload == "BUZZ"
    assert cfg.nodes[2].payload == "X" and cfg.nodes[2].quiet_hours is not None
    assert cfg.cancel_window == 2 and cfg.buzzer.port == 1234
    assert cfg.thermostats == {} and cfg.history_file is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c.pop("websocket_url"),
        lambda c: c.update(buzzer_port=0),
        lambda c: c.update(nodes={}),
        lambda c: c.update(default_payload="ünï"),
        lambda c: c.pop("default_max_tcp_sends"),
        lambda c: c.update(alarm_cancel_window_seconds=-1),
        lambda c: c["nodes"]["1"].update(no_alarm_between=["1", "2"]),
        lambda c: c["nodes"].update(abc={}),
        lambda c: c.update(thermostats={"1": {}}),  # same id as a sensor
        lambda c: c.update(thermostats={"9": {"min_setpoint": 20, "max_setpoint": 10}}),
        lambda c: c.update(thermostats={"9": {"endpoint": -1}}),
        lambda c: c.update(thermostats={"9": {"setpoint_step": 0}}),
        lambda c: c.update(thermostats={"9": {"window_sensors": "12"}}),
        lambda c: c.update(thermostats={"9": {"window_sensors": [True]}}),
        lambda c: c.update(thermostats={"9": {"window_sensors": ["abc"]}}),
        lambda c: c.update(thermostats={"9": {"window_repeat_interval_seconds": 0}}),
        lambda c: c.update(thermostats={"9": {"window_open_delay_seconds": -1}}),
        lambda c: c.update(thermostats={"9": {}, "10": {"window_sensors": [9]}}),  # sensor is a thermostat
    ],
)
def test_invalid_configs(mutate):
    cfg = copy.deepcopy(BASE)
    mutate(cfg)
    with pytest.raises(ConfigError):
        parse_config(cfg)


def test_thermostat_only_config_needs_no_buzzer():
    cfg = parse_config(
        {"websocket_url": "ws://x/ws", "thermostats": {"21": {"name": "Living room"}}},
        base_dir=Path("/etc/wd"),
    )
    t = cfg.thermostats[21]
    assert (t.endpoint, t.min_setpoint, t.max_setpoint, t.setpoint_step) == (1, 5.5, 30.0, 0.5)
    assert cfg.buzzer is None and not cfg.nodes
    assert cfg.history_file == Path("/etc/wd/thermostat_history.jsonl")  # default, next to config


def test_history_can_be_disabled():
    cfg = parse_config(
        {"websocket_url": "ws://x", "thermostats": {"21": {}}, "thermostat_history_file": None}
    )
    assert cfg.history_file is None


def test_window_sensor_settings():
    cfg = parse_config({
        "websocket_url": "ws://x",
        "thermostats": {
            "21": {"window_sensors": [12, "13", 12]},
            "22": {"window_sensors": [14], "window_open_delay_seconds": 5,
                   "window_repeat_interval_seconds": 10},
            "23": {},
        },
    })
    a, b, c = cfg.thermostats[21], cfg.thermostats[22], cfg.thermostats[23]
    assert a.window_sensors == (12, 13)                       # ints, de-duplicated
    assert (a.window_open_delay, a.window_repeat_interval) == (20.0, 30.0)   # defaults
    assert (b.window_open_delay, b.window_repeat_interval) == (5.0, 10.0)
    assert c.window_sensors == ()
    # window sensors do not need to be buzzer sensors, nor a buzzer config
    assert cfg.buzzer is None and not cfg.nodes


def test_state_file_defaults():
    with_windows = parse_config(
        {"websocket_url": "ws://x", "thermostats": {"21": {"window_sensors": [12]}}}, base_dir=Path("/etc/wd")
    )
    assert with_windows.state_file == Path("/etc/wd/watchdog_state.json")
    no_windows = parse_config({"websocket_url": "ws://x", "thermostats": {"21": {}}})
    assert no_windows.state_file is None
    disabled = parse_config(
        {"websocket_url": "ws://x", "thermostats": {"21": {"window_sensors": [12]}}, "state_file": None}
    )
    assert disabled.state_file is None


def test_window_restore_setting_and_global_default():
    base = {"websocket_url": "ws://x"}
    # default: enabled
    assert parse_config({**base, "thermostats": {"1": {}}}).thermostats[1].window_restore is True
    # per thermostat
    cfg = parse_config({**base, "thermostats": {"1": {"window_restore_setpoint": False}, "2": {}}})
    assert (cfg.thermostats[1].window_restore, cfg.thermostats[2].window_restore) == (False, True)
    # global default, overridable per thermostat
    cfg = parse_config({**base, "default_window_restore_setpoint": False,
                        "thermostats": {"1": {}, "2": {"window_restore_setpoint": True}}})
    assert (cfg.thermostats[1].window_restore, cfg.thermostats[2].window_restore) == (False, True)


@pytest.mark.parametrize("bad", ["yes", 1, 0, None, "false"])
def test_window_restore_must_be_a_real_boolean(bad):
    with pytest.raises(ConfigError):
        parse_config({"websocket_url": "ws://x", "thermostats": {"1": {"window_restore_setpoint": bad}}})
    with pytest.raises(ConfigError):
        parse_config({"websocket_url": "ws://x", "default_window_restore_setpoint": bad,
                      "thermostats": {"1": {}}})


# ---------------------------------------------------------------- connection alert / history limits

def test_alerts_are_off_without_a_script():
    cfg = parse_config(BASE)
    assert (cfg.alert_script, cfg.connection_alert, cfg.node_offline_alert) == (None, None, None)


def test_script_enables_both_alerts_with_defaults():
    cfg = parse_config({**BASE, "alert_script": "/usr/local/bin/mail.sh"})
    assert cfg.alert_script.command == ("/usr/local/bin/mail.sh",) and cfg.alert_script.timeout == 60.0
    ca = cfg.connection_alert
    assert (ca.after, ca.max_sends, ca.repeat_interval) == (300.0, 1, 600.0)
    assert "{minutes}" in ca.message and "{url}" in ca.message and "restored after" in ca.restored_message
    no = cfg.node_offline_alert
    assert no.after == 900.0 and "{name}" in no.message and "back online" in no.restored_message


def test_each_alert_can_be_switched_off_separately():
    only_nodes = parse_config({**BASE, "alert_script": "/x", "connection_lost_alert_seconds": None})
    assert only_nodes.connection_alert is None and only_nodes.node_offline_alert is not None
    only_conn = parse_config({**BASE, "alert_script": "/x", "node_offline_alert_seconds": None})
    assert only_conn.connection_alert is not None and only_conn.node_offline_alert is None


def test_script_forms_overrides_and_old_key_names(tmp_path):
    cfg = parse_config(
        {**BASE, "alert_script": ["/opt/mail.sh", "--to", "me@example.com"],
         "alert_script_timeout_seconds": 10,
         "connection_lost_alert_seconds": 60, "connection_lost_message": "down {seconds}s {{ok}}",
         "connection_lost_max_sends": 2, "connection_lost_repeat_interval_seconds": 5,
         "node_offline_alert_seconds": 120, "node_offline_message": "{name} gone", "node_online_message": None}
    )
    assert cfg.alert_script.command == ("/opt/mail.sh", "--to", "me@example.com")
    assert cfg.alert_script.timeout == 10.0
    assert (cfg.connection_alert.after, cfg.connection_alert.max_sends) == (60.0, 2)
    assert cfg.node_offline_alert.after == 120.0 and cfg.node_offline_alert.restored_message is None

    old = parse_config({**BASE, "connection_lost_script": "/opt/old.sh", "connection_lost_script_timeout_seconds": 7})
    assert old.alert_script.command == ("/opt/old.sh",) and old.alert_script.timeout == 7.0

    # relative paths with a directory are relative to the config file; bare names stay for PATH lookup
    rel = parse_config({**BASE, "alert_script": ["./hooks/mail.sh", "x"]}, base_dir=tmp_path)
    assert rel.alert_script.command == (str(tmp_path / "hooks" / "mail.sh"), "x")
    bare = parse_config({**BASE, "alert_script": "sendmail-wrapper"}, base_dir=tmp_path)
    assert bare.alert_script.command == ("sendmail-wrapper",)


def test_alerts_work_without_a_buzzer():
    cfg = parse_config({"websocket_url": "ws://x", "thermostats": {"21": {}}, "alert_script": "/opt/mail.sh"})
    assert cfg.buzzer is None and cfg.connection_alert and cfg.node_offline_alert


@pytest.mark.parametrize("extra", [
    {"alert_script": ""},
    {"alert_script": []},
    {"alert_script": ["ok", 5]},
    {"alert_script": 7},
    {"alert_script": "/x", "alert_script_timeout_seconds": 0},
    {"alert_script": "/x", "connection_lost_alert_seconds": 0},
    {"alert_script": "/x", "connection_lost_alert_seconds": "soon"},
    {"alert_script": "/x", "connection_lost_max_sends": 0},
    {"alert_script": "/x", "connection_lost_message": ""},
    {"alert_script": "/x", "connection_lost_message": "oops {nope}"},
    {"alert_script": "/x", "connection_lost_message": "unbalanced {"},
    {"alert_script": "/x", "connection_lost_message": "wrong field {name}"},
    {"alert_script": "/x", "node_offline_alert_seconds": 0},
    {"alert_script": "/x", "node_offline_message": "uses {url}"},
    {"alert_script": "/x", "node_online_message": "unbalanced }"},
])
def test_invalid_alert_settings(extra):
    with pytest.raises(ConfigError):
        parse_config({**BASE, **extra})


@pytest.mark.parametrize("key", ["connection_lost_alert_seconds", "node_offline_alert_seconds"])
def test_alert_threshold_without_a_script_is_an_error(key):
    with pytest.raises(ConfigError, match="needs alert_script"):
        parse_config({**BASE, key: 60})


def test_old_buzzer_payload_setting_is_rejected_loudly():
    with pytest.raises(ConfigError, match="alert_script"):
        parse_config({**BASE, "connection_lost_payload": "LOST", "alert_script": "/x"})


def test_duplicate_node_ids_are_rejected():
    with pytest.raises(ConfigError, match="more than once"):
        parse_config({**BASE, "nodes": {"12": {"name": "a"}, "012": {"name": "b"}}})
    with pytest.raises(ConfigError, match="more than once"):
        parse_config({"websocket_url": "ws://x", "thermostats": {"7": {}, "07": {}}})


def test_history_rotation_settings():
    cfg = parse_config(BASE)
    assert (cfg.history_max_bytes, cfg.history_backups) == (10_000_000, 5)
    cfg = parse_config({**BASE, "thermostat_history_max_bytes": 0, "thermostat_history_backups": 2})
    assert (cfg.history_max_bytes, cfg.history_backups) == (0, 2)
    for bad in ({"thermostat_history_max_bytes": -1}, {"thermostat_history_backups": "3"}):
        with pytest.raises(ConfigError):
            parse_config({**BASE, **bad})


@pytest.mark.parametrize("name", ["history.csv", "history.CSV", "/var/lib/wd/h.csv"])
def test_csv_history_file_names_are_rejected_with_a_hint(name):
    with pytest.raises(ConfigError, match="JSON lines"):
        parse_config({"websocket_url": "ws://x", "thermostats": {"21": {}}, "thermostat_history_file": name})


def test_jsonl_history_is_the_default():
    cfg = parse_config({"websocket_url": "ws://x", "thermostats": {"21": {}}}, base_dir=Path("/etc/wd"))
    assert cfg.history_file == Path("/etc/wd/thermostat_history.jsonl")


def test_restored_message_default_override_and_disable():
    base = {**BASE, "alert_script": "/x"}
    assert "restored after {minutes}" in parse_config(base).connection_alert.restored_message
    custom = parse_config({**base, "connection_restored_message": "back {url}"}).connection_alert
    assert custom.restored_message == "back {url}"
    assert parse_config({**base, "connection_restored_message": None}).connection_alert.restored_message is None


@pytest.mark.parametrize("bad", ["", "oops {nope}", "unbalanced {", 5])
def test_invalid_restored_message(bad):
    with pytest.raises(ConfigError):
        parse_config({**BASE, "alert_script": "/x", "connection_restored_message": bad})


# ---------------------------------------------------------------- lights and remotes

LIGHT_CFG = {"websocket_url": "ws://x", "lights": {"40": {"name": "Living bulb"}}}


def remote_cfg(**remote):
    return {**LIGHT_CFG, "remotes": {"30": {"name": "Wheel", **remote}}}


def test_light_defaults_and_overrides():
    cfg = parse_config({"websocket_url": "ws://x", "lights": {"40": {"name": "L"},
                                                              "41": {"endpoint": 2, "min_kelvin": 2000, "max_kelvin": 6000}}})
    light = cfg.lights[40]
    assert (light.endpoint, light.min_kelvin, light.max_kelvin, light.name) == (1, 2200, 6500, "L")
    assert (cfg.lights[41].endpoint, cfg.lights[41].min_kelvin) == (2, 2000)


@pytest.mark.parametrize("light", [{"endpoint": -1}, {"min_kelvin": 6500, "max_kelvin": 2200}, {"min_kelvin": 10}, {"name": 5}])
def test_invalid_lights(light):
    with pytest.raises(ConfigError):
        parse_config({"websocket_url": "ws://x", "lights": {"40": light}})


def test_scroll_wheel_channels_use_three_endpoints_each():
    cfg = parse_config(remote_cfg(channels={"1": {"lights": [40]}, "3": {"lights": [40], "scroll": "color_temperature"}}))
    remote = cfg.remotes[30]
    assert [(w.up_endpoint, w.down_endpoint, w.mode) for w in remote.wheels] == [(1, 2, "brightness"), (7, 8, "color_temperature")]
    assert [b.endpoint for b in remote.buttons] == [3, 9]
    assert remote.buttons[0].actions == {"single": "toggle", "double": "next_color", "triple": "previous_color", "long": "none"}
    assert (remote.wheels[0].step_percent, remote.wheels[0].step_mireds) == (5.0, 15)


def test_scroll_direction_endpoints_and_actions_can_be_overridden():
    cfg = parse_config(remote_cfg(channels={
        "1": {"lights": ["40"], "scroll_reversed": True, "single": "on", "long": "brightness_up",
              "scroll_step_percent": 10},
        "2": {"lights": [40], "endpoints": {"scroll_up": 11, "scroll_down": 12, "press": 13}}}))
    one, two = cfg.remotes[30].wheels
    assert (one.up_endpoint, one.down_endpoint, one.step_percent) == (2, 1, 10.0)       # reversed
    assert (two.up_endpoint, two.down_endpoint) == (11, 12)
    assert cfg.remotes[30].buttons[0].actions["single"] == "on" and cfg.remotes[30].buttons[1].endpoint == 13


def test_dual_button_remote():
    cfg = parse_config(remote_cfg(type="dual_button", buttons={"1": {"lights": [40]}, "2": {"lights": [40], "endpoint": 5}}))
    remote = cfg.remotes[30]
    assert remote.wheels == () and [b.endpoint for b in remote.buttons] == [1, 5]
    assert remote.buttons[0].actions["single"] == "on" and remote.buttons[0].actions["long"] == "brightness_up"
    assert remote.buttons[1].actions["single"] == "off" and remote.buttons[1].actions["long"] == "brightness_down"


def test_default_presets_are_ikeas_four_whites_plus_three_colours():
    cfg = parse_config(remote_cfg(channels={"1": {"lights": [40]}}))
    presets = cfg.remotes[30].buttons[0].presets
    assert [p.kelvin for p in presets[:4]] == [2200, 2700, 4000, 6500]
    assert [p.rgb for p in presets[4:]] == [(255, 0, 0), (0, 255, 0), (0, 0, 255)]


def test_custom_presets_global_and_per_channel():
    cfg = parse_config({**remote_cfg(channels={
        "1": {"lights": [40]}, "2": {"lights": [40], "presets": [{"kelvin": 3000}]}}),
        "color_presets": [{"name": "warm", "kelvin": 2700}, {"name": "orange", "rgb": "#ff8800"}]})
    global_presets = cfg.remotes[30].buttons[0].presets
    assert [p.name for p in global_presets] == ["warm", "orange"]
    assert global_presets[1].rgb == (255, 136, 0)
    assert [p.kelvin for p in cfg.remotes[30].buttons[1].presets] == [3000]


@pytest.mark.parametrize("remote", [
    {},                                                                    # no channels
    {"channels": {"4": {"lights": [40]}}},                                 # only channels 1-3
    {"channels": {"1": {}}},                                               # no lights
    {"channels": {"1": {"lights": []}}},
    {"channels": {"1": {"lights": [99]}}},                                 # light not defined
    {"channels": {"1": {"lights": [40], "single": "explode"}}},            # unknown action
    {"channels": {"1": {"lights": [40], "scroll": "volume"}}},
    {"channels": {"1": {"lights": [40], "scroll_step_percent": 0}}},
    {"channels": {"1": {"lights": [40], "scroll_reversed": "yes"}}},
    {"channels": {"1": {"lights": [40], "endpoints": {"scroll_up": 1, "scroll_down": 1, "press": 3}}}},
    {"channels": {"1": {"lights": [40]}, "2": {"lights": [40], "endpoints": {"press": 3}}}},   # endpoint reused
    {"type": "joystick", "channels": {"1": {"lights": [40]}}},
    {"type": "dual_button", "buttons": {"3": {"lights": [40]}}},
    {"type": "dual_button"},
])
def test_invalid_remotes(remote):
    with pytest.raises(ConfigError):
        parse_config(remote_cfg(**remote))


@pytest.mark.parametrize("presets", [[], "warm", [{"kelvin": 2700, "rgb": "#ffffff"}], [{}], [{"rgb": "red"}], [{"kelvin": 5}]])
def test_invalid_presets(presets):
    with pytest.raises(ConfigError):
        parse_config({**LIGHT_CFG, "color_presets": presets})


def test_node_ids_must_be_unique_across_device_kinds():
    with pytest.raises(ConfigError, match="both light and remote"):
        parse_config({**LIGHT_CFG, "remotes": {"40": {"channels": {"1": {"lights": [40]}}}}})
    with pytest.raises(ConfigError, match="both thermostat and light"):
        parse_config({**LIGHT_CFG, "thermostats": {"40": {}}})
    with pytest.raises(ConfigError, match="more than once"):
        parse_config({"websocket_url": "ws://x", "lights": {"40": {}, "040": {}}})


def test_a_config_with_only_lights_and_remotes_is_valid_and_needs_no_buzzer():
    cfg = parse_config(remote_cfg(channels={"1": {"lights": [40]}}))
    assert cfg.buzzer is None and not cfg.nodes and 30 in cfg.remotes


# ---------------------------------------------------------------- plugs

PLUG_CFG = {"websocket_url": "ws://x", "plugs": {"50": {"name": "Garden"}}}


def test_plug_defaults_and_history_settings(tmp_path):
    cfg = parse_config(PLUG_CFG, base_dir=tmp_path)
    plug = cfg.plugs[50]
    assert (plug.name, plug.endpoint, plug.label) == ("Garden", 1, "Plug 50 (Garden)")
    assert cfg.plug_history_file == tmp_path / "plug_history.jsonl" and cfg.plug_history_min_interval == 60.0
    assert cfg.history_file is None                                  # no thermostats: no thermostat history
    assert cfg.buzzer is None and not cfg.nodes


def test_plug_history_can_be_disabled_or_moved_and_csv_is_rejected():
    assert parse_config({**PLUG_CFG, "plug_history_file": None}).plug_history_file is None
    assert parse_config({**PLUG_CFG, "plug_history_file": "/var/p.jsonl"}).plug_history_file.name == "p.jsonl"
    with pytest.raises(ConfigError, match="JSON lines"):
        parse_config({**PLUG_CFG, "plug_history_file": "plugs.csv"})
    no_plugs = parse_config({"websocket_url": "ws://x", "thermostats": {"1": {}}})
    assert no_plugs.plug_history_file is None                        # nothing to record without plugs


@pytest.mark.parametrize("plug", [{"endpoint": -1}, {"endpoint": "x"}, {"name": 5}])
def test_invalid_plugs(plug):
    with pytest.raises(ConfigError):
        parse_config({"websocket_url": "ws://x", "plugs": {"50": plug}})


def test_duplicate_plug_ids_and_clashes_with_other_devices():
    with pytest.raises(ConfigError, match="more than once"):
        parse_config({"websocket_url": "ws://x", "plugs": {"50": {}, "050": {}}})
    with pytest.raises(ConfigError, match="both light and plug"):
        parse_config({"websocket_url": "ws://x", "lights": {"50": {}}, "plugs": {"50": {}}})
    with pytest.raises(ConfigError, match="both plug and remote"):
        parse_config({**PLUG_CFG, "remotes": {"50": {"channels": {"1": {"plugs": [50]}}}}})


def test_history_rotation_keys_are_shared_and_the_old_thermostat_names_still_work():
    cfg = parse_config({**PLUG_CFG, "history_max_bytes": 1000, "history_backups": 2})
    assert (cfg.history_max_bytes, cfg.history_backups) == (1000, 2)
    old = parse_config({**PLUG_CFG, "thermostat_history_max_bytes": 5, "thermostat_history_backups": 1})
    assert (old.history_max_bytes, old.history_backups) == (5, 1)
    new_wins = parse_config({**PLUG_CFG, "history_backups": 3, "thermostat_history_backups": 1})
    assert new_wins.history_backups == 3


@pytest.mark.parametrize("remote", [
    {"channels": {"1": {"plugs": [99]}}},                       # plug not defined
    {"channels": {"1": {"plugs": []}}},                          # nothing to control
    {"channels": {"1": {"plugs": "50"}}},
    {"channels": {"1": {"plugs": [True]}}},
])
def test_invalid_plug_references_in_remotes(remote):
    with pytest.raises(ConfigError):
        parse_config({**PLUG_CFG, "remotes": {"30": remote}})


def test_a_channel_may_control_plugs_alone_or_together_with_lights():
    cfg = parse_config({**PLUG_CFG, "lights": {"40": {}}, "remotes": {"30": {"channels": {
        "1": {"plugs": [50]}, "2": {"lights": [40], "plugs": ["50"]}}}}})
    remote = cfg.remotes[30]
    assert [(b.lights, b.plugs) for b in remote.buttons] == [((), (50,)), ((40,), (50,))]
    assert [(w.lights, w.plugs) for w in remote.wheels] == [((), (50,)), ((40,), (50,))]


def test_dual_button_can_control_a_plug():
    cfg = parse_config({**PLUG_CFG, "remotes": {"30": {"type": "dual_button",
                                                       "buttons": {"1": {"plugs": [50]}, "2": {"plugs": [50]}}}}})
    assert [b.plugs for b in cfg.remotes[30].buttons] == [(50,), (50,)]
