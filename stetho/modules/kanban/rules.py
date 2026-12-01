"""The thresholds of the Kanban tasks, and the diagnosis of one task."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from stetho.modules.gateway.rules import RulesError
from stetho.modules.kanban.reader import Task
from stetho.patterns import ACTION_CODE
from stetho.results import Status
from stetho.yamlfile import load_yaml

_RULES_FILE = Path(__file__).parent / "rules.yaml"
_THRESHOLDS = ("silent_after_minutes", "failing_streak")
# The silence that NURSE asks for before it reclaims a task: a lower one would offer in vain.
_NURSE_SILENCE_MINUTES = 15


@dataclass(frozen=True)
class Rules:
    silent_after: timedelta
    failing_streak: int
    repair: str


@dataclass(frozen=True)
class Verdict:
    status: Status
    summary: str  # key under kanban.summary
    advice: str | None = None  # key under kanban.advice
    repair: str | None = None
    since: datetime | None = None  # the date whose age the summary tells


def load_rules(overrides: Mapping[str, int] | None = None, path: Path = _RULES_FILE) -> Rules:
    document = load_yaml(path)
    if not isinstance(document, dict) or document.keys() != {"thresholds", "repair"}:
        raise RulesError("kanban: expected thresholds and repair")
    thresholds = document["thresholds"]
    if not isinstance(thresholds, dict) or set(thresholds) != set(_THRESHOLDS):
        raise RulesError("kanban: invalid thresholds")
    if unknown := set(overrides or {}) - set(thresholds):
        raise RulesError(f"kanban: unknown threshold: {', '.join(sorted(unknown))}")
    values = {**thresholds, **(overrides or {})}
    if not all(
        isinstance(value, int) and not isinstance(value, bool) and value >= 1
        for value in values.values()
    ):
        raise RulesError("kanban: invalid thresholds")
    if values["silent_after_minutes"] < _NURSE_SILENCE_MINUTES:
        raise RulesError(
            f"kanban: silent_after_minutes must be {_NURSE_SILENCE_MINUTES} at least, as in NURSE"
        )
    repair = document["repair"]
    if not isinstance(repair, str) or not ACTION_CODE.fullmatch(repair):
        raise RulesError("kanban: invalid repair")
    silent = timedelta(minutes=values["silent_after_minutes"])
    return Rules(silent, values["failing_streak"], repair)


def evaluate(task: Task, rules: Rules, now: datetime) -> Verdict | None:
    """The first rule that matches, or `None` for a task that needs no attention."""
    running = task.status == "running"
    if running and task.complete and task.started is not None:
        # A sign of life older than this attempt belongs to an earlier one.
        alive = max(task.started, task.heartbeat or task.started)
        if now - alive > rules.silent_after:
            return Verdict(Status.CRITICAL, "silent", "check_worker", rules.repair, alive)
        if task.max_runtime is not None and now - task.started > task.max_runtime:
            return Verdict(Status.WARN, "too_long", "check_worker", rules.repair, task.started)
    failing = task.failures is not None and task.failures >= rules.failing_streak
    if failing and task.status not in ("done", "archived"):
        return Verdict(Status.WARN, "failing", "check_failures")
    if not task.complete:
        return Verdict(Status.UNKNOWN, "unusable", "check_data")
    if task.status == "blocked":
        return Verdict(Status.INFO, "blocked")
    return None
