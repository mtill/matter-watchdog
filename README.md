# matter-watchdog

A small daemon that connects to matterjs-server, keeps track of your Matter devices and runs **your Python rules**
on every event: door/window sensors, thermostats (IKEA LILJEBAGGE), lights (KAJPLATS), smart plugs (TOFSMYGGA),
remotes (BILRESA), a TCP buzzer and an e-mail script. The JSON config only says what exists; what should *happen* is
Python (`rules/`).

    python -m venv .venv && .venv/bin/pip install -e .          # Python 3.11+
    cp config.example.json config.json
    matter-watchdog --config config.json rules check            # load the rules, list what they registered
    matter-watchdog --config config.json                        # run the daemon  (or: python -m matter_watchdog)
    matter-watchdog --config config.json rules status           # what the running daemon is doing right now
    matter-watchdog --config config.json rules history -n 50 --node 21 --since 6h     # what happened, and why
    kill -HUP $(pidof matter-watchdog)                          # reload rules + settings without a restart

    matter-watchdog --config config.json thermostat status | set 21 20.5
    matter-watchdog --config config.json light status | on 40 | off 40 | toggle 40
    matter-watchdog --config config.json light set 40 --brightness 40 --kelvin 2700        (or --rgb ff8800)
    matter-watchdog --config config.json plug status | on 50 | off 50 | toggle 50
    matter-watchdog --config config.json remote monitor [--node 30] [--duration 60] [--raw]

Tests: `pip install -e ".[dev]" && pytest` (`tests/` runs the real rule engine with fake devices and a virtual clock). Checks: `ruff check matter_watchdog && mypy matter_watchdog`.

## Configuration (JSON: what exists)

One JSON file (`--config`, default `config.json`); `config.example.json` shows every section. Devices are lists of
objects identified by `node_id` (the Matter node id, unique across all sections) with an optional `name`.
**Unknown keys are an error** (with a "did you mean" hint); the options of the former JSON behaviours (`window`,
`schedule`, `default`, `channels`, `alert_timeout_seconds`, `quiet_hours`, `connection_lost`, ...) are rejected with a
pointer to the rules. Relative paths are relative to the config file.

| Section | Content |
|---|---|
| `server` | `url`: the matterjs-server websocket (required) |
| `buzzer` | `host`, `port` of the TCP buzzer (used by `w.buzz(...)`) |
| `alerts` | channels for `w.notify(...)`, all optional and combinable: `script` (e-mail program, `script_timeout_seconds`), `ntfy` (`topic`, `url`, `token` / `token_env`, `priority`), `telegram` (`bot_token` / `bot_token_env`, `chat_id`); plus the policy `cooldown_seconds` (60: the same message is sent once per cooldown) and `max_per_hour` (30; held-back messages are counted in the next one) |
| `sensors`, `remotes` | `node_id`, `name` |
| `thermostats` | `node_id`, `name`, `endpoint` (1), `setpoint`: `{ "min": 5.5, "max": 30, "step": 0.5 }` - hard limits every write is checked against |
| `lights` | `node_id`, `name`, `endpoint` (1), `kelvin`: `{ "min": 2200, "max": 6500 }` |
| `plugs` | `node_id`, `name`, `endpoint` (1) |
| `rules` | `"rules"` (a directory) or `{ "dir": "rules", "files": ["extra.py"], "settings": { ... } }` |
| `data_dir` | where the daemon keeps its own files (default: next to the config): `watchdog_state.json` (`w.state`), `watchdog_status.json` (the snapshot for `rules status`, rewritten when something changed and otherwise once a minute: easy on SD cards) and `watchdog_history.jsonl` (changes and rule actions for `rules history`, kept open, rotated at 2 MB) |
| `state_file`, `status_file`, `history_file` | rename, move or switch off one of those files (a relative name lives in the data dir; `null` = off; `state_file: null` keeps `w.state` in memory only) |

