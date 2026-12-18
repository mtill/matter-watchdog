#!/usr/bin/env python3
# coding=utf-8

import argparse
import asyncio
import json
import logging
from pathlib import Path
import time
import websockets

CONFIG_PATH = Path(__file__).with_name("config.json")

THERMOSTAT_CLUSTER_ID = 513  # 0x0201
ATTR_LOCAL_TEMPERATURE = 0  # Ist-Temperatur in 0.01 °C
ATTR_OCCUPIED_COOLING_SETPOINT = 17  # Soll-Kühltemperatur in 0.01 °C
ATTR_OCCUPIED_HEATING_SETPOINT = 18  # Soll-Heiztemperatur in 0.01 °C
ATTR_SYSTEM_MODE = 28  # Betriebsmodus (0=Off, 1=Auto, 3=Cool, 4=Heat)
INVALID_MATTER_TEMP = -32768  # 0x8000

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger("matter-thermostat")


def load_websocket_url() -> str:
  """Lädt die WebSocket-URL aus config.json, falls vorhanden."""
  if CONFIG_PATH.exists():
    try:
      with CONFIG_PATH.open(encoding="utf-8") as f:
        cfg = json.load(f)
      if isinstance(cfg, dict) and isinstance(cfg.get("websocket_url"), str):
        return cfg["websocket_url"]
    except (OSError, json.JSONDecodeError) as e:
      logger.warning(
          f"Konnte {CONFIG_PATH} nicht lesen ({e}), nutze Standard-URL."
      )
  return "ws://localhost:5580/ws"


def matter_to_celsius(raw_value: object) -> float | None:
  """Wandelt einen Matter-Temperaturwert (0.01 °C) in °C um."""
  if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
    return None
  if int(raw_value) == INVALID_MATTER_TEMP:
    return None
  return round(float(raw_value) / 100.0, 2)


def celsius_to_matter(temp_c: float) -> int:
  """Wandelt °C in einen Matter-Temperaturwert (0.01 °C) um."""
  return int(round(temp_c * 100))


