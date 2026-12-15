# matter-watchdog

Watches Matter door/window sensors via matterjs-server and sounds a TCP buzzer if one stays open too long.
Traces and controls Matter thermostats (IKEA LILJEBAGGE), lowers them while windows are open, controls lights
(IKEA KAJPLATS) and smart plugs (IKEA TOFSMYGGA) from a remote (IKEA BILRESA), records the plugs' power and energy,
and e-mails you (via your own script) when matterjs-server or a device goes offline.

    python -m venv .venv && .venv/bin/pip install -e .          # Python 3.11+
    cp config.example.json config.json
    matter-watchdog --config config.json                        # run the daemon  (or: python -m matter_watchdog)

    matter-watchdog --config config.json thermostat status
    matter-watchdog --config config.json thermostat set 21 20.5
    matter-watchdog --config config.json thermostat history 21 --since 7d [--csv] [--metric temperature]

    matter-watchdog --config config.json light status | on 40 | off 40 | toggle 40
    matter-watchdog --config config.json light set 40 --brightness 40 --kelvin 2700        (or --rgb ff8800)
    matter-watchdog --config config.json plug status | on 50 | off 50 | toggle 50
    matter-watchdog --config config.json plug history 50 --since 7d [--metric power_w] [--csv]
    matter-watchdog --config config.json remote monitor [--node 30] [--duration 60]

Tests: `pip install -e ".[dev]" && pytest` (add `-n auto` with `pip install pytest-xdist` to run in parallel, ~6 s).
Checks: `ruff check matter_watchdog && mypy matter_watchdog` (both clean).

## Sensor alarms (buzzer)
- Sensor open for `alert_timeout_seconds` -> send payload up to `max_tcp_sends` times, `tcp_repeat_interval_seconds` apart.
- Closing the sensor cancels its alarm. Open->close within `alarm_cancel_window_seconds` cancels **all** active alarms.
- `no_alarm_between: ["HH:MM","HH:MM"]` delays alerts/sends until the quiet window ends (may cross midnight;
  re-checked against the wall clock every 60 s, so DST changes cannot delay an alarm).

## Thermostats

    "thermostats": { "21": { "name": "Living room", "endpoint": 1, "min_setpoint": 5.5, "max_setpoint": 30,
                             "setpoint_step": 0.5 } },
    "thermostat_history_file": "thermostat_history.jsonl",       // relative to config.json; null disables
    "thermostat_history_min_interval_seconds": 60,               // throttle for temperature / heating demand
    "history_max_bytes": 10000000,                               // rotate at this size; 0 = never (also for plug history)
    "history_backups": 5                                         // rotated files kept

- **Tracing:** every change is logged and appended to the **JSON-lines** history file (one object per line:
  `ts, node_id, name, metric, value`). Metrics: `temperature`, `heating_setpoint`, `system_mode`, `heating_demand`.
  Setpoint/mode changes are always recorded. Temperature and heating demand change constantly, so they are recorded
  at most once per interval; a reading held back is still written when the interval ends (and on shutdown), so a
  steady value is never shown stale. A baseline is written at startup.
- **Rotation:** at `history_max_bytes` the file becomes `thermostat_history.1.jsonl` (newest) ... `.N.jsonl`
  (oldest); `thermostat history` reads across all of them. `--csv` prints the result as CSV for spreadsheets.
  (A `.csv` file name in the config is rejected: the file is JSON lines.)