`alerts.script` is run **directly, not through a shell**, with the text as its last argument:
`<script...> "<message>"`, so quotes or `$(...)` in a message can never be interpreted. Use the list form to pass
options; a hung script is killed after `script_timeout_seconds` (60). Secrets can stay out of the file with
`token_env` / `bot_token_env` (the name of an environment variable; unset = a warning and that channel off).
A notification goes to every configured channel and counts as sent if at least one got it.

## Python rules

All behaviour is Python. Every `*.py` file in the `rules` directory (files starting with `_` are helpers, not rules)
defines `setup(w)` and registers handlers with decorators. The daemon itself only keeps the connection, tracks device
state and hands events to the rules.

    # rules/windows.py
    def setup(w):
        window = w.sensor(12, "Kitchen window")
        heater = w.thermostat(21)                         # must be in "thermostats" (the inventory)

        @w.on_open(window)
        async def opened(event):
            await w.sleep(20)
            if window.is_open:
                await heater.set_setpoint(heater.minimum)

`matter-watchdog rules check` imports the rule files exactly like the daemon and lists the handlers without connecting. A rule file that does not import, has no `setup`, or asks for an unconfigured device stops the
daemon at start with a clear message (exit status 2); **at run time** an exception in a handler is logged with its
traceback and everything else keeps running. Rules are code with the same trust as the config file.

**Events** (the decorated function is a plain function or a coroutine; coroutines run as background tasks, so a
slow handler never blocks anything):

| Decorator | Called with | When |
|---|---|---|
| `@w.on_open(*sensors)` / `@w.on_close(*sensors)` | `SensorEvent` (`.node_id`, `.is_closed`, `.snapshot`) | a contact sensor changed - or is reported for the first time (`snapshot` = state re-sync after a connect, not a person) |
| `@w.on_sensor(*sensors)` | `SensorEvent` | every report; no ids = all sensors |
| `@w.on_gesture(remote, channel=1)` | `Gesture` (`.kind`, `.notches`) | `single` `double` `triple` `long` `release` `scroll` (> 0 up, < 0 down; every notch exactly once). `button=N` for plain buttons, `press=` / `up=` / `down=` for explicit endpoints |
| `@w.on_button(remote, endpoint=None)` | `SwitchEvent` | raw button events (replays dropped) |
| `@w.on_change(device, *fields)` | `Change` (`.old`, `.new`, `.field`) | a tracked value changed: thermostat `temperature` `heating_setpoint` `system_mode` `heating_demand`; light `on` `level` `mireds`; plug `on` `power_w` `voltage_v` `current_a` `energy_kwh` |
| `@w.on_attribute(node, cluster=None, attribute=None)` | `AttributeUpdate` | raw attribute reports |
| `@w.on_availability(*nodes)` | `NodeAvailability` | a device went offline / came back (`.available`) |
| `@w.on_connection` | `bool` | the websocket went down / up (device state arrives right after `True`) |
| `@w.every(seconds)` | - | periodically, one run at a time |
| `@w.daily_at("07:00", "19:30", weekdays=[0, 1, 2, 3, 4])` | - | every day at these local times (wall clock polled every 30 s: DST-safe). Nothing runs at start; no retry - use `w.retry` |
| `@w.on_startup` / `@w.on_shutdown` | - | once at start (**before** the connection exists) / on a clean shutdown (5 s, connection gone) |

**Devices** - `w.sensor(id, name=None)` (any contact sensor, no config needed),
`w.thermostat(id)`, `w.light(id)`, `w.plug(id)` (must be in the JSON inventory):

