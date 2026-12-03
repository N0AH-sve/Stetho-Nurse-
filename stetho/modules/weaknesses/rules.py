"""The thresholds of the known weaknesses, and the status of each measure."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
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
_KEYS = {"thresholds", "network_filesystems", "scan", "other_dirs"}
_FOLDER_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}")
_MAX_FOLDERS = 20
_MAX_EVERY_MINUTES = 24 * 60
_MAX_BUDGET_SECONDS = 300
# Upper bounds, so that a mistyped value stops STETHO at start instead of every reading.
_MAX_THRESHOLD = 10_000_000  # about 10 TiB for a size in MiB
_MAX_VALUE = {
    "delivery_backlog_age_minutes": 7 * 24 * 60,
    "delivery_backlog_critical_hours": 7 * 24,
}


@dataclass(frozen=True)
class Rules:
    thresholds: Mapping[str, int]
    network_filesystems: frozenset[str]
    scan_every: timedelta
    scan_budget_seconds: int
    other_dirs: tuple[str, ...]

    def mib(self, name: str) -> int:
        return self.thresholds[name] * _MIB


def load_rules(overrides: Mapping[str, int] | None = None, path: Path = _RULES_FILE) -> Rules:
    document = load_yaml(path)
    if not isinstance(document, dict) or document.keys() != _KEYS:
        raise RulesError("weaknesses: expected " + ", ".join(sorted(_KEYS)))
    values = _thresholds(document["thresholds"], overrides or {})
    names = document["network_filesystems"]
    if (
        not isinstance(names, list)
        or not names
        or not all(isinstance(name, str) and _FILESYSTEM.fullmatch(name) for name in names)
    ):
        raise RulesError("weaknesses: invalid network_filesystems")
    every, budget = _scan(document["scan"])
    return Rules(values, frozenset(names), every, budget, _other_dirs(document["other_dirs"]))


def _thresholds(thresholds: object, overrides: Mapping[str, int]) -> dict[str, int]:
    """The thresholds of the file with the overrides, checked one by one and in pairs."""
    if not isinstance(thresholds, dict) or set(thresholds) != set(THRESHOLDS):
        raise RulesError("weaknesses: invalid thresholds")
    if unknown := set(overrides) - set(THRESHOLDS):
        raise RulesError(f"weaknesses: unknown threshold: {', '.join(sorted(unknown))}")
    values = {**thresholds, **overrides}
    for name, value in values.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise RulesError(f"weaknesses: invalid threshold: {name}")
        if name in _PERCENTS and value > _MAX_PERCENT:
            raise RulesError(f"weaknesses: a share is at most 100: {name}")
        if value > _MAX_VALUE.get(name, _MAX_THRESHOLD):
            raise RulesError(f"weaknesses: too large: {name}")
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
        ("cron_output_warn_mib", "cron_output_critical_mib"),
        ("skills_backups_warn_mib", "skills_backups_critical_mib"),
        ("skills_ledger_warn_mib", "skills_backups_critical_mib"),
        ("sessions_dir_warn_mib", "sessions_dir_critical_mib"),
        ("logs_warn_mib", "logs_critical_mib"),
        ("other_dir_warn_mib", "other_dir_critical_mib"),
        ("restart_loop_warn_starts", "restart_loop_critical_starts"),
        ("delivery_backlog_warn_count", "delivery_backlog_critical_count"),
    ):
        if values[warn] > values[critical]:
            raise RulesError(f"weaknesses: {warn} is above {critical}")
    if values["delivery_backlog_age_minutes"] >= values["delivery_backlog_critical_hours"] * 60:
        raise RulesError("weaknesses: delivery_backlog_age_minutes reaches the critical age")
    return values


def _scan(scan: object) -> tuple[timedelta, int]:
    if not isinstance(scan, dict) or scan.keys() != {"every_minutes", "time_budget_seconds"}:
        raise RulesError("weaknesses: scan expects every_minutes and time_budget_seconds")
    every, budget = scan["every_minutes"], scan["time_budget_seconds"]
    for value, highest in ((every, _MAX_EVERY_MINUTES), (budget, _MAX_BUDGET_SECONDS)):
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= highest:
            raise RulesError("weaknesses: invalid scan setting")
    return timedelta(minutes=every), budget


def _other_dirs(folders: object) -> tuple[str, ...]:
    """Relative folder names: no absolute path, and no part that starts with a dot."""
    if not isinstance(folders, list) or len(folders) > _MAX_FOLDERS:
        raise RulesError("weaknesses: invalid other_dirs")
    for folder in folders:
        if not isinstance(folder, str) or not all(
            _FOLDER_PART.fullmatch(part) for part in folder.split("/")
        ):
            raise RulesError("weaknesses: invalid other_dirs")
    if len(set(folders)) != len(folders):
        raise RulesError("weaknesses: repeated other_dirs")
    return tuple(folders)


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
    """`name` is the start of a pair of thresholds in MiB: more than the threshold is a problem."""
    if size > rules.mib(f"{name}_critical_mib"):
        return Status.CRITICAL
    if size > rules.mib(f"{name}_warn_mib"):
        return Status.WARN
    return Status.OK
