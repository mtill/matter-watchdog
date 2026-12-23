"""Hygrometers: record the readings as CSV (what the dashboard shows) and report values outside their range.

`rule_settings.climate` (`default` + `per_device.<id>`):

    "climate": { "default": { "temperature_range_c": [18, 35], "humidity_range_percent": [40, 60], "send_alerts": true },
                 "per_device": { "wohnzimmer_hygrometer": { "temperature_range_c": [18, 28] } } }

A value is written if it moved by `record_temperature_change_c` / `record_humidity_change_percent`, and at least every
`record_at_least_every_seconds`, to `<hygrometer_csv_folder>/<name>_temperature|_humidity/YYYY-MM-DD.csv`. A message
goes out when a value leaves its range (limits included) and when it is back; `send_alerts: false` only logs it.
"""

from matter_watchdog import flag, number, positive


def bounds(v):
    if not isinstance(v, list) or len(v) != 2 or number(v[0]) > number(v[1]):
        raise ValueError(f"[low, high], got {v!r}")
    return v


METRICS = {"temperature": "temperature_range_c", "humidity": "humidity_range_percent"}  # field -> range option
CLUSTERS = {0x0402: "temperature", 0x0405: "humidity"}
CHANGE = {"temperature": "record_temperature_change_c", "humidity": "record_humidity_change_percent"}
OPTIONS = {"temperature_range_c": bounds, "humidity_range_percent": bounds, "send_alerts": flag,
           **dict.fromkeys(CHANGE.values(), positive), "record_at_least_every_seconds": positive}
DELTA = {"temperature": 0.5, "humidity": 1.0}


def setup(w):
    if not w.inventory("hygrometer"):
        return
    for node, cfg in w.device_settings("climate", OPTIONS, kind="hygrometer"):
        _watch(w, node, cfg)


def _watch(w, node, cfg):
    device = w.hub.device("hygrometer", node)
    folder = device.name.replace("/", "_")
    last = {}  # field -> (value, when written)

    def record(field):
        value, now = getattr(device, field), w.now()
        delta = cfg.get(CHANGE[field], DELTA[field])
        if field in last:
            old, when = last[field]
            if abs(old - value) < delta and (now - when).total_seconds() < cfg.get("record_at_least_every_seconds", 900):
                return
        path = w.hub.cfg.hygrometer_data / f"{folder}_{field}"
        path.mkdir(parents=True, exist_ok=True)
        text = str(value) if field == "temperature" else f"{value:g}"
        with (path / f"{now:%Y-%m-%d}.csv").open("a", encoding="utf-8") as f:
            f.write(f"{now:%H:%M:%S};{text}\n")
        last[field] = (value, now)

    async def check():
        key = f"critical:{node}"
        before = set(w.state.get(key) or [])
        critical = {field for field, option in METRICS.items()
                    if option in cfg and not cfg[option][0] <= getattr(device, field) <= cfg[option][1]}
        if critical == before:
            return
        w.state[key] = sorted(critical)  # persistent: a reload or restart does not report it again
        parts = []
        if new := critical - before:
            parts.append("critical: " + ", ".join(sorted(new)))
        if back := before - critical:
            parts.append("back in range: " + ", ".join(sorted(back)))
        text = (f"matter_watchdog: {device.name}: {'; '.join(parts)}. Current: "
                f"{device.temperature} degC, humidity {device.humidity:g} %")
        w.log.warning("%s", text)
        if cfg.get("send_alerts", True):
            await w.notify(text)

    @w.on_attribute(node)
    async def reported(attr):
        if field := CLUSTERS.get(attr.cluster):
            record(field)
            # the reader sends humidity after temperature: check once per reading, with both values
            if field == "humidity" and device.temperature is not None:
                await check()