- sensor: `.is_open` / `.is_closed` (None until reported); `w.any_open(*sensors)`
- thermostat: `.temperature` `.setpoint` `.mode` `.heating_demand` `.minimum` `.allowed_range`, `await .set_setpoint(c)`
  (validated against the configured *and* the device's limits, rounded to `setpoint.step`)
- light: `.is_on` `.brightness` `.kelvin`; `await .turn_on() .turn_off() .toggle() .set_brightness(p) .set_kelvin(k)
  .set_rgb("#ff8800") .apply(brightness=, kelvin=|rgb=) .step_brightness(n) .step_kelvin(n) .start_dimming(up)
  .stop_dimming()`
- plug: `.is_on` `.power_w` `.energy_kwh`; `await .turn_on() .turn_off() .toggle()`

**Building blocks** on `w`: `w.arbiter(device)`, `w.guard(...)`, `w.inventory(kind)` (see below).

**Helpers** on `w`: `w.task(key, coro)` / `w.cancel(key)` / `w.is_running(key)` (one background task per key, a new
one replaces the old - the idiom for "do X after a delay unless Y happens"); `await w.sleep(s)`;
`await w.retry(lambda: dev.turn_on(), interval=30, attempts=None)` (retries only transient failures: unreachable
device, timeout); `w.TRANSIENT` for your own `except`; `w.state` (persistent dict for this rule file: JSON values,
saved in `state_file`, survives restarts - the window rule keeps the pre-window setpoint there);
`await w.notify(text)` (the `alerts.script` mail program), `await w.buzz("PAYLOAD")` (the TCP buzzer);
`w.settings` (the `rules.settings` object), `w.names` (node id -> name from the inventory), `w.log`, `w.now()` (local time), `w.between("22:00", "07:00")` (is it within this daily window?), `w.connected` (is the link to matterjs-server up right now?), `await w.wait(event, seconds)`.

Notes: state trackers see an event before the rules do, so a rule reads up-to-date state. `on_startup`
cannot send device commands (not connected yet) - use `on_connection` or a timer. Commands raise `ThermostatError` /
`LightError` / `PlugError` / `MatterError` / `OSError`; an uncaught one is logged as an error without a traceback. `rules`
needs a daemon restart to change.

## Building blocks for flexible rules

Plain decorators are enough for one-off reactions. When several rules care about the same device, or a
behaviour should be *configured* instead of edited, use these (all in `matter_watchdog.rules`):

**Settings** (`rules.settings.<rule>` in the JSON, read with `w.settings` or - for the per-device pattern - `for node_id, cfg in w.device_settings("heating", OPTIONS, kind="thermostat")`, which also validates option names and node ids and skips `"enabled": false`). The same shape everywhere: a `default`
every device inherits and `devices.<node_id>` overrides. Nested objects are merged, lists and numbers replace,
`null` switches an inherited option off, unknown keys are an error with a hint. `resolve_device(section, node_id,
allowed=..., where=...)` does the merge; `w.inventory("thermostat")` lists the configured node ids.

**Schedule** - `Schedule.parse(entries, value_key="setpoint")`, entries `{ "at": "20:00", "setpoint": 5.5,
"weekdays": ["mon", ...] }`. `schedule.at(w.now())` answers "which entry is in force *now*" and gives it a `key`.
A rule stores the key of what it applied (`w.state`), so an entry missed while the daemon was down is caught up
once, and a value changed by hand stays until the next entry. (Edge-triggered `daily_at` cannot do either.)

**Arbiter** - `w.arbiter(device)` (thermostat, light or plug; one shared instance per device, across rule files).
A *base* value plus prioritised *overrides* instead of "save the old value and put it back":

    heater = w.arbiter(w.thermostat(21))
    heater.set_base(18)                                              # schedule / default; written unless overridden
    heater.override("window", lambda: ..., priority=50, enforce=True)  # highest priority wins; enforce = re-write every 30 s
    heater.release("window")                                         # last override gone -> the *current* base is written

The first override remembers what the device had (saved in `w.state`, so a restart in between still restores it);
a base set during an override replaces that memory; values are only written when the device does not already have
them; unreachable devices are retried, rejected values are logged once.

**Guard** - `w.guard(name, sensors, delay=20, on_start=..., on_stop=...)`: "any of these sensors open for `delay`
seconds" as a debounced start/stop pair (with a `settle` pause on stop for the restart case). Handlers may be async.

`heating.py` is built from exactly these: a schedule sets the base, an open window is an override.

**Timed overrides** - `arbiter.override("boost", 22, priority=30, duration=7200)` ends by itself and the base returns; the
deadline is saved in `w.state`, so a restart in between still ends it on time. `snapshot=False` keeps the base at what
`set_base` last said instead of what the device has now (used for "a manual change holds for N hours").

**Who changed it** - every `Change` has `.source`: `"rule"` for the daemon's own commands (matched by device, field and
value within 15 s of the write, see `rules/ledger.py`), `"external"` for somebody at the dial, the plug's button or the app.
`@w.on_change(heater, "heating_setpoint", source="external")` filters on it. `heating.py` uses this for `manual_hold`.

