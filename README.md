# matter_watchdog

A small daemon that connects to matterjs-server, tracks your Matter devices and runs **your Python rules** on every event.
The JSON config says what *exists*; what should *happen* is Python (`rules/`). Python 3.11+, one dependency (`websockets`).

    pip install -e ".[dev]"
    matter_watchdog -c config.json check        # load the rules, list what they registered
    matter_watchdog -c config.json              # run the daemon (SIGHUP reloads rules + settings)
    matter_watchdog -c config.json status       # what the running daemon is doing
    matter_watchdog -c config.json history -n 50 --node 21 --since 6h
    matter_watchdog -c config.json mode away    # edit rule_settings.modes.active_mode and reload the daemon (also: PUT /api/mode)
    matter_watchdog -c config.json thermostat set 21 20.5 | light on 40 | light set 40 --brightness 40 --kelvin 2700 | plug toggle 50
    matter_watchdog -c config.json monitor --duration 60 [--raw]    # remote button events

## Bluetooth hygrometers (TP357)

`hygrometers` in the config lists them (`bluetooth_address`; `name` also names the CSV folder; they are numbered
901, 902, ... in list order). Needs `bleak`
(`pip install bleak`) and a user allowed to use Bluetooth. `rules/climate.py` writes the CSV files to
`hygrometer_csv_folder` and reports out-of-range values. With `"dashboard": {"port": 6141}` the daemon serves the charts on
all interfaces, without a login (`"host": "127.0.0.1"` limits it to this computer).

## REST API (lights, house mode)

Enabled by `"api": {"port": 6142, "token": "..."}` in the config (`"host": "127.0.0.1"` limits it to this computer).
Create a new token with `python3 -c "import secrets; print(secrets.token_urlsafe(32))"` and restart the daemon.
It is plain HTTP: use it in your own network only, never forward the port to the internet.

    AUTH="Authorization: Bearer <token>"
    URL=http://localhost:6142/api/lights

| Request                                  | Body                  | Effect                          |
|------------------------------------------|-----------------------|---------------------------------|
| `GET /api/lights`                     |                       | all lights and their state      |
| `GET /api/lights/<light>`             |                       | one light                       |
| `PUT /api/lights/<light>/power`       | `{"on": true}`        | on / off                        |
| `PUT /api/lights/<light>/brightness`  | `{"percent": 40}`     | 1-100 %, switches on            |
| `PUT /api/lights/<light>/color`       | `{"rgb": "#ff8800"}`  | color, switches on              |
| `PUT /api/lights/<light>/color-temperature` | `{"kelvin": 2700}` | white light, switches on     |

    curl -H "$AUTH" $URL
    curl -H "$AUTH" -X PUT $URL/esstisch_light/power -d '{"on": true}'

`<light>` is the light's `id` from the config, e.g. `esstisch_light` (its node id works too). `"ok"` means the command was accepted by
matterjs-server; the state shown by GET follows when the light reports it. The RGB color cannot be read back.
Errors are `{"error": "..."}` with status 400 (bad request), 401 (token), 404 (unknown path or light), 405 (wrong
method), 502 / 503 / 504 (light or matterjs-server unreachable).

### House mode

| Request         | Body               | Effect                               |
|-----------------|--------------------|--------------------------------------|
| `GET /api/mode` |                    | active mode and the available ones   |
| `PUT /api/mode` | `{"mode": "away"}` | switch the mode                      |

    curl -H "$AUTH" http://localhost:6142/api/mode
    curl -H "$AUTH" -X PUT http://localhost:6142/api/mode -d '{"mode": "away"}'

The answer has `active` (in effect now), `selected` (`active_mode` in the config), `available` and `calendar` (current
and coming periods). `PUT` does what `matter_watchdog mode` does: it saves `active_mode` in the config file and reloads
the rules and their settings, including other edits you made to them since the last reload. If the config then does not
load, the old file is put back (409). A calendar period still wins: the answer then carries a `warning`. `"ok"` means the
mode was saved and loaded; the devices follow. 404: modes are not set up.

New device endpoints follow `/api/<device type>/<device>/<property>`; they are listed in `ROUTES` in `api.py`.

## Outage and battery alerts

`outage_alerts` reports when matterjs-server is unreachable (`server_after_minutes`), and when a device is offline
(`offline_after_days`) or probably dead (`dead_after_days`), and when it is back. `battery_alerts` reports low
batteries of contact sensors.

