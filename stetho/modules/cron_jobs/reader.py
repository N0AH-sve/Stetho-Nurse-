"""Reads `cron/jobs.json`. Only identifiers, states, dates and counts leave this module.

A job also holds a prompt, a script, error texts and a name that may come from the prompt:
none of them is ever kept.
"""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from stetho.anomalies import HIDDEN, Anomaly, AnomalyCode, UnreadableReason, received_value
from stetho.databases import Waits
from stetho.modules.cron_jobs.incidents import DATABASE, Incident, Known, read_incidents
from stetho.modules.gateway.reader import Adapter as GatewayAdapter
from stetho.modules.gateway.reader import GatewayState, home_prefix, read_state_file
from stetho.modules.scheduler.reader import read_heartbeat
from stetho.sources import (
    InvalidContentError,
    Sleep,
    SourceFailure,
    check_folders,
    read_source,
)
from stetho.yamlfile import load_yaml

MODULE = "cron_jobs"
JOBS_FILE = "cron/jobs.json"
_ADAPTER_FILE = Path(__file__).parent / "adapters" / "hermes-0.21.yaml"
_MAX_BYTES = 4 * 1024 * 1024  # the limit of NURSE
# Hermes makes 12 hexadecimal characters; a job edited by hand may have another identifier.
_JOB_ID = re.compile(r"[a-z0-9]{6,32}")
# Numbers, signs, `L`, `W` and the names of months and days: no other word fits.
_CRON_NAMES = "JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC|SUN|MON|TUE|WED|THU|FRI|SAT"
_CRON_FIELD = rf"(?:[0-9*/,?#LW-]|{_CRON_NAMES}){{1,20}}"
_CRON_EXPRESSION = re.compile(rf"{_CRON_FIELD}(?: {_CRON_FIELD}){{4,5}}", re.IGNORECASE)
_MAX_MINUTES = 10_000_000
_FUTURE_TOLERANCE = timedelta(minutes=5)
_OLDEST_DATE = datetime(2020, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Adapter:
    states: tuple[str, ...]
    last_statuses: tuple[str, ...]
    open_incident_states: tuple[str, ...]
    failure_types: tuple[str, ...]


def load_adapter(path: Path = _ADAPTER_FILE) -> Adapter:
    document = load_yaml(path)
    names = Adapter.__dataclass_fields__.keys()
    if not isinstance(document, dict) or document.keys() != names:
        raise ValueError("invalid cron jobs adapter: unexpected keys")
    values: dict[str, tuple[str, ...]] = {}
    for name in names:
        items = document[name]
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            raise ValueError(f"invalid cron jobs adapter: {name} must be a list of texts")
        values[name] = tuple(items)
    return Adapter(**values)


@dataclass(frozen=True)
class Adapters:
    """The state file of the gateway tells whether the jobs are run: both formats are needed."""

    cron_jobs: Adapter
    gateway: GatewayAdapter


@dataclass(frozen=True)
class Schedule:
    kind: str  # `interval`, `cron` or `once`
    minutes: int | None = None  # for an interval
    expression: str | None = None  # for a cron line


@dataclass(frozen=True, kw_only=True)
class Job:
    id: str
    enabled: bool
    state: str | None = None  # None: absent or unknown
    state_known: bool = True  # False: a value the adapter does not know
    last_status: str | None = None  # None: never run, or a value that cannot be used
    status_known: bool = True
    failure_streak: int | None = None
    next_run: datetime | None = None
    last_run: datetime | None = None
    claimed: bool = False  # Hermes says that it is running it
    claimed_at: datetime | None = None
    # False: something that the rules need could not be used: never read as healthy.
    complete: bool = True
    has_error_text: bool = False  # the text itself is never kept
    schedule: Schedule | None = None


class _Parser:
    def __init__(self, source: str, adapter: Adapter, now: datetime) -> None:
        self.source = source
        self.adapter = adapter
        self.now = now
        # One for each problem: many jobs may share it.
        self.anomalies: dict[tuple[str | None, ...], Anomaly] = {}
        self.complete = True  # False: some jobs could not be listed

    def _add(self, code: AnomalyCode, **fields: object) -> None:
        anomaly = Anomaly(code=code, module=MODULE, source=self.source, **fields)  # type: ignore[arg-type]
        self.anomalies[anomaly.key] = anomaly

    def jobs(self, document: dict[str, object]) -> tuple[Job, ...]:
        entries = document.get("jobs")
        if not isinstance(entries, list):
            self._add(AnomalyCode.SCHEMA_CHANGED, field="jobs")
            self.complete = False
            return ()
        found: dict[str, Job] = {}
        repeated: set[str] = set()
        for entry in entries:
            job = self._job(entry)
            if job is None:
                self.complete = False
            elif job.id in found:
                repeated.add(job.id)
            else:
                found[job.id] = job
        if repeated:
            # Which one is the job cannot be told, and an action would name both.
            self._add(AnomalyCode.IMPLAUSIBLE_VALUE, field="jobs.id", received=HIDDEN)
            self.complete = False
        return tuple(job for key, job in found.items() if key not in repeated)

    def unactionable(self, document: dict[str, object]) -> bool:
        """NURSE refuses every job of a file that holds anything but jobs."""
        entries = document.get("jobs")
        return isinstance(entries, list) and not all(isinstance(item, dict) for item in entries)

    def _job(self, entry: object) -> Job | None:
        if not isinstance(entry, dict):
            self._add(AnomalyCode.SCHEMA_CHANGED, field="jobs")
            return None
        identifier = entry.get("id")
        if not isinstance(identifier, str) or not _JOB_ID.fullmatch(identifier):
            self._add(AnomalyCode.SCHEMA_CHANGED, field="jobs.id")
            return None
        enabled = entry.get("enabled")
        if not isinstance(enabled, bool):
            self._add(AnomalyCode.SCHEMA_CHANGED, field="jobs.enabled")
            return None
        complete = True
        for field in ("last_status", "next_run_at"):
            if field not in entry:
                self._add(AnomalyCode.SCHEMA_CHANGED, field=f"jobs.{field}")
                complete = False
        state, state_known = self._choice(entry.get("state"), "jobs.state", self.adapter.states)
        last_status, status_known = self._choice(
            entry.get("last_status"), "jobs.last_status", self.adapter.last_statuses
        )
        # The next run is in the future: only an old or unreadable date is refused.
        next_run, next_ok = self._date(entry.get("next_run_at"), "jobs.next_run_at", past=False)
        last_run, _ = self._date(entry.get("last_run_at"), "jobs.last_run_at")
        claimed, claimed_at, claim_ok = self._claim(entry)
        streak = entry.get("failure_streak")
        failure_streak = self._count(streak)
        if streak is not None and failure_streak is None:
            complete = False
        return Job(
            id=identifier,
            enabled=enabled,
            state=state,
            state_known=state_known,
            last_status=last_status,
            status_known=status_known,
            failure_streak=failure_streak,
            next_run=next_run,
            last_run=last_run,
            claimed=claimed,
            claimed_at=claimed_at,
            complete=complete and next_ok and claim_ok,
            has_error_text=bool(entry.get("last_error") or entry.get("last_delivery_error")),
            schedule=_schedule(entry.get("schedule")),
        )

    def _choice(
        self, value: object, field: str, expected: tuple[str, ...]
    ) -> tuple[str | None, bool]:
        if value is None:
            return None, True
        if isinstance(value, str) and value in expected:
            return value, True
        self._add(
            AnomalyCode.UNEXPECTED_VALUE,
            field=field,
            received=received_value(value),
            expected=expected,
        )
        return None, False

    def _count(self, value: object) -> int | None:
        if value is None:
            return None
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        self._add(
            AnomalyCode.IMPLAUSIBLE_VALUE,
            field="jobs.failure_streak",
            received=received_value(value),
        )
        return None

    def _date(
        self, value: object, field: str, *, past: bool = True
    ) -> tuple[datetime | None, bool]:
        """The date, and whether the field could be used: `null` can."""
        if value is None:
            return None, True
        date = None
        if isinstance(value, str):
            try:
                date = datetime.fromisoformat(value)
            except ValueError:
                date = None
        if date is None or date.utcoffset() is None:
            self._add(AnomalyCode.SCHEMA_CHANGED, field=field)
            return None, False
        if date < _OLDEST_DATE or (past and date > self.now + _FUTURE_TOLERANCE):
            self._add(AnomalyCode.IMPLAUSIBLE_VALUE, field=field, received=received_value(value))
            return None, False
        return date, True

    def _claim(self, entry: dict[str, object]) -> tuple[bool, datetime | None, bool]:
        claimed, since, usable = False, None, True
        for name in ("run_claim", "fire_claim"):
            claim = entry.get(name)
            if claim is None:
                continue
            claimed = True
            if not isinstance(claim, dict) or claim.get("at") is None:
                self._add(AnomalyCode.SCHEMA_CHANGED, field=f"jobs.{name}")
                usable = False
                continue
            date, ok = self._date(claim["at"], f"jobs.{name}.at")
            usable = usable and ok
            if date is not None:
                since = date if since is None else min(since, date)
        return claimed, since, usable


def _schedule(value: object) -> Schedule | None:
    """Rebuilt from the fields that cannot hold a text: `display` is not read."""
    if not isinstance(value, dict):
        return None
    kind = value.get("kind")
    if kind == "once":
        return Schedule("once")
    minutes = value.get("minutes")
    if (
        kind == "interval"
        and isinstance(minutes, int)
        and not isinstance(minutes, bool)
        and 0 < minutes <= _MAX_MINUTES
    ):
        return Schedule("interval", minutes=minutes)
    expression = value.get("expr")
    if kind == "cron" and isinstance(expression, str) and _CRON_EXPRESSION.fullmatch(expression):
        return Schedule("cron", expression=expression)
    return None


def _parse_object(content: bytes) -> dict[str, object]:
    try:
        document = json.loads(content)
    except (ValueError, RecursionError):
        raise InvalidContentError from None
    if not isinstance(document, dict):
        raise InvalidContentError
    return document


@dataclass(frozen=True, kw_only=True)
class JobsReading:
    profile: str
    gateway: GatewayState | None  # to tell whether the gateway runs
    has_gateway_file: bool  # False: this profile has no state file of its own
    # Those of the gateway state file, for when no `gateway` module reports them.
    file_anomalies: tuple[Anomaly, ...]
    heartbeat: datetime | None  # of the scheduler: without it, a late job is its consequence
    jobs: tuple[Job, ...]
    complete: bool  # False: the file, or some of its jobs, could not be used
    actionable: bool  # False: NURSE would refuse any action on a job of this file
    incidents: Mapping[str, Incident]  # by job identifier: only shown
    anomalies: tuple[Anomaly, ...]  # those of this module


def _read_jobs_file(data_dir: Path, source: str, sleep: Sleep) -> dict[str, object] | SourceFailure:
    try:
        check_folders(data_dir, source)
    except FileNotFoundError:
        pass  # told by the reading
    except OSError:
        return SourceFailure(AnomalyCode.SOURCE_UNREADABLE, UnreadableReason.OTHER)
    return read_source(data_dir / source, _parse_object, max_bytes=_MAX_BYTES, sleep=sleep)


def read_jobs(
    data_dir: Path, profile: str, *, adapters: Adapters, now: datetime, waits: Waits
) -> JobsReading:
    """Read the jobs of one profile. `now` must have a time zone."""
    sleep = waits.sleep
    state = read_state_file(data_dir, profile, adapter=adapters.gateway, now=now, sleep=sleep)
    missing = any(item.code is AnomalyCode.SOURCE_MISSING for item in state.anomalies)
    source = home_prefix(profile) + JOBS_FILE
    result = _read_jobs_file(data_dir, source, sleep)
    actionable = True
    if isinstance(result, SourceFailure):
        failure = Anomaly(code=result.code, module=MODULE, source=source, reason=result.reason)
        jobs: tuple[Job, ...] = ()
        complete = False
        anomalies: tuple[Anomaly, ...] = (failure,)
    else:
        parser = _Parser(source, adapters.cron_jobs, now)
        jobs = parser.jobs(result)
        actionable = not parser.unactionable(result)
        complete, anomalies = parser.complete, tuple(parser.anomalies.values())
    incidents = read_incidents(
        data_dir,
        home_prefix(profile) + DATABASE,
        known=Known(adapters.cron_jobs.open_incident_states, adapters.cron_jobs.failure_types),
        now=now,
        waits=waits,
    )
    return JobsReading(
        profile=profile,
        gateway=state.state,
        has_gateway_file=not (state.document is None and missing),
        file_anomalies=tuple(replace(item, module=MODULE) for item in state.anomalies),
        heartbeat=read_heartbeat(data_dir, profile, now=now, sleep=sleep),
        jobs=jobs,
        complete=complete,
        actionable=actionable,
        incidents=incidents.by_job,
        anomalies=(*anomalies, *incidents.anomalies),
    )
