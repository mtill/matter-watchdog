# matter-watchdog

Watches Matter door/window sensors via matterjs-server and sounds a TCP buzzer if one stays open too long.
Traces and controls Matter thermostats (IKEA LILJEBAGGE), lowers them while windows are open, controls lights
(IKEA KAJPLATS) and smart plugs (IKEA TOFSMYGGA) from a remote (IKEA BILRESA),
and e-mails you (via your own script) when matterjs-server or a device goes offline.

    python -m venv .venv && .venv/bin/pip install -e .          # Python 3.11+
    cp config.example.json config.json
    matter-watchdog --config config.json                        # run the daemon  (or: python -m matter_watchdog)

    matter-watchdog --config config.json thermostat status
    matter-watchdog --config config.json thermostat set 21 20.5

    matter-watchdog --config config.json light status | on 40 | off 40 | toggle 40
    matter-watchdog --config config.json light set 40 --brightness 40 --kelvin 2700        (or --rgb ff8800)
    matter-watchdog --config config.json plug status | on 50 | off 50 | toggle 50
    matter-watchdog --config config.json remote monitor [--node 30] [--duration 60]

Tests: `pip install -e ".[dev]" && pytest` (`tests/test_config_format.py` covers the config format) (add `-n auto` with `pip install pytest-xdist` to run in parallel, ~6 s).
Checks: `ruff check matter_watchdog && mypy matter_watchdog` (both clean).

## Configuration

The daemon and the CLI read one JSON file (`--config`, default `config.json`); `config.example.json` shows every
section. Conventions:

- **Devices are lists of objects, identified by `node_id`** (the Matter node id, a positive integer, unique across all
  device sections). Every device has an optional `name`, and `endpoint` where it matters (default 1).
- **Related settings are grouped** in sub-objects (`setpoint`, `window`, `kelvin`, `scroll`, `press`, ...); durations
  are in seconds and say so in the key name (`..._seconds`).
- **Unknown keys are an error** (with a "did you mean" hint), so a typo can never silently fall back to a default.
  The flat format used by earlier versions is rejected with a pointer to this section - there is no automatic migration.
- Relative paths (`state_file`, `alerts.script` with a directory part) are relative to the config file.

| Section | Purpose |
|---|---|
| `server` | `url`: the matterjs-server websocket (required) |
| `buzzer` | TCP buzzer: `host`, `port`, `cancel_window_seconds`, `defaults` for sensors (required with `sensors`) |
| `sensors` | door/window contact sensors that sound the buzzer |
| `thermostats` | thermostats: setpoint limits, window-open handling |
| `lights`, `plugs` | KAJPLATS bulbs, TOFSMYGGA plugs (plugs can also be switched off while a window is open) |
| `remotes`, `color_presets` | BILRESA remotes and the colour presets they cycle through |
| `alerts` | e-mail script for "connection lost" / "device offline" |
| `state_file` | where the pre-window setpoint / plug state is remembered |

At least one of `sensors`, `thermostats`, `lights`, `plugs`, `remotes` is needed; the buzzer is only required for sensors.

## Sensor alarms (buzzer)

    "buzzer":  { "host": "192.168.1.50", "port": 9000,
                 "cancel_window_seconds": 2,                  // default 2
                 "defaults": { "payload": "ALARM",            // ASCII; payload and max_sends have no built-in default
                               "alert_timeout_seconds": 45,   // default 45
                               "max_sends": 3,                // >= 1
                               "repeat_interval_seconds": 60 } },   // default 60
    "sensors": [ { "node_id": 12, "name": "Front door" },
                 { "node_id": 13, "name": "Bedroom window", "alert_timeout_seconds": 120,
                   "quiet_hours": ["22:00", "07:00"] },
                 { "node_id": 14, "name": "Kitchen window",
                   "evening_warning": { "times": ["21:00", "23:30"] },
                   "winter_alert": { "months": [11, 12, 1, 2, 3], "timeout_seconds": 600 } } ]