## Architecture (each layer only knows the ones above it)

    wire.py        websocket: frames -> Attr / Avail / Button events, request/response, reconnect
    devices.py     declarative fields + commands: Sensor, Thermostat, Light, Plug, Remote (+ Change, Ledger)
    hub.py         device registry, event routing (state first, then subscribers), shared services
    api.py       REST API for the lights
    ble.py       Bluetooth hygrometers -> the same Attr / Avail events    dashboard.py  their charts
    arbiter.py     base value + prioritised overrides per device      guard.py     debounced "open for N s"
    schedule.py    weekly schedule + runner                           notify.py    mail script / ntfy / Telegram / buzzer
    rules.py       `w`, the API of a rule file, and the loader/reload
    app.py cli.py  daemon lifecycle / command line                    config.py jsonc.py settings.py persist.py   plumbing

A device is a table `field -> (cluster, attribute, converter)`; state tracking, change events, history and the CLI come
from that one table. Rule files only *register* in `setup(w)`, so a reload loads everything first and swaps only if it worked.

## Rules

    def setup(w):
        window, heater = w.sensor(12), w.thermostat(21)

        @w.on_open(window)
        async def opened(change):
            await w.sleep(20)
            if window.is_open:
                await heater.set_setpoint(heater.minimum)

Events: `on_change(*devices, fields=, source=, to=, when=)` (`change.old/new/field/source/snapshot`; `when=lambda c: c.new > 50`), `on_open`, `on_close`,
`on_gesture(remote, channel= | button=)`, `on_attribute`, `on_availability`, `on_connection`, `every(s)`,
`daily_at("07:00", weekdays=)`, `on_startup`, `on_shutdown`. Devices: `w.sensor/thermostat/light/plug/remote(id)` (the `id` from the config; a node id works too); fields read
as attributes (`heater.temperature`, `.setpoint`, `.demand`, `light.brightness`, `plug.power_w`, `sensor.battery_percent`).
Handlers may take no parameter. Helpers: `w.task/cancel/is_running`, `w.after(seconds, fn, key=)` (debounce), `w.lock(key)`,
`w.devices(kind)`, `w.section(rule, schema, required=)`, `w.sleep`, `w.wait`, `w.retry`, `w.state` (persistent), `w.notify`, `w.buzz`, `w.now`,
`w.between`, `w.settings`, `w.device_settings`, `w.arbiter`, `w.guard`, `w.record`, `w.report`.
Do work in handlers, not in `setup` (`w.task` starts tasks immediately).

Files the daemon writes (state, history, status, pid) live in `data/` next to the config (`data_folder` changes it; `.`
means next to the config). A state or history file left there by an older version is moved into `data/` on the first start.

Enforced overrides (an open window, a mode's `undo_manual_changes`) are driven by the device's own reports, so battery
thermostats are not woken for nothing: the value is written once; our own write coming back is ignored; a hand-made
change is put back `Arbiter.SETTLE` (5 s) after it was reported (a dial turned click by click counts as one); and every
`Arbiter.SAFETY` (10 min) the tracked value is re-checked in case a report got lost. A re-check reads the tracked state
and sends nothing unless the value differs.

### Manual temperature changes

A thermostat that is set by hand (dial, app, `thermostat set`) goes to its minimum after 90 minutes. Set the time for
all thermostats in `default` and for single ones in `per_device` (`null`: never):

    "heating": {
      "default":    { "manual_timeout_minutes": 90 },
      "per_device": { "wohnzimmer_thermostat": { "manual_timeout_minutes": 180 },
                      "bad_oben_thermostat":   { "manual_timeout_minutes": null } }
    }

Every further change restarts the countdown, and a schedule entry that starts meanwhile ends it. While a window is open
or a mode has `undo_manual_changes`, a manual change is undone and starts no countdown. A thermostat with
`"enabled": false` in `heating` has no countdown either. Changes made while the daemon was not running are not seen.
`status` shows the running countdowns.

Rule options live in `rule_settings.<rule>` as `default` + `per_device.<device id>` (dicts merge, `null` switches off).
In `window`, the list is called `devices`: only the devices in it take part.
`config.json` may contain `//` and `/* */` comments (but no trailing commas); a rule declares a
schema (`matter_watchdog.settings`) and typos are errors with a hint. The rules in `rules/` are the ports of the original ones.