- **Setting:** `thermostat set NODE CELSIUS` writes `OccupiedHeatingSetpoint` (cluster 0x0201, attr 0x12, 0.01 degC).
  Validated against `min/max_setpoint` (defaults 5.5-30 degC, the LILJEBAGGE's range) *and* the limits the device
  reports, rounded to `setpoint_step` (default 0.5, halves round up). The CLI talks to matterjs-server directly,
  so it works while the daemon runs. `thermostat status` shows OFFLINE for devices the server cannot reach.

### Window-open handling

    "21": { "name": "Living room",
            "window_sensors": [12, 13],
            "window_open_delay_seconds": 20,        // default 20
            "window_repeat_interval_seconds": 30,   // default 30, must be > 0
            "window_restore_setpoint": true }       // default true (global: "default_window_restore_setpoint")

- A window counts as open when **any** assigned sensor is open. After `window_open_delay_seconds` the current
  setpoint is remembered, the thermostat is set to its **minimum temperature** (the stricter of `min_setpoint` and
  the device's own minimum) and that command is repeated every `window_repeat_interval_seconds`.
- When **all** assigned sensors are closed, repetition stops and the remembered setpoint is written back (retried
  until it succeeds, or until a window opens again; the original value is never overwritten by the lowered one).
  `window_restore_setpoint: false` turns off only this write-back (lowering stays). Needs a daemon restart to change.
- Closed within the delay: nothing was changed, nothing is restored. Unknown previous setpoint: lowered, not restored
  (warning logged). A saved value outside the configured range is dropped with an error instead of retried forever.
- The remembered setpoint is saved in `state_file` (default `watchdog_state.json` next to `config.json`; `null` =
  memory only), so a **daemon restart while a window is open** still restores the original value afterwards.
- A sensor may serve several thermostats; window sensors need not be buzzer sensors (`nodes`).

## Lights, plugs and the remote (KAJPLATS, TOFSMYGGA, BILRESA)

    "lights": { "40": { "name": "Living room bulb" } },                  // KAJPLATS: min_kelvin 2200, max_kelvin 6500, endpoint 1
    "plugs":  { "50": { "name": "Garden plug" } },                       // TOFSMYGGA: endpoint 1
    "remotes": { "30": { "name": "Living room remote", "channels": {
        "1": { "lights": [40] },                                        // channel 1: scroll = brightness, press = toggle ...
        "2": { "lights": [40], "plugs": [50], "scroll": "color_temperature" },
        "3": { "plugs": [50] }                                          // a channel may control only plugs
    } } }

**How the remote controls things:** the BILRESA does not talk to the devices. matterjs-server forwards its button
events and the daemon commands the lights and plugs itself - this works without Matter bindings (direct remote-to-bulb
bindings are reported to be unreliable) and on any controller. The remote is a battery device on Thread, so scroll
steps can arrive in bursts and presses can lag a little.

**BILRESA scroll wheel** (3 channels; each channel = 3 Matter switch endpoints: scroll one way, scroll the other
way, press; by default channel *c* uses endpoints 3c-2, 3c-1, 3c):

| Gesture | Default action | Setting |
|---|---|---|
| scroll | brightness up/down (`scroll: "brightness"`), or colour temperature (`"color_temperature"`, up = cooler) | `scroll_step_percent` (5), `scroll_step_mireds` (15) |
| single press | toggle | `single` |
| double press | next colour preset | `double` |
| triple press | previous colour preset | `triple` |
| long press | nothing | `long` |

Actions: `toggle`, `on`, `off`, `brightness_up`, `brightness_down`, `warmer`, `cooler`, `next_color`, `previous_color`, `none`.
A long press with a dimming action (`brightness_up/down`, `warmer`, `cooler`) repeats while the button is held.
The single press arrives about a second after the click - the remote waits to see whether a double press follows.
For the **two-button BILRESA** use `"type": "dual_button", "buttons": {"1": {...}, "2": {...}}` (defaults: button 1 = on / hold
= brighter, button 2 = off / hold = dimmer).

- **Scrolling is exact:** every notch is applied once - the wheel reports a running count, and missed intermediate
  reports are made up from the final total. Dimming never switches a light off (it stops at the minimum); brightening
  switches it on.
- **Toggle acts on the group:** with several devices on a channel, a press turns everything off if anything is on,
  otherwise everything on - a mixed group does not stay mixed. Brightness and colour only affect lights; plugs follow
  on/off/toggle.
- **Colour presets** (`next_color` / `previous_color`): by default IKEA's four whites (2200, 2700, 4000, 6500 K) then red,
  green, blue. Override globally with `"color_presets": [{"name": "warm", "kelvin": 2700}, {"name": "orange", "rgb": "#ff8800"}]`
  or per channel with `"presets"`.
- **Find your remote's real endpoints:** `remote monitor` prints every button event and which configured control it is
  (`[scroll UP (brightness)]`, `[press button]`, `[endpoint not used in the config]`). If scrolling dims in the wrong
  direction, set `"scroll_reversed": true`; if endpoints differ, set `"endpoints": {"scroll_up": 1, "scroll_down": 2, "press": 3}`.
- Events carry a number per device; replays (e.g. after a reconnect) are ignored.

**KAJPLATS bulb:** OnOff, LevelControl and ColorControl; white range 2200-6500 K (limits the bulb reports narrow it
further). `light set` / `light status` for direct control; the bulb is also a watched device (offline alerts).

**TOFSMYGGA outdoor plug** (Matter over Thread, energy monitoring): switch it with `plug on/off/toggle` or a remote.
`plug status` shows state, power, voltage, current and cumulative energy; the daemon records them to the plug history:

    "plug_history_file": "plug_history.jsonl",        // default when plugs exist; null = off
    "plug_history_min_interval_seconds": 60,          // power / voltage / current / energy: at most once per interval

On/off changes are always recorded (metric `on`, 1/0); measurements (`power_w`, `voltage_v`, `current_a`, `energy_kwh`) are
throttled like thermostat readings (the last reading before a quiet stretch is still written). `plug history` prints it,
`--csv` for spreadsheets. The shared rotation settings are `history_max_bytes` / `history_backups` (the older
`thermostat_history_*` names still work). Readings the plug does not report show as `-`. IKEA has fixed measurement
errors in firmware updates of its sibling plugs, so keep the firmware current and compare with a meter before relying on the values.
The EU TOFSMYGGA has one outlet; set `"endpoint"` if yours reports it elsewhere. Plugs are watched devices too.

## Alerts by e-mail script (connection lost / device offline)

One external program sends all alert e-mails. It is run **directly, not through a shell**, with the text as its
**last argument**: `<alert_script...> "<message>"` - quotes, `$(...)`, newlines in the text cannot be interpreted as
commands. To pass options use the list form; a plain string is only the program path.

    "alert_script": ["/opt/scripts/send-mail.sh", "--to", "me@example.com"],
    "alert_script_timeout_seconds": 60,          // a hung script is killed

    // matterjs-server unreachable (the watchdog is blind). Placeholders: {seconds} {minutes} {url}
    "connection_lost_alert_seconds": 300,        // null = off
    "connection_lost_message": "matter-watchdog: {url} unreachable for {minutes} minutes - NOT watching anything.",
    "connection_restored_message": "matter-watchdog: {url} is back after {minutes} minutes.",   // null = off
    "connection_lost_max_sends": 1,              // >1 repeats the "lost" mail ...
    "connection_lost_repeat_interval_seconds": 600,   // ... this many seconds apart while still down

    // a watched device (alarm sensor, window sensor, thermostat) goes offline: dead battery, Thread problem ...
    // Placeholders: {name} {node_id} {seconds} {minutes}
    "node_offline_alert_seconds": 900,           // null = off
    "node_offline_message": "matter-watchdog: {name} (node {node_id}) offline for {minutes} minutes.",
    "node_online_message": "matter-watchdog: {name} (node {node_id}) is back online.",           // null = off

- Both alerts are **on whenever `alert_script` is set** (each can be switched off with `null`); without a script
  nothing is sent, and a threshold without a script is a config error. No buzzer involved - thermostat-only configs work.
- A "restored" mail is only sent if the matching "lost" mail was sent, and in the right order even if the device or
  link returns while the first mail is still being sent. Short blips stay completely silent.
- While the websocket is down the devices' state is unknown: countdowns for devices are suspended (the connection
  alert covers that); after reconnecting the fresh state settles everything.
- Paths with a directory are relative to `config.json`; bare names are looked up on `PATH`. A missing script is
  logged as an ERROR at startup. Quiet hours do not apply to these alerts.
- Older key names `connection_lost_script` / `connection_lost_script_timeout_seconds` still work. `connection_lost_payload`
  (buzzer-based) is rejected with a pointer to `alert_script`.

## Running as a service
`deploy/matter-watchdog.service` is a systemd unit with `Restart=always` (adjust paths/user; instructions in its header).
Shuts down cleanly on SIGTERM. Every event handler is isolated (`dispatch.py`): a bug in one handler or one odd
websocket frame is logged with a traceback and the daemon keeps running; a failing reader is logged and triggers a reconnect.

## Architecture

    cli.py ─ app.py (builds and wires the components, signals)
              ├─ dispatch.py     routes events to handlers, isolates handler failures
              ├─ client.py       Connection (request/response + events), MatterClient (reconnect, resync)
              │    └─ protocol.py   wire format -> SensorEvent / AttributeUpdate / NodeAvailability
              ├─ alarm.py        AlarmManager: timers, repeats, cancel gesture, quiet hours   (buzzer)
              ├─ thermostat.py   ThermostatTracker (state), ThermostatService (validated writes)
              │    ├─ history_recorder.py  throttling of constantly-changing readings
              │    └─ history.py           JSONL store with rotation
              ├─ lights.py / plugs.py  LightTracker + LightService (KAJPLATS), PlugTracker + PlugService (TOFSMYGGA)
              │    └─ commands.py       device_command helper shared by both
              ├─ remote_control.py  RemoteController: BILRESA button events -> light / plug commands
              ├─ window_control.py  lower setpoint while windows are open, restore afterwards
              │    └─ state_store.py       remembers the pre-window setpoint (JSON, survives restarts)
              ├─ outage_alerts.py   grace period -> "lost" mail -> "restored" mail (shared)
              │    ├─ connection_monitor.py  the websocket as one outage
              │    └─ availability.py        one outage per offline device
              ├─ notifier.py     TcpBuzzerNotifier (alarms), ScriptNotifier (e-mail script)
              ├─ tasks.py        KeyedTasks: one background task per key (used by alarm, window, alerts)
              └─ config.py / device_config.py / validation.py   JSON -> immutable dataclasses, validated once

Domain modules (`alarm`, `thermostat`, `window_control`, `outage_alerts`) know nothing about websockets or sockets and
are tested with fakes and fake clocks; `tests/` also has end-to-end tests against a mock matterjs-server.

## Assumptions to verify against your matterjs-server
The wire format is the python-matter-server contract that matterjs-server implements (schema 11+; checked against its
`websockets_api.md`): `attribute_updated` as `[node_id, "ep/cluster/attr", value]`; `node_added`/`node_updated` carrying
a node with `available` and `attributes`; `start_listening`/`get_nodes` returning such nodes; `write_attribute` taking
`node_id`, `attribute_path`, `value`. After a server restart a node is unavailable until its first report, whose
values then arrive in a `node_updated` - handled (stale cached values of unavailable nodes are ignored). Tested against
a mock server, not against real hardware. Run with `--log-level DEBUG` if something doesn't show up.

**Remote, bulb and plug specifics to verify on real hardware** (checked against the matterjs-server docs and community
reports, not against your devices): the BILRESA's endpoint numbering and scroll direction (use `remote monitor`); that scroll
reports follow the InitialPress / MultiPressOngoing / MultiPressComplete pattern described above; the bulb's and plug's command
names (`On`, `Off`, `Toggle`, `StepWithOnOff`, `MoveToColorTemperature`, `MoveToColor`, ... - the names Home Assistant's Matter
integration sends); and that the plug reports the Matter 1.3 power (0x0090) and energy (0x0091) clusters.

## Changes vs. the original script
`--config` flag; `max_tcp_sends` >= 1; ASCII payloads; field-level config errors; reconnect backoff 1-30 s; SIGTERM
handled; cancellable async TCP sends; full state re-sync after every reconnect (snapshots never count as a cancel
gesture); sensor updates matched by attribute path, so other boolean attributes (OnOff ...) can no longer be mistaken
for a door state (frames without a path still use the old tolerant parser).
