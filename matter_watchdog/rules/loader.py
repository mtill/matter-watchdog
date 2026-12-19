"""Finds and imports the rule files and calls their `setup(w)`."""

from __future__ import annotations

import importlib.util
import inspect
import logging
import sys
from pathlib import Path

from ..config import RulesConfig
from .api import Rules
from .devices import RuleError
from .engine import RuleEngine

log = logging.getLogger(__name__)


class RulesError(RuntimeError):
    """A rule file is missing, does not import, or has no usable `setup(w)`."""


def rule_files(config: RulesConfig) -> list[Path]:
    files: list[Path] = []
    if config.directory is not None:
        if not config.directory.is_dir():
            raise RulesError(f"rules.dir {str(config.directory)!r} is not a directory.")
        files += sorted(p for p in config.directory.glob("*.py") if not p.name.startswith("_"))
    for path in config.files:
        if not path.is_file():
            raise RulesError(f"rules.files: {str(path)!r} does not exist.")
        files.append(path)
    stems = [p.stem for p in files]
    if duplicates := sorted({s for s in stems if stems.count(s) > 1}):
        raise RulesError(f"two rule files are called {duplicates}; the file name is the rule's name.")
    return files


def load_rules(engine: RuleEngine, config: RulesConfig) -> list[str]:
    """Import every rule file and run its `setup(w)`. Returns the rule names. Raises RulesError."""
    names: list[str] = []
    for directory in {p.parent for p in rule_files(config)}:  # lets a rule `import` helper modules next to it
        if str(directory) not in sys.path:
            sys.path.insert(0, str(directory))
    for path in rule_files(config):
        name = path.stem
        spec = importlib.util.spec_from_file_location(f"matter_watchdog_rules.{name}", path)
        if spec is None or spec.loader is None:
            raise RulesError(f"{path}: cannot be imported.")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module  # dataclasses, pickle & co. look the module up by name
        try:
            spec.loader.exec_module(module)
        except Exception as e:
            sys.modules.pop(spec.name, None)
            raise RulesError(f"{path.name}: error while importing: {e!r}") from e
        setup = getattr(module, "setup", None)
        if not callable(setup):
            raise RulesError(f"{path.name}: defines no `setup(w)` function.")
        try:
            if (result := setup(Rules(engine, name))) is not None:
                if inspect.iscoroutine(result):
                    result.close()
                raise RulesError(f"{path.name}: setup(w) must be a plain function (it returned {result!r}).")
        except RulesError:
            raise
        except (RuleError, ValueError, TypeError) as e:
            raise RulesError(f"{path.name}: setup(w) failed: {e}") from e
        except Exception as e:
            raise RulesError(f"{path.name}: setup(w) raised {e!r}") from e
        names.append(name)
        log.info("Loaded rules from %s.", path.name)
    engine.modules = names
    return names
