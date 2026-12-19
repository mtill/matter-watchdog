"""Small field validators shared by the config parser. Every failure is a ConfigError naming the field."""

from __future__ import annotations

import difflib
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Protocol, TypeVar


class ConfigError(RuntimeError):
    """The configuration file is missing, unreadable or invalid."""


def as_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{label}: expected a non-empty string, got {value!r}")
    return value


def as_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ConfigError(f"{label}: expected a non-negative number, got {value!r}")
    return float(value)


def as_positive(value: Any, label: str) -> float:
    number = as_number(value, label)
    if number <= 0:
        raise ConfigError(f"{label}: must be greater than 0, got {value!r}")
    return number


def as_integer(value: Any, label: str, *, minimum: int, maximum: int | None = None) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < minimum
        or (maximum is not None and value > maximum)
    ):
        raise ConfigError(f"{label}: expected an integer >= {minimum}, got {value!r}")
    return value


def as_boolean(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{label}: expected true or false, got {value!r}")
    return value


def as_ascii(value: Any, label: str) -> str:
    text = as_string(value, label)
    try:
        text.encode("ascii")
    except UnicodeEncodeError as e:
        raise ConfigError(f"{label}: payload must be ASCII") from e
    return text


def as_object(value: Any, label: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{label}: expected an object, got {value!r}")
    return value


def as_node_id(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(f"{where}: node_id must be a positive integer, got {value!r}")
    return value


def as_list(value: Any, label: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConfigError(f"{label}: expected a list, got {type(value).__name__}")
    return value


# Options of the former JSON behaviours: they are Python rules now.
MOVED_TO_RULES = frozenset({
    "window", "schedule", "default", "defaults", "color_presets", "channels", "buttons", "type", "scroll",
    "press", "hold", "extra_alerts", "alert_timeout_seconds", "max_sends", "repeat_interval_seconds", "payload",
    "quiet_hours", "cancel_window_seconds", "connection_lost", "node_offline",
})  # fmt: skip


def check_keys(raw: Mapping[str, Any], allowed: Iterable[str], label: str) -> None:
    """Reject keys that are not in `allowed` - a typo must not silently fall back to a default."""
    allowed = tuple(allowed)
    for key in raw:
        if key not in allowed:
            if key in MOVED_TO_RULES:
                raise ConfigError(
                    f"{label}: {key!r} is no longer a JSON option - behaviour is written as a Python rule "
                    "(see 'Python rules' in the README and the examples in rules/)."
                )
            hint = difflib.get_close_matches(key, allowed, n=1)
            suggestion = f" - did you mean {hint[0]!r}?" if hint else f" (allowed: {', '.join(allowed)})"
            raise ConfigError(f"{label}: unknown key {key!r}{suggestion}")


def as_template(value: Any, label: str, fields: tuple[str, ...]) -> str:
    """A message template; `fields` are the placeholders it may use. Literal braces are `{{` `}}`."""
    text = as_string(value, label)
    try:
        text.format(**dict.fromkeys(fields, "x"))
    except (KeyError, IndexError, ValueError) as e:
        allowed = ", ".join("{" + f + "}" for f in fields)
        raise ConfigError(
            f"{label}: invalid placeholder or brace ({e!r}); "
            f"use {allowed} and write literal braces as {{{{ }}}}."
        ) from e
    return text


def as_name(raw: Mapping[str, Any], kind: str, node_id: int) -> str:
    """The optional `name` of a device ("unnamed" when absent)."""
    name = raw.get("name", "unnamed")
    if not isinstance(name, str):
        raise ConfigError(f"{kind} {node_id}: invalid name {name!r}")
    return name


def as_id_list(
    raw: Any, label: str, key: str, noun: str, known: Mapping[int, Any] | None = None
) -> tuple[int, ...]:
    """A list of node ids without duplicates; with `known`, every id must be a node id of it."""
    ids: list[int] = []
    for item in as_list(raw, f"{label}: '{key}'"):
        device_id = as_node_id(item, f"{label}: {key}")
        if known is not None and device_id not in known:
            raise ConfigError(f"{label}: {noun} {device_id} is not defined in '{key}'")
        if device_id not in ids:
            ids.append(device_id)
    return tuple(ids)


class _HasNodeId(Protocol):
    @property
    def node_id(self) -> int: ...


_T = TypeVar("_T", bound=_HasNodeId)


def parse_devices(
    raw_items: Any, parse: Callable[[dict[str, Any], int], _T], section: str
) -> dict[int, _T]:
    """Parse a section: a list of objects, each with a unique `node_id`. Result is keyed by node id."""
    items: dict[int, _T] = {}
    for index, raw in enumerate(as_list(raw_items, section), start=1):
        where = f"{section}[{index}]"
        if not isinstance(raw, dict):
            raise ConfigError(f"{where}: expected an object, got {raw!r}")
        item = parse(raw, as_node_id(raw.get("node_id"), where))
        if item.node_id in items:
            raise ConfigError(f"{section}: node id {item.node_id} is configured more than once")
        items[item.node_id] = item
    return items
