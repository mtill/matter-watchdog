"""Small field validators shared by the config parser. Every failure is a ConfigError naming the field."""

from __future__ import annotations

from typing import Any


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


def as_node_id(raw_id: Any, section: str) -> int:
    try:
        return int(raw_id)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{section}: {raw_id!r} is not a valid node id") from e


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