class MatterThermostatClient:
  """WebSocket-Client für Thermostat-Abfragen und -Befehle über matterjs-server."""

  def __init__(
      self, websocket_url: str, response_timeout: float = 10.0
  ) -> None:
    self.websocket_url = websocket_url
    self.response_timeout = response_timeout
    self._ws = None
    self._receiver_task: asyncio.Task[None] | None = None
    self._pending: dict[str, asyncio.Future[dict]] = {}
    self._msg_counter = 0

  def _next_message_id(self, prefix: str = "msg") -> str:
    self._msg_counter += 1
    return f"{prefix}-{self._msg_counter}-{int(time.monotonic() * 1000)}"

  async def connect(self) -> None:
    self._ws = await websockets.connect(
        self.websocket_url, ping_interval=20, ping_timeout=20
    )
    self._receiver_task = asyncio.create_task(self._receive_loop())
    start_msg = {
        "message_id": self._next_message_id("listen"),
        "command": "start_listening",
    }
    await self._ws.send(json.dumps(start_msg))
    logger.info(f"Verbunden mit {self.websocket_url}")

  async def close(self) -> None:
    if self._receiver_task is not None:
      self._receiver_task.cancel()
      await asyncio.gather(self._receiver_task, return_exceptions=True)
      self._receiver_task = None
    if self._ws is not None:
      await self._ws.close()
      self._ws = None
    for fut in self._pending.values():
      if not fut.done():
        fut.cancel()
    self._pending.clear()
    logger.info("Verbindung geschlossen.")

  async def __aenter__(self) -> "MatterThermostatClient":
    await self.connect()
    return self

  async def __aexit__(self, exc_type, exc, tb) -> None:
    await self.close()

  async def _receive_loop(self) -> None:
    assert self._ws is not None
    try:
      async for raw_message in self._ws:
        try:
          data = json.loads(raw_message)
        except json.JSONDecodeError:
          continue
        if not isinstance(data, dict):
          continue

        msg_id = data.get("message_id")
        if isinstance(msg_id, str) and msg_id in self._pending:
          fut = self._pending.pop(msg_id)
          if not fut.done():
            fut.set_result(data)
    except asyncio.CancelledError:
      pass
    except Exception as e:
      logger.error(f"Fehler im Empfangs-Loop: {e}")

  async def send_command(
      self, command: str, args: dict | None = None, prefix: str = "cmd"
  ) -> dict:
    if self._ws is None:
      raise RuntimeError("WebSocket ist nicht verbunden.")

    msg_id = self._next_message_id(prefix)
    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict] = loop.create_future()
    self._pending[msg_id] = future

    payload: dict = {"message_id": msg_id, "command": command}
    if args is not None:
      payload["args"] = args

    try:
      await self._ws.send(json.dumps(payload))
      return await asyncio.wait_for(future, timeout=self.response_timeout)
    finally:
      self._pending.pop(msg_id, None)

  async def find_thermostat_endpoint(self, node_id: int) -> int | None:
    """Sucht über get_node den ersten Endpoint mit Thermostat-Cluster (513)."""
    resp = await self.send_command(
        command="get_node",
        args={"node_id": node_id},
        prefix="node",
    )
    if "error_code" in resp:
      logger.debug(
          f"get_node für Node {node_id} fehlgeschlagen: {resp.get('details')}"
      )
      return None

    result = resp.get("result")
    if not isinstance(result, dict):
      return None

    attributes = result.get("attributes")
    if not isinstance(attributes, dict):
      return None

    endpoints: list[int] = []
    for path in attributes.keys():
      if not isinstance(path, str):
        continue
      parts = path.split("/")
      if len(parts) == 3 and parts[1] == str(THERMOSTAT_CLUSTER_ID):
        try:
          endpoints.append(int(parts[0]))
        except ValueError:
          continue

    return min(endpoints) if endpoints else None

  async def resolve_endpoint(
      self, node_id: int, endpoint_id: int | None
  ) -> int:
    """Nutzt den angegebenen Endpoint oder ermittelt ihn automatisch."""
    if endpoint_id is not None:
      return endpoint_id
    detected = await self.find_thermostat_endpoint(node_id)
    if detected is not None:
      logger.info(
          f"Thermostat-Cluster (513) auf Node {node_id} unter Endpoint "
          f"{detected} gefunden."
      )
      return detected
    return 1

  async def read_thermostat_attribute(
      self, node_id: int, attribute_id: int, endpoint_id: int = 1
  ) -> object:
    """Liest ein einzelnes Attribut des Thermostat-Clusters (513) aus."""
    path = f"{endpoint_id}/{THERMOSTAT_CLUSTER_ID}/{attribute_id}"
    resp = await self.send_command(
        command="read_attribute",
        args={
            "node_id": node_id,
            "attribute_path": path,
        },
        prefix="read",
    )
    if "error_code" in resp:
      raise RuntimeError(
          f"Fehler beim Lesen von Node {node_id} ({path}): "
          f"{resp.get('details', resp['error_code'])}"
      )

    result = resp.get("result")
    if isinstance(result, dict):
      if path in result:
        return result[path]
      # Fallback, falls der Server den Pfad normalisiert zurückgibt
      if len(result) == 1:
        return next(iter(result.values()))
    return result

  async def read_thermostat(
      self, node_id: int, endpoint_id: int | None = None
  ) -> dict[str, float | int | None]:
    """Liest Ist-Temperatur, Soll-Heiztemperatur und Betriebsmodus eines Thermostats."""
    ep = await self.resolve_endpoint(node_id, endpoint_id)

    raw_local = await self.read_thermostat_attribute(
        node_id, ATTR_LOCAL_TEMPERATURE, ep
    )
    raw_heating = await self.read_thermostat_attribute(
        node_id, ATTR_OCCUPIED_HEATING_SETPOINT, ep
    )
    raw_mode = await self.read_thermostat_attribute(
        node_id, ATTR_SYSTEM_MODE, ep
    )

    return {
        "node_id": node_id,
        "endpoint_id": ep,
        "local_temp_c": matter_to_celsius(raw_local),
        "heating_setpoint_c": matter_to_celsius(raw_heating),
        "system_mode": (
            int(raw_mode)
            if isinstance(raw_mode, (int, float)) and not isinstance(raw_mode, bool)
            else None
        ),
    }

  async def set_heating_setpoint(
      self,
      node_id: int,
      target_temp_c: float,
      endpoint_id: int | None = None,
  ) -> dict:
    """Setzt die Soll-Heiztemperatur (OccupiedHeatingSetpoint) in °C."""
    ep = await self.resolve_endpoint(node_id, endpoint_id)
    matter_temp = celsius_to_matter(target_temp_c)
    path = f"{ep}/{THERMOSTAT_CLUSTER_ID}/{ATTR_OCCUPIED_HEATING_SETPOINT}"

    resp = await self.send_command(
        command="write_attribute",
        args={
            "node_id": node_id,
            "attribute_path": path,
            "value": matter_temp,
        },
        prefix="write",
    )
    if "error_code" in resp:
      raise RuntimeError(
          f"Fehler beim Setzen der Soll-Temperatur auf Node {node_id} ({path}): "
          f"{resp.get('details', resp['error_code'])}"
      )
    return resp


def parse_args() -> argparse.Namespace:
  parser = argparse.ArgumentParser(
      description="Matter Thermostat auslesen und Soll-Temperatur setzen."
  )
  parser.add_argument(
      "--node-id", type=int, required=True, help="Node-ID des Thermostats"
  )
  parser.add_argument(
      "--endpoint",
      type=int,
      default=None,
      help="Endpoint-ID (optional; wird sonst automatisch erkannt)",
  )
  parser.add_argument(
      "--set-temp",
      type=float,
      default=None,
      help="Neue Soll-Heiztemperatur in °C (z. B. 21.5)",
  )
  parser.add_argument(
      "--url",
      type=str,
      default=None,
      help="WebSocket-URL (überschreibt config.json / Standard)",
  )
  return parser.parse_args()


async def run_cli() -> None:
  args = parse_args()
  ws_url = args.url or load_websocket_url()

  async with MatterThermostatClient(ws_url) as client:
    before = await client.read_thermostat(args.node_id, args.endpoint)
    logger.info(
        f"Vorher (Endpoint {before['endpoint_id']}) -> "
        f"Ist: {before['local_temp_c']} °C | "
        f"Soll: {before['heating_setpoint_c']} °C | "
        f"Modus: {before['system_mode']}"
    )

    if args.set_temp is not None:
      await client.set_heating_setpoint(
          args.node_id, args.set_temp, before["endpoint_id"]
      )
      logger.info(f"Neue Soll-Temperatur {args.set_temp:.2f} °C gesendet.")
      after = await client.read_thermostat(
          args.node_id, before["endpoint_id"]
      )
      logger.info(
          f"Nachher (Endpoint {after['endpoint_id']}) -> "
          f"Ist: {after['local_temp_c']} °C | "
          f"Soll: {after['heating_setpoint_c']} °C | "
          f"Modus: {after['system_mode']}"
      )


if __name__ == "__main__":
  try:
    asyncio.run(run_cli())
  except KeyboardInterrupt:
    logger.info("Abgebrochen.")


