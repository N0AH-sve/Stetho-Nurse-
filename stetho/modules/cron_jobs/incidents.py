"""Reads the incidents that Hermes records on its jobs: their type and start, never their text.

They are only shown: the status of a job comes from `cron/jobs.json`.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType

from stetho.anomalies import Anomaly, AnomalyCode, received_value
from stetho.databases import MissingColumn, Query, Waits, read_table
from stetho.sources import SourceFailure

DATABASE = "cron/executions.db"
_TABLE = "cron_incidents"
# `error` and `error_sig` are never selected. The oldest first: it says since when.
_QUERY = Query(
    _TABLE,
    "SELECT job_id, state, failure_type, first_seen_at, alerted_at FROM cron_incidents "
    "WHERE state IS NULL OR state NOT IN ('resolved', 'closed') ORDER BY first_seen_at",
    max_rows=1000,
)
_FUTURE_TOLERANCE = timedelta(minutes=5)
_OLDEST_DATE = datetime(2020, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Known:
    """The values that the adapter knows."""

    open_states: tuple[str, ...]
    failure_types: tuple[str, ...]


@dataclass(frozen=True)
class Incident:
    failure_type: str | None  # None: a value the adapter does not know
    since: datetime | None  # None: a date that cannot be used
    hermes_alerted: bool = False  # Hermes has already told its operator


@dataclass(frozen=True)
class Incidents:
    by_job: Mapping[str, Incident]  # the oldest open incident of each job
    anomalies: tuple[Anomaly, ...]


def read_incidents(
    data_dir: Path, source: str, *, known: Known, now: datetime, waits: Waits
) -> Incidents:
    """`source` is the database, relative to the data directory."""
    anomalies: dict[tuple[str | None, ...], Anomaly] = {}

    def add(code: AnomalyCode, **fields: object) -> None:
        anomaly = Anomaly(code=code, module="cron_jobs", source=source, **fields)  # type: ignore[arg-type]
        anomalies[anomaly.key] = anomaly

    found = read_table(data_dir, source, _QUERY, waits=waits)
    by_job: dict[str, Incident] = {}
    if isinstance(found, SourceFailure):
        # Hermes creates the database and the table on first use.
        if found.code is not AnomalyCode.SOURCE_MISSING:
            add(found.code, reason=found.reason)
    elif isinstance(found, MissingColumn):
        add(AnomalyCode.SCHEMA_CHANGED, field=_TABLE)
    else:
        for job_id, state, failure_type, first_seen, alerted in found.rows:
            if state not in known.open_states:
                add(
                    AnomalyCode.UNEXPECTED_VALUE,
                    field=f"{_TABLE}.state",
                    received=received_value(state),
                    expected=known.open_states,
                )
                continue
            if not isinstance(job_id, str) or job_id in by_job:
                continue
            kind = failure_type if failure_type in known.failure_types else None
            if kind is None:
                add(
                    AnomalyCode.UNEXPECTED_VALUE,
                    field=f"{_TABLE}.failure_type",
                    received=received_value(failure_type),
                    expected=known.failure_types,
                )
            since = _date(first_seen, now)
            if since is None:
                add(
                    AnomalyCode.IMPLAUSIBLE_VALUE,
                    field=f"{_TABLE}.first_seen_at",
                    received=received_value(first_seen),
                )
            by_job[job_id] = Incident(None if kind is None else str(kind), since, bool(alerted))
    return Incidents(MappingProxyType(by_job), tuple(anomalies.values()))


def _date(value: object, now: datetime) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value)
    except ValueError:
        return None
    if date.utcoffset() is None or not _OLDEST_DATE <= date <= now + _FUTURE_TOLERANCE:
        return None
    return date
