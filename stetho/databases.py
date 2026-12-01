"""Reading of a Hermes SQLite database, never modified, with the retries of the anomaly rules.

The caller gives a query that names its columns: never `SELECT *`, since some hold content.
"""

import os
import sqlite3
import stat
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from stetho.anomalies import AnomalyCode, UnreadableReason
from stetho.sources import UNREADABLE_DELAYS, Sleep, SourceFailure

_BUSY_SECONDS = 0.5  # how long SQLite waits for a lock before an attempt fails
_QUERY_SECONDS = 2.0
_SIDE_FILES = ("-journal", "-wal", "-shm")


@dataclass(frozen=True)
class Query:
    table: str
    sql: str  # constant, written by STETHO
    max_rows: int
    values: tuple[int | str, ...] = ()  # for the `?` of the query


@dataclass(frozen=True)
class Table:
    """What a query returned. `present` is False when the database has no such table."""

    present: bool
    rows: tuple[tuple[object, ...], ...] = ()


@dataclass(frozen=True)
class MissingColumn:
    """The tables have not the columns that were asked: another format."""


class _UnusableError(OSError):
    """A link, something else than a file, or a database that changed while it was read."""


def _kind(path: Path) -> int | None:
    """The type of what is there, without following a link, or `None` when nothing is."""
    try:
        return stat.S_IFMT(path.lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _file(data_dir: Path, name: str) -> Path:
    """A regular file of the data folder, reached without any link below it."""
    path = data_dir.resolve(strict=True)
    parts = Path(name).parts
    for number, part in enumerate(parts, start=1):
        path = path / part
        kind = _kind(path)
        if kind is None:
            raise FileNotFoundError
        if kind != (stat.S_IFREG if number == len(parts) else stat.S_IFDIR):
            raise _UnusableError
    return path


def _in_use(path: Path) -> bool:
    """Whether a database has WAL side files. A rollback journal refuses the reading."""
    found = {}
    for suffix in _SIDE_FILES:
        kind = _kind(path.with_name(path.name + suffix))
        if kind not in (None, stat.S_IFREG):
            raise _UnusableError
        found[suffix] = kind is not None
    # With a journal, the database may hold changes that were never committed.
    if found["-journal"]:
        raise _UnusableError
    return found["-wal"] or found["-shm"]


def _identity(path: Path) -> tuple[int, int, int]:
    found = path.stat()
    return found.st_ino, found.st_size, found.st_mtime_ns


def _query(path: Path, query: Query) -> Table | MissingColumn:
    # Opened once to tell a refused access, which SQLite does not.
    os.close(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK))
    # `immutable` only for an idle database: it then creates no side file.
    idle = not _in_use(path)
    before = _identity(path)
    uri = f"{path.as_uri()}?mode=ro" + ("&immutable=1" if idle else "")
    deadline = time.monotonic() + _QUERY_SECONDS
    result: Table | MissingColumn
    with closing(sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS)) as connection:
        connection.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
        found = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (query.table,)
        ).fetchone()
        if found is None:
            result = Table(present=False)
        else:
            try:
                rows = connection.execute(query.sql, query.values).fetchmany(query.max_rows)
                result = Table(True, tuple(rows))
            except sqlite3.OperationalError as error:
                # A second table of the query may be missing too.
                if not str(error).startswith(("no such column", "no such table")):
                    raise
                result = MissingColumn()
    # A writer that came during the read may have made it wrong.
    used = _in_use(path)
    if idle and (used or _identity(path) != before):
        raise _UnusableError
    return result


def _failure(error: Exception) -> SourceFailure:
    reason = UnreadableReason.OTHER
    if isinstance(error, PermissionError):
        reason = UnreadableReason.PERMISSION_DENIED
    elif isinstance(error, sqlite3.OperationalError) and "locked" in str(error):
        reason = UnreadableReason.LOCKED
    return SourceFailure(AnomalyCode.SOURCE_UNREADABLE, reason)


def read_table(
    data_dir: Path, name: str, query: Query, *, sleep: Sleep
) -> Table | MissingColumn | SourceFailure:
    """Run one query on one table. `name` is relative to the Hermes data directory."""
    delays = iter(UNREADABLE_DELAYS)
    while True:
        try:
            return _query(_file(data_dir, name), query)
        except FileNotFoundError:
            return SourceFailure(AnomalyCode.SOURCE_MISSING)
        except (OSError, sqlite3.Error) as error:
            # A corrupt file is not a `OperationalError`: reading it again would not help.
            if type(error) is sqlite3.DatabaseError:
                return SourceFailure(AnomalyCode.PARSE_ERROR)
            delay = next(delays, None)
            if delay is None:
                return _failure(error)
        sleep(delay)