**Lights and plugs** go through the same arbiter: a value is `True`/`False` or a dict `{"on", "brightness", "kelvin", "rgb"}`.
Overrides remember what the light had (on/off, brightness, colour temperature - not an RGB colour) and put it back.

**Schedule runner** - `ScheduleRunner(w)` + `.add(device, arbiter, schedule)` is what `heating.py` and `schedules.py` use. An
entry is applied once (identity = time *and* value, so editing a value in the settings applies it after a reload).

**Notifications** - `await w.notify(text, key=..., cooldown=...)` goes through the alert policy (cooldown / hourly cap) and
returns whether it was sent. `w.record("event", **data)` writes your own line to the history; `w.report(fn)` adds a
section to `rules status`.

**Reload** - `SIGHUP` (or `systemctl reload`) re-reads the `rules` section of the config and the rule files. If anything
does not load, the running rules are not touched. Kept: connection, device state, arbiters with their overrides, `w.state`.
Restarted: handlers, timers, guards and background tasks of the rule files (`on_startup` handlers run again; every sensor's
state is replayed with `snapshot=True`). Device inventory changes still need a restart (a warning says so).

## Example rules (`rules/`)

They match `config.example.json` and are meant to be copied and edited - the numbers at the top of each file are
the "configuration":

| File | What it does |
|---|---|
| `buzzer_alarm.py` | buzzer when a sensor stays open too long; per-sensor timeout and quiet hours; winter / night "extra alerts"; open-and-close quickly cancels all alarms |
| `heating.py` | thermostats: time schedule + "window open -> lower" + optional `manual_hold`, configured per device with a default (`rules.settings.heating`) |
| `window_plug.py` | switch a plug off while a window is open, on again afterwards if it was on (`rules.settings.window_plug`) |
| `schedules.py` | light and plug schedules per device (`on`, `brightness`, `kelvin`, `rgb`, `weekdays`), through the arbiter (`rules.settings.schedules`) |
| `boost.py` | a remote button = "warm for 2 hours, then the schedule again"; scroll changes the boost temperature without moving its end time (`rules.settings.boost`) |
| `heating_watch.py` | messages when a thermostat stops reporting, asks for heat without the room warming up, or a window stays open in the heating season (`rules.settings.heating_watch`) |
| `remote_living_room.py` | a BILRESA scroll wheel controlling a light and a plug |
| `outage_alerts.py` | e-mail when matterjs-server or a device is unreachable for a while, and when it is back |
| `notifications.py` | your own conditions: night-time door alert, "washing machine done" from plug power |

## Devices and remotes

**BILRESA scroll wheel**: 3 channels, each = 3 Matter switch endpoints (scroll one way, scroll the other way, press);
`w.on_gesture(remote, channel=c)` uses endpoints 3c-2 (up), 3c-1 (down) and 3c (press). Run `remote monitor` to see the
real endpoints; if scrolling goes the wrong way swap `up=` and `down=`, if the numbers differ give `press=`, `up=`,
`down=` explicitly. The remote is a battery device on Thread, so scroll steps can arrive in bursts (every notch is still
delivered exactly once) and a single press arrives about a second after the click (the remote waits for a double press).
For a two-button BILRESA use `w.on_gesture(remote, button=1)`. A held button gives `long` at the start and `release` at
the end: dim in steps from a task, or use `start_dimming()` / `stop_dimming()` (one Move + one Stop command, far less
Thread traffic). Events carry a number per device; replays (e.g. after a reconnect) are ignored.

