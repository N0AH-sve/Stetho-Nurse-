"""Reads the deliveries that wait in `cron/deliveries.db`: their creation dates only.

`content` and `job_json` hold messages and prompts: they are never selected.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from stetho.anomalies import Anomaly, AnomalyCode, received_value
from stetho.databases import MissingColumn, Query, Waits, read_table
from stetho.modules.weaknesses.reader import MODULE
from stetho.sources import SourceFailure

DATABASE = "cron/deliveries.db"
_TABLE = "deliveries"
MAX_ROWS = 1000
# Waiting: never tried yet, or being sent. The oldest first.
_QUERY = Query(
    _TABLE,
    "SELECT created_at FROM deliveries WHERE status IN ('pending', 'delivering') "
    "ORDER BY created_at",
    max_rows=MAX_ROWS + 1,  # one more tells that some were left out
)
_FUTURE_TOLERANCE = timedelta(minutes=5)
_OLDEST_DATE = datetime(2020, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Waiting:
    """The deliveries waiting since before a date. `complete` is False when some rows were
    left out (too many, or a date that cannot be read): `count` is then a lower bound."""

    count: int
    oldest: datetime | None
    complete: bool
    anomaly: Anomaly | None = None  # a date that cannot be read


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


def read_waiting(
    data_dir: Path, prefix: str, *, before: datetime, now: datetime, waits: Waits
) -> Waiting | Anomaly | None:
    """The deliveries of a profile that wait since before `before`. None without the database
    or its table: Hermes creates them on first use."""
    source = f"{prefix}{DATABASE}"
    found = read_table(data_dir, source, _QUERY, waits=waits)
    if isinstance(found, SourceFailure):
        if found.code is AnomalyCode.SOURCE_MISSING:
            return None
        return Anomaly(code=found.code, module=MODULE, source=source, reason=found.reason)
    if isinstance(found, MissingColumn):
        return Anomaly(code=AnomalyCode.SCHEMA_CHANGED, module=MODULE, source=source, field=_TABLE)
    if not found.present:
        return None
    count = 0
    oldest: datetime | None = None
    complete = len(found.rows) <= MAX_ROWS
    anomaly = None
    for (value,) in found.rows[:MAX_ROWS]:
        date = _date(value, now)
        if date is None:
            complete = False
            anomaly = Anomaly(
                code=AnomalyCode.IMPLAUSIBLE_VALUE,
                module=MODULE,
                source=source,
                field=f"{_TABLE}.created_at",
                received=received_value(value),
            )
            continue
        if date < before:
            count += 1
            oldest = date if oldest is None else min(oldest, date)
    return Waiting(count, oldest, complete, anomaly)
