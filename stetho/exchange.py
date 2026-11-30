"""The files exchanged with NURSE: STETHO writes requests and reads what NURSE answers.

NURSE is another program, never imported: a test checks that both agree on the formats. What is
read is checked in full, so that nothing outside the API contract is ever served.
"""

import json
import os
import re
import secrets
import stat
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from stetho.anomalies import AnomalyCode
from stetho.patterns import ACTION_CODE, ACTION_TARGET, PRESCRIPTION_ID, REQUESTER

SUMMARY_NAME = "_catalogue.json"
LOG_NAME = "_log.json"
SUMMARY_MAX_AGE = timedelta(minutes=2)
SUMMARY_MAX_ADVANCE = timedelta(minutes=1)
LOG_ENTRIES = 100
_MAX_SUMMARY_BYTES = 256 * 1024
_MAX_RESULT_BYTES = 64 * 1024
_MAX_LOG_BYTES = 1024 * 1024
_MAX_EXCERPT = 2048
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?"
    r"(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])"
)
_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}")
_ANOMALIES = frozenset(item.value for item in AnomalyCode)
# Half of a Unicode pair: JSON can hold one, an answer cannot be encoded with it.
_SURROGATE = re.compile(r"[\ud800-\udfff]")
STATUSES = ("queued", "done", "refused", "failed", "timeout", "unexpected", "unverified")
_RESULT_FIELDS = frozenset(
    {
        "rx_id",
        "status",
        "refusal_reason",
        "exit_code",
        "output_excerpt",
        "anomaly",
        "started_at",
        "finished_at",
        "verified",
    }
)
_PRESCRIPTION_FIELDS = frozenset(
    {"rx_id", "action", "target", "origin", "requested_by", "created_at"}
)

type Document = dict[str, Any]


class UnreadableError(Exception):
    """A file of NURSE cannot be read, or is not what the contract describes."""


def new_identifier() -> str:
    return f"rx-{secrets.token_hex(16)}"


def _no_constant(_value: str) -> object:
    raise ValueError("not a JSON number")


def _read_json(path: Path, max_bytes: int) -> object:
    """Raises `FileNotFoundError`, or `UnreadableError` for any other doubt."""
    try:
        # No link: it could lead elsewhere. Not blocking: a pipe would hang the reading.
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise UnreadableError
            content = stream.read(max_bytes + 1)
    except FileNotFoundError:
        raise
    except OSError:
        raise UnreadableError from None
    if len(content) > max_bytes:
        raise UnreadableError
    try:
        return json.loads(content.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise UnreadableError from None


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def actions_available(results_dir: Path, now: datetime) -> bool:
    """Whether NURSE said recently that it can run actions. Any doubt means no."""
    try:
        summary = _read_json(results_dir / SUMMARY_NAME, _MAX_SUMMARY_BYTES)
    except (FileNotFoundError, UnreadableError):
        return False
    if not isinstance(summary, dict) or summary.get("actions_allowed") is not True:
        return False
    written = _moment(summary.get("written_at"))
    return written is not None and -SUMMARY_MAX_ADVANCE <= now - written <= SUMMARY_MAX_AGE


def write_prescription(folder: Path, prescription: Mapping[str, object]) -> None:
    """Writes a request for NURSE, whole or not at all. Raises `OSError`."""
    name = f"{prescription['rx_id']}.json"
    # NURSE leaves alone a name that starts with a dot.
    temporary = folder / f".{name}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(temporary, flags, 0o640)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            # Whatever the umask: NURSE deletes a request that it cannot read.
            os.fchmod(stream.fileno(), 0o640)
            json.dump(prescription, stream, ensure_ascii=True, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        # Nothing may fail after this: NURSE may run the request as soon as it is there.
        temporary.replace(folder / name)
    finally:
        temporary.unlink(missing_ok=True)


def _is_excerpt(value: object) -> bool:
    return value is None or (
        isinstance(value, str) and len(value) <= _MAX_EXCERPT and not _SURROGATE.search(value)
    )


def _is_result(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != _RESULT_FIELDS:
        return False
    reason, code = value["refusal_reason"], value["exit_code"]
    excerpt, anomaly = value["output_excerpt"], value["anomaly"]
    return (
        _matches(PRESCRIPTION_ID, value["rx_id"])
        and value["status"] in STATUSES
        and (reason is None or _matches(_CODE, reason))
        and (code is None or (isinstance(code, int) and not isinstance(code, bool)))
        and _is_excerpt(excerpt)
        and (anomaly is None or (isinstance(anomaly, str) and anomaly in _ANOMALIES))
        and all(value[k] is None or _moment(value[k]) for k in ("started_at", "finished_at"))
        and (value["verified"] is None or isinstance(value["verified"], bool))
    )


def _is_prescription(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != _PRESCRIPTION_FIELDS:
        return False
    target = value["target"]
    return (
        _matches(PRESCRIPTION_ID, value["rx_id"])
        and _matches(ACTION_CODE, value["action"])
        and (target is None or _matches(ACTION_TARGET, target))
        and value["origin"] in ("manual", "auto")
        and _matches(REQUESTER, value["requested_by"])
        and _moment(value["created_at"]) is not None
    )


def read_result(results_dir: Path, rx_id: str) -> Document | None:
    """`None` while there is no answer. `rx_id` must already be checked: it names a file."""
    try:
        result = _read_json(results_dir / f"{rx_id}.json", _MAX_RESULT_BYTES)
    except FileNotFoundError:
        if not results_dir.is_dir():
            raise UnreadableError from None  # the folder is gone, not only the answer
        return None
    if not isinstance(result, dict) or not _is_result(result) or result["rx_id"] != rx_id:
        raise UnreadableError
    return result


def read_log(results_dir: Path) -> list[Document]:
    """The public log of NURSE. A missing file is not an empty log."""
    try:
        entries = _read_json(results_dir / LOG_NAME, _MAX_LOG_BYTES)
    except FileNotFoundError:
        raise UnreadableError from None
    if not isinstance(entries, list) or len(entries) > LOG_ENTRIES:
        raise UnreadableError
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"prescription", "result"}
            or not (entry["prescription"] is None or _is_prescription(entry["prescription"]))
            or not _is_result(entry["result"])
        ):
            raise UnreadableError
    return entries
