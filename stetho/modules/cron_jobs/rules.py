"""The thresholds of the cron jobs, and the diagnosis of one job."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from stetho.modules.cron_jobs.reader import Job
from stetho.modules.gateway.rules import RulesError
from stetho.patterns import ACTION_CODE
from stetho.results import Status
from stetho.yamlfile import load_yaml

_RULES_FILE = Path(__file__).parent / "rules.yaml"
_THRESHOLDS = ("late_after_minutes", "stuck_after_minutes", "failing_streak")
_REPAIRS = ("rerun", "pause")


@dataclass(frozen=True)
class Rules:
    late_after: timedelta
    stuck_after: timedelta
    failing_streak: int
    rerun: str
    pause: str


@dataclass(frozen=True)
class Verdict:
    status: Status
    summary: str  # key under cron_jobs.summary
    advice: str | None = None  # key under cron_jobs.advice
    actions: tuple[str, ...] = ()
    since: datetime | None = None  # the date whose age the summary tells
    assessed: bool = True


def load_rules(overrides: Mapping[str, int] | None = None, path: Path = _RULES_FILE) -> Rules:
    document = load_yaml(path)
    if not isinstance(document, dict) or document.keys() != {"thresholds", "repairs"}:
        raise RulesError("cron_jobs: expected thresholds and repairs")
    thresholds = document["thresholds"]
    if not isinstance(thresholds, dict) or set(thresholds) != set(_THRESHOLDS):
        raise RulesError("cron_jobs: invalid thresholds")
    if unknown := set(overrides or {}) - set(thresholds):
        raise RulesError(f"cron_jobs: unknown threshold: {', '.join(sorted(unknown))}")
    values = {**thresholds, **(overrides or {})}
    if not all(
        isinstance(value, int) and not isinstance(value, bool) and value >= 1
        for value in values.values()
    ):
        raise RulesError("cron_jobs: invalid thresholds")
    repairs = document["repairs"]
    if (
        not isinstance(repairs, dict)
        or set(repairs) != set(_REPAIRS)
        or not all(
            isinstance(code, str) and ACTION_CODE.fullmatch(code) for code in repairs.values()
        )
    ):
        raise RulesError("cron_jobs: invalid repairs")
    return Rules(
        timedelta(minutes=values["late_after_minutes"]),
        timedelta(minutes=values["stuck_after_minutes"]),
        values["failing_streak"],
        repairs["rerun"],
        repairs["pause"],
    )


def evaluate(job: Job, rules: Rules, now: datetime, *, scheduler_silent: bool) -> Verdict:
    """The first rule that matches. What cannot be used is never read as healthy."""
    if (found := _unjudged(job)) is not None:
        return found
    # Hermes refuses to run again what it says it runs, and so does NURSE.
    rerun = () if job.claimed else (rules.rerun,)
    if (found := _of_last_run(job, rules, rerun)) is not None:
        return found
    if (found := _of_timing(job, rules, now, rerun, scheduler_silent)) is not None:
        return found
    if not job.complete:
        return Verdict(Status.UNKNOWN, "unusable", "check_data")
    if job.claimed:
        return Verdict(Status.OK, "running")
    healthy = {None: "never_run", "delivery_queued": "queued"}
    return Verdict(Status.OK, healthy.get(job.last_status, "succeeded"))


def _unjudged(job: Job) -> Verdict | None:
    """What leaves the last run and the dates aside."""
    if job.state == "error":
        return Verdict(Status.WARN, "no_next_run", "check_schedule")
    if not job.status_known or not job.state_known:
        return Verdict(Status.WARN, "unknown_value", "check_version")
    if job.enabled:
        return None
    if not job.complete:
        return Verdict(Status.UNKNOWN, "unusable", "check_data")
    return Verdict(Status.INFO, job.state if job.state in ("paused", "completed") else "disabled")


def _of_last_run(job: Job, rules: Rules, rerun: tuple[str, ...]) -> Verdict | None:
    if job.last_status == "error":
        if job.failure_streak is not None and job.failure_streak >= rules.failing_streak:
            return Verdict(Status.CRITICAL, "failing", "check_failure", (*rerun, rules.pause))
        return Verdict(Status.WARN, "failed", "check_failure", rerun)
    if job.last_status == "delivery_failed":
        return Verdict(Status.WARN, "not_delivered", "check_delivery", rerun)
    if job.last_status == "blocked_config":
        return Verdict(Status.WARN, "blocked", "check_settings")
    return None


def _of_timing(
    job: Job, rules: Rules, now: datetime, rerun: tuple[str, ...], scheduler_silent: bool
) -> Verdict | None:
    if job.claimed:
        if job.claimed_at is None or now - job.claimed_at <= rules.stuck_after:
            return None
        return Verdict(Status.WARN, "stuck", "check_run", since=job.claimed_at)
    if job.next_run is None or now - job.next_run <= rules.late_after:
        return None
    if scheduler_silent:
        # A consequence: the scheduler card tells the problem.
        return Verdict(Status.UNKNOWN, "scheduler_silent", assessed=False)
    return Verdict(Status.WARN, "late", "check_late", rerun, job.next_run)
