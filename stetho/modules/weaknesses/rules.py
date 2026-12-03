"""The thresholds of the known weaknesses, and the status of each measure."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from stetho.config import WEAKNESSES_THRESHOLDS as THRESHOLDS
from stetho.modules.gateway.rules import RulesError
from stetho.results import Status
from stetho.yamlfile import load_yaml

_RULES_FILE = Path(__file__).parent / "rules.yaml"
_MIB = 1024 * 1024
_FILESYSTEM = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
_MAX_PERCENT = 100
_PERCENTS = {name for name in THRESHOLDS if name.endswith("_percent")}


@dataclass(frozen=True)
class Rules:
    thresholds: Mapping[str, int]
    network_filesystems: frozenset[str]

    def mib(self, name: str) -> int:
        return self.thresholds[name] * _MIB


def load_rules(overrides: Mapping[str, int] | None = None, path: Path = _RULES_FILE) -> Rules:
    document = load_yaml(path)
    if not isinstance(document, dict) or document.keys() != {"thresholds", "network_filesystems"}:
        raise RulesError("weaknesses: expected thresholds and network_filesystems")
    thresholds = document["thresholds"]
    if not isinstance(thresholds, dict) or set(thresholds) != set(THRESHOLDS):
        raise RulesError("weaknesses: invalid thresholds")
    if unknown := set(overrides or {}) - set(THRESHOLDS):
        raise RulesError(f"weaknesses: unknown threshold: {', '.join(sorted(unknown))}")
    values = {**thresholds, **(overrides or {})}
    for name, value in values.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise RulesError(f"weaknesses: invalid threshold: {name}")
        if name in _PERCENTS and value > _MAX_PERCENT:
            raise RulesError(f"weaknesses: a share is at most 100: {name}")
    for warn, critical in (
        ("disk_warn_free_mib", "disk_critical_free_mib"),
        ("memory_warn_mib", "memory_critical_mib"),
        ("memory_warn_percent", "memory_critical_percent"),
        ("disk_warn_used_free_mib", "disk_critical_used_free_mib"),
    ):
        if values[warn] < values[critical]:
            raise RulesError(f"weaknesses: {warn} is below {critical}")
    for warn, critical in (
        ("state_db_warn_mib", "state_db_critical_mib"),
        ("wal_warn_mib", "wal_critical_mib"),
        ("disk_warn_used_percent", "disk_critical_used_percent"),
    ):
        if values[warn] > values[critical]:
            raise RulesError(f"weaknesses: {warn} is above {critical}")
    names = document["network_filesystems"]
    if (
        not isinstance(names, list)
        or not names
        or not all(isinstance(name, str) and _FILESYSTEM.fullmatch(name) for name in names)
    ):
        raise RulesError("weaknesses: invalid network_filesystems")
    return Rules(values, frozenset(names))


def disk_status(free: int, total: int, rules: Rules) -> Status:
    """As Hermes: little space left, or a nearly full disk with not much left."""
    used = 100 if total <= 0 else (total - free) * 100 / total
    for level, status in (("critical", Status.CRITICAL), ("warn", Status.WARN)):
        if free < rules.mib(f"disk_{level}_free_mib") or (
            used >= rules.thresholds[f"disk_{level}_used_percent"]
            and free < rules.mib(f"disk_{level}_used_free_mib")
        ):
            return status
    return Status.OK


def memory_status(available: int, total: int, rules: Rules) -> Status:
    share = 0 if total <= 0 else available * 100 / total
    for level, status in (("critical", Status.CRITICAL), ("warn", Status.WARN)):
        if (
            available < rules.mib(f"memory_{level}_mib")
            or share < rules.thresholds[f"memory_{level}_percent"]
        ):
            return status
    return Status.OK


def size_status(size: int, name: str, rules: Rules) -> Status:
    """`name` is `state_db` or `wal`: more than the threshold is a problem."""
    if size > rules.mib(f"{name}_critical_mib"):
        return Status.CRITICAL
    if size > rules.mib(f"{name}_warn_mib"):
        return Status.WARN
    return Status.OK