**KAJPLATS bulb**: OnOff, LevelControl and ColorControl; white range 2200-6500 K (narrow it with `kelvin.min/max`; limits the
bulb reports narrow it further). **TOFSMYGGA plug** (Thread, energy monitoring): `power_w`, `voltage_v`, `current_a`,
`energy_kwh` (shown as `-` when the plug does not report them; compare with a meter before relying on the values).
**LILJEBAGGE thermostat**: `set_setpoint` writes OccupiedHeatingSetpoint (0x0201 / 0x12, 0.01 degC), validated against the
JSON limits *and* the limits the device reports, rounded to `setpoint.step`. The CLI talks to matterjs-server directly,
so it works while the daemon runs.

## Running as a service
`deploy/matter-watchdog.service` is a systemd unit with `Restart=always`. Shuts down cleanly on SIGTERM. Every handler is
isolated (`dispatch.py`, `rules/engine.py`): a bug in one rule or one odd websocket frame is logged with a traceback and the
daemon keeps running; a failing reader is logged and triggers a reconnect (backoff 1-30 s, full state re-sync after each).

Reload: `deploy/matter-watchdog.service` can get `ExecReload=/bin/kill -HUP $MAINPID`, then `systemctl reload matter-watchdog` applies
changed rules and settings without dropping the connection.

## Architecture

    cli.py ─ app.py (builds and wires the components, signals)
              ├─ dispatch.py     routes events to handlers, isolates handler failures
              ├─ client.py       Connection (request/response + events), MatterClient (reconnect, resync)
              │    └─ protocol.py   wire format -> SensorEvent / AttributeUpdate / NodeAvailability / SwitchEvent
              ├─ thermostat.py / lights.py / plugs.py   state trackers + services (validated commands)
              │    └─ commands.py, tracking.py
              ├─ rules/          RuleEngine + Rules API: loads the user's Python rules, feeds them events and timers
              │                  engine.py (routing, tasks, lifecycle), api.py (`Rules`: what `w` is), model.py (`Change`, `RuleState`, helpers), devices.py (handles), gestures.py (remote decoding), loader.py
              │                  arbiter.py (base + overrides per device), guard.py (debounced sensor trigger),
              │                  schedule.py (weekly schedule data), scheduler.py (applies schedules to arbiters),
              │                  settings.py (default + per-device options), ledger.py (rule write vs. external change)
              ├─ notifier.py     buzzer, e-mail script, ntfy, telegram; NotificationManager (cooldown, hourly cap)
              │                  status.py (snapshot + writer), reload.py (SIGHUP reload)
              ├─ history.py      the JSON-lines history file;  cli_status.py: `rules status` / `rules history`
              ├─ state_store.py  the JSON file behind w.state
              ├─ tasks.py        KeyedTasks: one background task per key
              └─ config.py / device_config.py / validation.py   JSON -> immutable dataclasses, validated once

## Assumptions to verify against your matterjs-server
The wire format is the python-matter-server contract that matterjs-server implements (schema 11+): `attribute_updated` as
`[node_id, "ep/cluster/attr", value]`; `node_added`/`node_updated` carrying a node with `available` and `attributes`;
`start_listening`/`get_nodes` returning such nodes; `write_attribute` taking `node_id`, `attribute_path`, `value`. After a
server restart a node is unavailable until its first report - handled (stale cached values of unavailable nodes are
ignored). Tested against fakes and a mock, not against real hardware. Run with `--log-level DEBUG` if something doesn't
show up. To verify on real hardware: the BILRESA endpoint numbering, scroll direction and event pattern
(InitialPress / MultiPressOngoing / MultiPressComplete), the command names the bulb and plug accept (`On`, `Off`, `Toggle`,
`StepWithOnOff`, `MoveToColorTemperature`, `MoveToColor`, ... as Home Assistant's Matter integration sends them), and that
the plug reports the Matter 1.3 power (0x0090) and energy (0x0091) clusters.