- Sensor open for `alert_timeout_seconds` -> send `payload` up to `max_sends` times, `repeat_interval_seconds` apart.
- `"alert_timeout_seconds": null` switches the alert off for that sensor (or, in `buzzer.defaults`, for all sensors that
  don't set their own value). Such a sensor is ignored by the buzzer entirely - it also doesn't take part in the
  open/close cancel gesture - but still works as a window sensor for thermostats and plugs.
  Any of these four settings can be given per sensor; `buzzer.defaults` fills in the rest.
- Closing the sensor cancels its alarm. Open->close within `cancel_window_seconds` cancels **all** active alarms.
- **Evening warning** (`evening_warning`, optional): `{ "times": ["HH:MM", ...] }`. At each of these times of day
  (local time of the machine running the daemon) a sensor that is **still open** sounds the buzzer: `payload` up to
  `max_sends` times, `repeat_interval_seconds` apart, stopping as soon as the sensor closes. A closed sensor stays
  silent. Use it to be reminded at bedtime about a window that was left open during the day.
  - It is independent of `alert_timeout_seconds`: a sensor with `"alert_timeout_seconds": null` still gets its evening
    warning (and such a sensor is then no longer "ignored by the buzzer entirely").
  - Only a sensor that is open at that moment counts. If its normal open-too-long alarm is still running for that
    sensor (already buzzing, or about to), the evening warning is skipped so the buzzer is not triggered twice.
    If the state of the sensor is not known yet (right after a daemon start), nothing is sent.
  - `quiet_hours` apply to it too, so pick times outside them (a warning due inside quiet hours is held back until they end).
  - Can be set in `buzzer.defaults` for all sensors; `"evening_warning": null` switches it off for one sensor.
  - Checked against the wall clock every 30 s, so DST changes cannot make a time fire late or twice. Needs a daemon restart to change.
- `quiet_hours: ["HH:MM","HH:MM"]` delays alerts/sends until the quiet window ends (may cross midnight;
  re-checked against the wall clock every 60 s, so DST changes cannot delay an alarm).

- **Winter alert** (`winter_alert`, optional, per sensor or in `buzzer.defaults`):
  `{ "months": [11, 12, 1, 2, 3], "timeout_seconds": 600 }` (months 1-12). The buzzer sounds when the sensor has been
  open for `timeout_seconds` **and that moment falls in one of the listed months** (local date of the machine running
  the daemon). In the other months this alert stays silent.
  - It is independent of `alert_timeout_seconds` (use `null` there if the winter alert is the only one you want, or a
    longer normal timeout as a second stage). The month is checked once, when the time is up.
  - It sounds once per opening (`payload` / `max_sends` / `repeat_interval_seconds` / `quiet_hours` as usual) and is
    skipped if the normal alarm has already sounded for that opening. Closing the sensor or the cancel gesture cancels it.
  - `"winter_alert": null` switches it off for one sensor. Needs a daemon restart to change.

## Thermostats

    "thermostats": [ { "node_id": 21, "name": "Living room", "endpoint": 1,
                       "setpoint": { "min": 5.5, "max": 30, "step": 0.5 } } ]

- **Tracing:** every change of temperature, setpoint, mode and heating demand is logged (INFO).
- **Setting:** `thermostat set NODE CELSIUS` writes `OccupiedHeatingSetpoint` (cluster 0x0201, attr 0x12, 0.01 degC).
  Validated against `setpoint.min/max` (defaults 5.5-30 degC, the LILJEBAGGE's range) *and* the limits the device
  reports, rounded to `setpoint.step` (default 0.5, halves round up). The CLI talks to matterjs-server directly,
  so it works while the daemon runs. `thermostat status` shows OFFLINE for devices the server cannot reach.

### Defaults per device type

    "defaults": { "thermostats": { "setpoint": { "max": 25 }, "window": { "open_delay_seconds": 20 } },
                  "lights":      { "kelvin": { "min": 2200, "max": 6500 } },
                  "plugs":       { "window": { "restore_state": true }, "schedule": [ { "time": "23:00", "on": false } ] } }

- Optional. Every `thermostats` / `lights` / `plugs` entry starts from the matching block and overrides it. Any
  per-device setting can have a default except `node_id` and `name`.
- Objects merge key by key (a thermostat with `"window": { "sensors": [12] }` still gets the default
  `open_delay_seconds`); lists such as `schedule` or `window.sensors` are replaced as a whole.

### Schedule

    { "node_id": 21, "name": "Living room",
      "schedule": [ { "time": "20:00", "setpoint": 5.5 },
                    { "time": "06:00", "setpoint": 18 } ] }

- Per thermostat, every entry sets the heating setpoint to `setpoint` every day at `time` (`HH:MM`, local time of the
  machine running the daemon). Entries need unique times and a setpoint within `setpoint.min/max`; rounded to
  `setpoint.step` like any other write. Without `schedule`, nothing is scheduled. Needs a daemon restart to change.
- Nothing is applied at daemon start; the thermostat keeps its setpoint until the next entry is due. A failed write
  is retried every 30 s until it succeeds or a newer entry becomes due.
- Window open at that moment: the thermostat is not touched; the scheduled value replaces the remembered setpoint, so
  it is what gets restored when the windows close (with `restore_setpoint: false` it is written right away). If the
  schedule changes the remembered value while the restore is being written, the newer value is written right after.
- Our own writes are trusted for 15 s over the device's last report, so a window opening right after a write remembers
  the value just written, not the stale one.

### Schedule for lights and plugs

    { "node_id": 40, "name": "Living room bulb",
      "schedule": [ { "time": "07:00", "brightness_percent": 80, "kelvin": 4000 },
                    { "time": "20:00", "rgb": "#ff8800" },
                    { "time": "23:00", "on": false } ] }
    { "node_id": 50, "name": "Garden plug",
      "schedule": [ { "time": "07:00", "on": true }, { "time": "22:00", "on": false } ] }

- Same rules as the thermostat schedule: every day at `time` (`HH:MM`, local time), unique times, nothing applied at
  daemon start, failed commands retried every 30 s until a newer entry is due, restart needed to change.
- Plug entry: `"on": true` or `false` (required).
- Light entry: `"on": false` switches off; otherwise the light is switched on, optionally with `brightness_percent`
  (1-100) and/or a colour (`kelvin` within the light's range, or `rgb`) - the same fields as `default`. `{ "time": "06:00" }`
  alone just switches on. `"on": false` cannot be combined with brightness or colour.
- Plug with an open window (or waiting to be switched on again): a scheduled "on" is remembered and happens when the
  windows close, even if the plug was already off; a scheduled "off" cancels that. With `restore_state: false` a
  scheduled "on" is skipped while a window is open. Lights have no window handling.

### Window-open handling

    { "node_id": 21, "name": "Living room",
      "window": { "sensors": [12, 13],
                  "open_delay_seconds": 20,        // default 20
                  "repeat_interval_seconds": 30,   // default 30, must be > 0
                  "restore_setpoint": true } }     // default true

- A window counts as open when **any** sensor in `window.sensors` is open. After `open_delay_seconds` the current
  setpoint is remembered, the thermostat is set to its **minimum temperature** (the stricter of `setpoint.min` and
  the device's own minimum) and that command is repeated every `repeat_interval_seconds`.
- When **all** assigned sensors are closed, repetition stops and the remembered setpoint is written back (retried
  until it succeeds, or until a window opens again; the original value is never overwritten by the lowered one).
  `restore_setpoint: false` turns off only this write-back (lowering stays). Needs a daemon restart to change.
- Closed within the delay: nothing was changed, nothing is restored. Unknown previous setpoint: lowered, not restored
  (warning logged). A saved value outside the configured range is dropped with an error instead of retried forever.
- The remembered setpoint is saved in `state_file` (default `watchdog_state.json` next to `config.json` when any
  thermostat or plug has window sensors; `null` = memory only), so a **daemon restart while a window is open** still restores
  the original value afterwards.
- A sensor may serve several thermostats; window sensors need not be buzzer `sensors` (any contact sensor node works).

### Switching a plug off while a window is open

    { "node_id": 50, "name": "Garden plug",
      "window": { "sensors": [12],
                  "open_delay_seconds": 20,        // default 20
                  "repeat_interval_seconds": 30,   // default 30, must be > 0
                  "restore_state": true } }        // default true

Works like the thermostat handling above (same `window` keys, `restore_state` instead of `restore_setpoint`):

- A window counts as open when **any** sensor in `window.sensors` is open. After `open_delay_seconds` the plug is
  switched **off**, and that command is repeated every `repeat_interval_seconds` - so a plug switched on by hand
  (or by a remote) while the window is open is switched off again within one interval.
- When **all** sensors are closed, repetition stops and - if the plug **was on** when it was switched off - it is
  switched on again (retried until it succeeds, or until a window opens again). A plug that was already off stays off.
  `restore_state: false` turns off only the switching back on. Needs a daemon restart to change.
- Closed within the delay: nothing was changed. Unknown plug state at that moment: switched off, not switched on
  again (warning logged).
- "Was on" is saved in `state_file` too, so a daemon restart while a window is open still switches the plug on afterwards.
- A sensor may serve several thermostats and plugs at once; window sensors need not be buzzer `sensors`.

## Lights, plugs and the remote (KAJPLATS, TOFSMYGGA, BILRESA)

    "lights": [ { "node_id": 40, "name": "Living room bulb" } ],         // KAJPLATS: kelvin {min 2200, max 6500}, endpoint 1
    "plugs":  [ { "node_id": 50, "name": "Garden plug" } ],              // TOFSMYGGA: endpoint 1
    "remotes": [ { "node_id": 30, "name": "Living room remote", "type": "scroll_wheel", "channels": [
        { "channel": 1, "lights": [40] },                                // scroll = brightness, press = toggle ...
        { "channel": 2, "lights": [40], "plugs": [50], "scroll": { "mode": "color_temperature" } },
        { "channel": 3, "plugs": [50] }                                  // a channel may control only plugs
    ] } ]

**How the remote controls things:** the BILRESA does not talk to the devices. matterjs-server forwards its button
events and the daemon commands the lights and plugs itself - this works without Matter bindings (direct remote-to-bulb
bindings are reported to be unreliable) and on any controller. The remote is a battery device on Thread, so scroll
steps can arrive in bursts and presses can lag a little.

**BILRESA scroll wheel** (3 channels; each channel = 3 Matter switch endpoints: scroll one way, scroll the other
way, press; by default channel *c* uses endpoints 3c-2, 3c-1, 3c):

| Gesture | Default action | Setting |
|---|---|---|
| scroll | brightness up/down (`scroll.mode: "brightness"`), or colour temperature (`"color_temperature"`, up = cooler) | `scroll.step_percent` (5), `scroll.step_mireds` (15) |
| single press | toggle | `press.single` |
| double press | next colour preset | `press.double` |
| triple press | previous colour preset | `press.triple` |
| long press | nothing | `press.long` |

Actions: `toggle`, `on`, `off`, `brightness_up`, `brightness_down`, `warmer`, `cooler`, `next_color`, `previous_color`, `reset`, `none`.
A long press with a dimming action (`brightness_up/down`, `warmer`, `cooler`) keeps dimming while the button is held.
How is set per channel/button with `hold`:

    "hold": { "mode": "step",                    // "step" (default) or "move"
              "rate_percent_per_second": 40 }    // "move" only, default 40

- `"step"`: the daemon sends one small step every 0.3 s until the button is released.
- `"move"`: **one** LevelControl `Move` command when the hold starts and **one** `Stop` on release (or after 15 s if the
  release is lost) - smoother, and far less traffic to the bulb, so commands cannot abort each other on a busy Thread
  link. Only for `brightness_up` / `brightness_down` (up switches the light on, down stops at the minimum);
  `warmer` / `cooler` always step. If a bulb ignores `Stop`, it still ends at its minimum/maximum - switch back to `"step"`.
The single press arrives about a second after the click - the remote waits to see whether a double press follows.
For the **two-button BILRESA** use `"type": "dual_button"` and a `buttons` list instead of `channels`:
`"buttons": [ { "button": 1, "lights": [40] }, { "button": 2, "lights": [40] } ]` (defaults: button 1 = on / hold
= brighter, button 2 = off / hold = dimmer; `press` and `endpoint` can be set per button).

- **Scrolling is exact:** every notch is applied once - the wheel reports a running count, and missed intermediate
  reports are made up from the final total. Dimming never switches a light off (it stops at the minimum); brightening
  switches it on.
- **Toggle acts on the group:** with several devices on a channel, a press turns everything off if anything is on,
  otherwise everything on - a mixed group does not stay mixed. Brightness and colour only affect lights; plugs follow
  on/off/toggle.
- **Back to a default look** (`reset`): give each light the brightness and colour it should return to, then bind the
  action to a gesture, e.g. double press:

      "lights":  [ { "node_id": 40, "default": { "brightness_percent": 60, "kelvin": 2700 } } ],      // or "rgb": "#ff8800"
      "remotes": [ { ..., "channels": [ { "channel": 1, "lights": [40], "press": { "double": "reset" } } ] } ]

  `default` takes `brightness_percent` (1-100) and/or one of `kelvin` (within the light's range) / `rgb`; whatever is left
  out stays as it is. The light is switched on if needed; the colour is sent first, then the brightness, one after the
  other. Plugs on the same channel are not affected. `reset` needs a `default` on every light of the channel or button
  (checked at startup). Using it on double press replaces that gesture's default action, `next_color`.
- **Colour presets** (`next_color` / `previous_color`): by default IKEA's four whites (2200, 2700, 4000, 6500 K) then red,
  green, blue. Override globally with `"color_presets": [{"name": "warm", "kelvin": 2700}, {"name": "orange", "rgb": "#ff8800"}]`
  or per channel/button with `"color_presets"` (each preset has exactly one of `kelvin` or `rgb`).
- **Find your remote's real endpoints:** `remote monitor` prints every button event and which configured control it is
  (`[scroll UP (brightness)]`, `[press button]`, `[endpoint not used in the config]`). If scrolling dims in the wrong
  direction, set `"scroll": { "reversed": true }`; if endpoints differ, set `"endpoints": {"scroll_up": 1, "scroll_down": 2, "press": 3}`.
- Events carry a number per device; replays (e.g. after a reconnect) are ignored.

**KAJPLATS bulb:** OnOff, LevelControl and ColorControl; white range 2200-6500 K (set `kelvin.min` / `kelvin.max` to narrow
it; limits the bulb reports narrow it further). `light set` / `light status` for direct control; the bulb is also a watched
device (offline alerts).

**TOFSMYGGA outdoor plug** (Matter over Thread, energy monitoring): switch it with `plug on/off/toggle` or a remote.
`plug status` shows state, power, voltage, current and cumulative energy; on/off changes are logged.
Readings the plug does not report show as `-`. IKEA has fixed measurement
errors in firmware updates of its sibling plugs, so keep the firmware current and compare with a meter before relying on the values.
The EU TOFSMYGGA has one outlet; set `"endpoint"` if yours reports it elsewhere. Plugs are watched devices too.

## Alerts by e-mail script (connection lost / device offline)

One external program sends all alert e-mails. It is run **directly, not through a shell**, with the text as its
**last argument**: `<script...> "<message>"` - quotes, `$(...)`, newlines in the text cannot be interpreted as
commands. To pass options use the list form; a plain string is only the program path.

    "alerts": {
      "script": ["/opt/scripts/send-mail.sh", "--to", "me@example.com"],
      "script_timeout_seconds": 60,                // a hung script is killed

      // matterjs-server unreachable (the watchdog is blind). Placeholders: {seconds} {minutes} {url}
      "connection_lost": {
        "after_seconds": 300,
        "message": "matter-watchdog: {url} unreachable for {minutes} minutes - NOT watching anything.",
        "restored_message": "matter-watchdog: {url} is back after {minutes} minutes.",   // null = off
        "max_sends": 1,                            // >1 repeats the "lost" mail ...
        "repeat_interval_seconds": 600             // ... this many seconds apart while still down
      },

      // a watched device (alarm sensor, window sensor, thermostat) goes offline: dead battery, Thread problem ...
      // Placeholders: {name} {node_id} {seconds} {minutes}
      "node_offline": {
        "after_seconds": 900,
        "message": "matter-watchdog: {name} (node {node_id}) offline for {minutes} minutes.",
        "restored_message": "matter-watchdog: {name} (node {node_id}) is back online."   // null = off
      }
    }

- Both alerts are **on whenever `alerts.script` is set**, with the defaults above (every field of `connection_lost` and
  `node_offline` is optional); switch one off with `"connection_lost": null` / `"node_offline": null`. Without a script
  nothing is sent, and a `connection_lost` / `node_offline` section without a script is a config error. No buzzer
  involved - thermostat-only configs work.
- A "restored" mail is only sent if the matching "lost" mail was sent, and in the right order even if the device or
  link returns while the first mail is still being sent. Short blips stay completely silent.
- While the websocket is down the devices' state is unknown: countdowns for devices are suspended (the connection
  alert covers that); after reconnecting the fresh state settles everything.
- Paths with a directory are relative to `config.json`; bare names are looked up on `PATH`. A missing script is
  logged as an ERROR at startup. Quiet hours do not apply to these alerts.

## Running as a service
`deploy/matter-watchdog.service` is a systemd unit with `Restart=always` (adjust paths/user; instructions in its header).
Shuts down cleanly on SIGTERM. Every event handler is isolated (`dispatch.py`): a bug in one handler or one odd
websocket frame is logged with a traceback and the daemon keeps running; a failing reader is logged and triggers a reconnect.

## Architecture

    cli.py ─ app.py (builds and wires the components, signals)
              ├─ dispatch.py     routes events to handlers, isolates handler failures
              ├─ client.py       Connection (request/response + events), MatterClient (reconnect, resync)
              │    └─ protocol.py   wire format -> SensorEvent / AttributeUpdate / NodeAvailability
              ├─ alarm.py        AlarmManager: timers, repeats, cancel gesture, quiet hours, evening + winter alerts   (buzzer)
              ├─ thermostat.py   ThermostatTracker (state), ThermostatService (validated writes)
              ├─ lights.py / plugs.py  LightTracker + LightService (KAJPLATS), PlugTracker + PlugService (TOFSMYGGA)
              │    └─ commands.py       device_command helper shared by both
              ├─ remote_control.py  RemoteController: BILRESA button events -> light / plug commands
              ├─ device_schedule.py  daily schedules: thermostat setpoints, plug on/off, light on/off/colour/brightness (schedule.py = time logic)
              ├─ window_control.py  lower setpoint while windows are open, restore afterwards
              ├─ plug_window_control.py  switch plugs off while windows are open, on again afterwards
              │    └─ state_store.py       remembers the pre-window setpoint / plug state (JSON, survives restarts)
              ├─ outage_alerts.py   grace period -> "lost" mail -> "restored" mail (shared)
              │    ├─ connection_monitor.py  the websocket as one outage
              │    └─ availability.py        one outage per offline device
              ├─ notifier.py     TcpBuzzerNotifier (alarms), ScriptNotifier (e-mail script)
              ├─ tasks.py        KeyedTasks: one background task per key (used by alarm, window, alerts)
              └─ config.py / device_config.py / validation.py   JSON -> immutable dataclasses, validated once

Domain modules (`alarm`, `thermostat`, `window_control`, `plug_window_control`, `outage_alerts`) know nothing about websockets or sockets and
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
structured, strictly validated JSON config (see Configuration); `--config` flag; `max_sends` >= 1; ASCII payloads; field-level config errors; reconnect backoff 1-30 s; SIGTERM
handled; cancellable async TCP sends; full state re-sync after every reconnect (snapshots never count as a cancel
gesture); sensor updates matched by attribute path, so other boolean attributes (OnOff ...) can no longer be mistaken
for a door state (frames without a path still use the old tolerant parser).
