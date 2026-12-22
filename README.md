# matter_watchdog

A small daemon that connects to matterjs-server, tracks your Matter devices and runs **your Python rules** on every event.
The JSON config says what *exists*; what should *happen* is Python (`rules/`). Python 3.11+, one dependency (`websockets`).

    pip install -e ".[dev]"
    matter_watchdog -c config.json check        # load the rules, list what they registered
    matter_watchdog -c config.json              # run the daemon (SIGHUP reloads rules + settings)
    matter_watchdog -c config.json status       # what the running daemon is doing
    matter_watchdog -c config.json history -n 50 --node 21 --since 6h
    matter_watchdog -c config.json mode away    # edit rules.settings.modes.current and reload the daemon
    matter_watchdog -c config.json thermostat set 21 20.5 | light on 40 | light set 40 --brightness 40 --kelvin 2700 | plug toggle 50
    matter_watchdog -c config.json monitor --duration 60 [--raw]    # remote button events

## Bluetooth hygrometers (TP357)

`hygrometers` in the config lists them (`node_id`: any unused number; `name` also names the CSV folder). Needs `bleak`
(`pip install bleak`) and a user allowed to use Bluetooth. `rules/climate.py` writes the CSV files to
`hygrometer_data` and reports out-of-range values. With `"dashboard": {"port": 6141}` the daemon serves the charts on
all interfaces, without a login (`"host": "127.0.0.1"` limits it to this computer).

## Architecture (each layer only knows the ones above it)

    wire.py        websocket: frames -> Attr / Avail / Button events, request/response, reconnect
    devices.py     declarative fields + commands: Sensor, Thermostat, Light, Plug, Remote (+ Change, Ledger)
    hub.py         device registry, event routing (state first, then subscribers), shared services
    ble.py       Bluetooth hygrometers -> the same Attr / Avail events    dashboard.py  their charts
    arbiter.py     base value + prioritised overrides per device      guard.py     debounced "open for N s"
    schedule.py    weekly schedule + runner                           notify.py    mail script / ntfy / Telegram / buzzer
    rules.py       `w`, the API of a rule file, and the loader/reload
    app.py cli.py  daemon lifecycle / command line                    config.py settings.py persist.py   plumbing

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
`daily_at("07:00", weekdays=)`, `on_startup`, `on_shutdown`. Devices: `w.sensor/thermostat/light/plug/remote(node)`; fields read
as attributes (`heater.temperature`, `.setpoint`, `.demand`, `light.brightness`, `plug.power_w`, `sensor.battery_percent`).
Handlers may take no parameter. Helpers: `w.task/cancel/is_running`, `w.after(seconds, fn, key=)` (debounce), `w.lock(key)`,
`w.devices(kind)`, `w.section(rule, schema, required=)`, `w.sleep`, `w.wait`, `w.retry`, `w.state` (persistent), `w.notify`, `w.buzz`, `w.now`,
`w.between`, `w.settings`, `w.device_settings`, `w.arbiter`, `w.guard`, `w.record`, `w.report`.
Do work in handlers, not in `setup` (`w.task` starts tasks immediately).

Rule options live in `rules.settings.<rule>` as `default` + `devices.<node>` (dicts merge, `null` switches off); a rule declares a
schema (`matter_watchdog.settings`) and typos are errors with a hint. The rules in `rules/` are the ports of the original ones.
