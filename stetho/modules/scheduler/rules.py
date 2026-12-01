"""The thresholds of the scheduler, and the diagnosis of the dates of its ticker."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from stetho.modules.gateway.rules import RulesError
from stetho.patterns import ACTION_CODE
from stetho.results import Status
from stetho.yamlfile import load_yaml

_RULES_FILE = Path(__file__).parent / "rules.yaml"
_THRESHOLDS = ("silent_after_minutes", "failing_after_minutes")


@dataclass(frozen=True)
class Rules:
    silent_after: timedelta
    failing_after: timedelta
    repair: str


@dataclass(frozen=True)
class Verdict:
    status: Status
    summary: str  # key under scheduler.summary
    advice: str | None = None  # key under scheduler.advice
    repair: str | None = None
    since: datetime | None = None  # the date whose age the summary tells


def load_rules(overrides: Mapping[str, int] | None = None, path: Path = _RULES_FILE) -> Rules:
    document = load_yaml(path)
    if not isinstance(document, dict) or document.keys() != {"thresholds", "repair"}:
        raise RulesError("scheduler: expected thresholds and repair")
    thresholds = document["thresholds"]
    if not isinstance(thresholds, dict) or set(thresholds) != set(_THRESHOLDS):
        raise RulesError("scheduler: invalid thresholds")
    if unknown := set(overrides or {}) - set(thresholds):
        raise RulesError(f"scheduler: unknown threshold: {', '.join(sorted(unknown))}")
    values = {**thresholds, **(overrides or {})}
    if not all(
        isinstance(value, int) and not isinstance(value, bool) and value >= 1
        for value in values.values()
    ):
        raise RulesError("scheduler: invalid thresholds")
    repair = document["repair"]
    if not isinstance(repair, str) or not ACTION_CODE.fullmatch(repair):
        raise RulesError("scheduler: invalid repair")
    silent, failing = (timedelta(minutes=values[name]) for name in _THRESHOLDS)
    return Rules(silent, failing, repair)


def evaluate(
    heartbeat: datetime | None, last_success: datetime | None, rules: Rules, now: datetime
) -> Verdict:
    """The first rule that matches. A date that cannot be used is never read as healthy."""
    if heartbeat is None:
        return Verdict(Status.UNKNOWN, "unusable", "check_data")
    if now - heartbeat > rules.silent_after:
        return Verdict(Status.CRITICAL, "silent", "silent", rules.repair, heartbeat)
    if last_success is None:
        return Verdict(Status.UNKNOWN, "success_unknown", "check_logs")
    if now - last_success > rules.failing_after:
        return Verdict(Status.WARN, "failing", "check_logs", since=last_success)
    return Verdict(Status.OK, "running")
