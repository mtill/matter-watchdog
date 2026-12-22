"""TP357 Bluetooth hygrometers. Readings enter the hub like Matter attribute reports, so status, rules and
availability (outage_alerts) work as for any other device. Needs `bleak`, only if `hygrometers` are configured."""

import asyncio
import logging

from .hub import Hub
from .wire import Attr, Avail

log = logging.getLogger("matter_watchdog")

UUID_READ = "00010203-0405-0607-0809-0a0b0c0d2b10"
RECONNECT_SECONDS = 30
TEMPERATURE, HUMIDITY = 0x0402, 0x0405  # the Matter measurement clusters (values in 1/100)


def reading(hub: Hub, node: int, data: bytes) -> None:
    if len(data) < 6:
        return
    temperature = int.from_bytes(data[3:5], "little", signed=True)  # in 1/10 degC
    hub.on_event(Attr(node, 1, TEMPERATURE, 0, temperature * 10))
    hub.on_event(Attr(node, 1, HUMIDITY, 0, data[5] * 100))  # second: both values are current when it arrives


async def _watch(hub: Hub, node: int, address: str) -> None:
    from bleak import BleakClient, BleakScanner

    while True:
        problem = "not found"
        try:
            if device := await BleakScanner.find_device_by_address(address):
                gone = asyncio.Event()
                async with BleakClient(device, disconnected_callback=lambda _: gone.set(), pair=False) as client:
                    await client.start_notify(UUID_READ, lambda _, data: reading(hub, node, data))
                    hub.on_event(Avail(node, True))
                    log.info("%s: connected.", hub.devices[node].name)
                    await gone.wait()
                problem = "disconnected"
        except Exception as e:  # noqa: BLE001 - Bluetooth fails in many ways; keep trying
            problem = repr(e)
        level = logging.DEBUG if hub.available.get(node) is False else logging.WARNING  # warn once per outage
        log.log(level, "%s: %s (retrying every %gs).", hub.devices[node].name, problem, RECONNECT_SECONDS)
        hub.on_event(Avail(node, False))
        await hub.sleep(RECONNECT_SECONDS)


async def run(hub: Hub) -> None:
    try:
        import bleak  # noqa: F401
    except ImportError:
        log.error("Hygrometers are configured but bleak is not installed (pip install bleak).")
        return
    await asyncio.gather(*(_watch(hub, n, hub.devices[n].address) for n in hub.cfg.of_kind("hygrometer")))
