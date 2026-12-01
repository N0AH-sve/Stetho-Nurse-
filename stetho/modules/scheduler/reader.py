"""Reads the ticker markers of the scheduler. Only dates leave this module.

The error text that Hermes writes after its date is never kept: it could hold a secret.
"""

import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from stetho.anomalies import Anomaly, AnomalyCode, received_value
from stetho.modules.gateway.reader import Adapter as GatewayAdapter
from stetho.modules.gateway.reader import GatewayState, home_prefix, read_state_file
from stetho.sources import InvalidContentError, Sleep, SourceFailure, read_source

MODULE = "scheduler"
HEARTBEAT = "cron/ticker_heartbeat"
LAST_SUCCESS = "cron/ticker_last_success"
LAST_ERROR = "cron/ticker_last_error"
# Seconds since 1970, with decimals.
_EPOCH = re.compile(r"[0-9]{1,12}(\.[0-9]{1,9})?")
_MAX_DATE_BYTES = 256
_MAX_ERROR_BYTES = 256 * 1024
_FUTURE_TOLERANCE = timedelta(minutes=5)
_OLDEST_DATE = datetime(2020, 1, 1, tzinfo=UTC)


def _date_text(content: bytes) -> str:
    try:
        text = content.decode("ascii").strip()
    except UnicodeDecodeError:
        raise InvalidContentError from None
    if not _EPOCH.fullmatch(text):
        raise InvalidContentError
    return text


def _first_line(content: bytes) -> str:
    # Nothing after the first line is decoded.
    return _date_text(content.partition(b"\n")[0])


@dataclass(frozen=True, kw_only=True)
class SchedulerReading:
    profile: str
    gateway: GatewayState | None  # to tell whether the gateway runs
    has_gateway_file: bool  # False: this profile has no state file of its own
    # Those of the gateway state file, for when no `gateway` module reports them.
    file_anomalies: tuple[Anomaly, ...]
    heartbeat: datetime | None
    last_success: datetime | None
    last_error: datetime | None
    anomalies: tuple[Anomaly, ...]  # those of this module


class _Marker:
    def __init__(self, data_dir: Path, profile: str, now: datetime, sleep: Sleep) -> None:
        self.prefix = home_prefix(profile)
        self.data_dir = data_dir
        self.now = now
        self.sleep = sleep
        self.anomalies: list[Anomaly] = []

    def read(
        self, name: str, *, optional: bool = False, first_line: bool = False
    ) -> datetime | None:
        source = self.prefix + name
        result = read_source(
            self.data_dir / source,
            _first_line if first_line else _date_text,
            max_bytes=_MAX_ERROR_BYTES if first_line else _MAX_DATE_BYTES,
            sleep=self.sleep,
        )
        if isinstance(result, SourceFailure):
            # Hermes removes the error after a successful pass.
            if not (optional and result.code is AnomalyCode.SOURCE_MISSING):
                self.anomalies.append(
                    Anomaly(code=result.code, module=MODULE, source=source, reason=result.reason)
                )
            return None
        try:
            date = datetime.fromtimestamp(float(result), UTC)
        except (OverflowError, ValueError, OSError):
            date = None
        if date is None or not _OLDEST_DATE <= date <= self.now + _FUTURE_TOLERANCE:
            self.anomalies.append(
                Anomaly(
                    code=AnomalyCode.IMPLAUSIBLE_VALUE,
                    module=MODULE,
                    source=source,
                    field="date",
                    received=received_value(result),
                )
            )
            return None
        return date


def read_heartbeat(data_dir: Path, profile: str, *, now: datetime, sleep: Sleep) -> datetime | None:
    """For another module. Its anomalies are left to the scheduler."""
    return _Marker(data_dir, profile, now, sleep).read(HEARTBEAT)


def read_scheduler(
    data_dir: Path, profile: str, *, adapter: GatewayAdapter, now: datetime, sleep: Sleep
) -> SchedulerReading:
    """Read the scheduler of one profile. `now` must have a time zone."""
    state = read_state_file(data_dir, profile, adapter=adapter, now=now, sleep=sleep)
    missing = any(item.code is AnomalyCode.SOURCE_MISSING for item in state.anomalies)
    markers = _Marker(data_dir, profile, now, sleep)
    heartbeat = markers.read(HEARTBEAT)
    last_success = markers.read(LAST_SUCCESS)
    last_error = markers.read(LAST_ERROR, optional=True, first_line=True)
    return SchedulerReading(
        profile=profile,
        gateway=state.state,
        has_gateway_file=not (state.document is None and missing),
        file_anomalies=tuple(replace(item, module=MODULE) for item in state.anomalies),
        heartbeat=heartbeat,
        last_success=last_success,
        last_error=last_error,
        anomalies=tuple(markers.anomalies),
    )
