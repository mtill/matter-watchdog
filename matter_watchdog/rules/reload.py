"""Reload without a restart: swap in new rule files / settings while the daemon keeps running.

Kept: the connection, device state, tracked sensors, arbiters (with their overrides) and `w.state`.
Restarted: every handler, timer, guard and background task of the rule files - they are loaded afresh,
`on_startup` handlers run again and every sensor's current state is replayed to them (`snapshot=True`).

Nothing is touched unless the new rules load: they are first loaded into a throw-away twin engine.
"""

from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..config import Config
    from .engine import RuleEngine


def reload_rules(engine: RuleEngine, new: Config) -> list[str]:
    """Raises RulesError (and changes nothing) if the new rules do not load. Returns the rule file names."""
    from .loader import RulesError, load_rules  # circular at import time

    rules_config = new.rules
    if rules_config is None:
        raise RulesError("the config has no 'rules' section.")
    merged = replace(engine.config, rules=rules_config)  # the device inventory cannot change while running
    load_rules(engine.twin(merged), rules_config)  # raises before we touch anything

    engine.clear_rules()
    engine.config = merged
    engine.settings = MappingProxyType(dict(rules_config.settings))
    names = load_rules(engine, rules_config)
    engine.start_rules()
    engine.replay_sensors()
    engine.history.record("reload", rules=names)
    return names
