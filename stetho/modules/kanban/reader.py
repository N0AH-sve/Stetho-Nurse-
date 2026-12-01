"""Reads the Kanban databases. Only identifiers, states, dates, counts and assignees leave.

The title, body and result of a task, and every error text, are never selected.
"""

import errno
import re
import stat
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from stetho.anomalies import Anomaly, AnomalyCode, UnreadableReason, received_value
from stetho.databases import MissingColumn, Query, Table, Waits, read_table
from stetho.patterns import PROFILE_NAME
from stetho.sources import (
    InvalidContentError,
    Sleep,
    SourceFailure,
    check_folders,
    read_source,
)
from stetho.yamlfile import load_yaml

MODULE = "kanban"
DEFAULT_BOARD = "default"
MAX_TASKS = 500
_BOARDS_DIR = "kanban/boards"
_ACTIVE_BOARD = "kanban/current"
_MAX_BOARD_BYTES = 256  # the limit of NURSE
_ADAPTER_FILE = Path(__file__).parent / "adapters" / "hermes-0.21.yaml"
_TASK_ID = re.compile(r"t_[0-9a-f]{8}")
_FUTURE_TOLERANCE = timedelta(minutes=5)
_OLDEST_DATE = datetime(2020, 1, 1, tzinfo=UTC)
_COUNTS = Query("tasks", "SELECT status, COUNT(*) FROM tasks GROUP BY status", max_rows=100)


def _tasks_query(failing_streak: int) -> Query:
    # The running ones first: should there be too many, the urgent ones are kept.
    # The start is that of the current attempt, as for NURSE.
    return Query(
        "tasks",
        "SELECT t.id, t.status, t.assignee, t.block_kind, t.consecutive_failures, "
        "t.max_runtime_seconds, t.last_heartbeat_at, r.started_at, "
        "(SELECT p.outcome FROM task_runs AS p WHERE p.task_id = t.id "
        "AND p.outcome IS NOT NULL ORDER BY p.id DESC LIMIT 1) "
        "FROM tasks AS t LEFT JOIN task_runs AS r "
        "ON r.id = t.current_run_id AND r.task_id = t.id "
        "WHERE t.status IN ('running', 'blocked') "
        "OR (t.consecutive_failures >= ? AND t.status NOT IN ('done', 'archived')) "
        "ORDER BY t.status != 'running', t.id",
        max_rows=MAX_TASKS + 1,
        values=(failing_streak,),
    )


@dataclass(frozen=True)
class Adapter:
    statuses: tuple[str, ...]
    block_kinds: tuple[str, ...]
    outcomes: tuple[str, ...]


def load_adapter(path: Path = _ADAPTER_FILE) -> Adapter:
    document = load_yaml(path)
    names = Adapter.__dataclass_fields__.keys()
    if not isinstance(document, dict) or document.keys() != names:
        raise ValueError("invalid kanban adapter: unexpected keys")
    values: dict[str, tuple[str, ...]] = {}
    for name in names:
        items = document[name]
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            raise ValueError(f"invalid kanban adapter: {name} must be a list of texts")
        values[name] = tuple(items)
    return Adapter(**values)


@dataclass(frozen=True)
class Wanted:
    """What to look for in a board."""

    adapter: Adapter
    failing_streak: int


@dataclass(frozen=True, kw_only=True)
class Task:
    id: str
    status: str
    assignee: str | None  # only if it looks like the name of a profile
    block_kind: str | None
    failures: int | None
    max_runtime: timedelta | None
    started: datetime | None  # of the current attempt
    heartbeat: datetime | None
    last_outcome: str | None
    # False: something that the rules need could not be used: never read as healthy.
    complete: bool


@dataclass(frozen=True, kw_only=True)
class Board:
    name: str
    tasks: tuple[Task, ...]  # those that may need attention
    counts: tuple[tuple[str, int], ...]  # how many tasks have each known status
    unknown_status: bool
    complete: bool  # False: the database, or some of its tasks, could not be used
    anomalies: tuple[Anomaly, ...]


class _Parser:
    def __init__(self, source: str, adapter: Adapter, now: datetime) -> None:
        self.source = source
        self.adapter = adapter
        self.now = now
        # One for each problem: many tasks may share it.
        self.anomalies: dict[tuple[str | None, ...], Anomaly] = {}
        self.complete = True
        self.unknown_status = False

    def add(self, code: AnomalyCode, **fields: object) -> None:
        anomaly = Anomaly(code=code, module=MODULE, source=self.source, **fields)  # type: ignore[arg-type]
        self.anomalies[anomaly.key] = anomaly

    def rows(self, found: Table | MissingColumn | SourceFailure) -> tuple[tuple[object, ...], ...]:
        if isinstance(found, SourceFailure):
            self.add(found.code, reason=found.reason)
        elif isinstance(found, MissingColumn) or not found.present:
            self.add(AnomalyCode.SCHEMA_CHANGED, field="tasks")
        else:
            return found.rows
        self.complete = False
        return ()

    def counts(self, rows: tuple[tuple[object, ...], ...]) -> tuple[tuple[str, int], ...]:
        found = {}
        for status, count in rows:
            if isinstance(status, str) and status in self.adapter.statuses:
                assert isinstance(count, int)  # noqa: S101 - `COUNT(*)` for the type checker
                found[status] = count
            else:
                self.unknown_status = True
                self._unexpected("tasks.status", status, self.adapter.statuses)
        return tuple((name, found[name]) for name in self.adapter.statuses if name in found)

    def _unexpected(self, field: str, value: object, expected: tuple[str, ...]) -> None:
        self.add(
            AnomalyCode.UNEXPECTED_VALUE,
            field=field,
            received=received_value(value),
            expected=expected,
        )

    def tasks(self, rows: tuple[tuple[object, ...], ...]) -> tuple[Task, ...]:
        if len(rows) > MAX_TASKS:
            self.complete = False
            self.add(AnomalyCode.IMPLAUSIBLE_VALUE, field="tasks", received=str(len(rows)))
        found = (self._task(row) for row in rows[:MAX_TASKS])
        return tuple(task for task in found if task is not None)

    def _task(self, row: tuple[object, ...]) -> Task | None:
        identifier, status, assignee, block_kind, failures, maximum, beat, started, outcome = row
        if not isinstance(status, str) or status not in self.adapter.statuses:
            return None  # already told with the counts
        if not isinstance(identifier, str) or not _TASK_ID.fullmatch(identifier):
            self.add(AnomalyCode.SCHEMA_CHANGED, field="tasks.id")
            self.complete = False
            return None
        running = status == "running"
        heartbeat, beat_ok = self._date(beat, "tasks.last_heartbeat_at")
        began, start_ok = self._date(started, "task_runs.started_at")
        limit, limit_ok = self._count(maximum, "tasks.max_runtime_seconds")
        streak, streak_ok = self._count(failures, "tasks.consecutive_failures")
        if running and began is None and start_ok:
            # A running task has a current attempt.
            self.add(AnomalyCode.SCHEMA_CHANGED, field="task_runs.started_at")
        complete = streak_ok and (not running or (beat_ok and limit_ok and began is not None))
        return Task(
            id=identifier,
            status=status,
            assignee=assignee
            if isinstance(assignee, str) and PROFILE_NAME.fullmatch(assignee)
            else None,
            block_kind=self._known(block_kind, "tasks.block_kind", self.adapter.block_kinds),
            failures=streak,
            max_runtime=None if not limit else timedelta(seconds=limit),
            started=began if running else None,
            heartbeat=heartbeat if running else None,
            last_outcome=self._known(outcome, "task_runs.outcome", self.adapter.outcomes),
            complete=complete,
        )

    def _known(self, value: object, field: str, expected: tuple[str, ...]) -> str | None:
        if value is None:
            return None
        if isinstance(value, str) and value in expected:
            return value
        self._unexpected(field, value, expected)
        return None

    def _count(self, value: object, field: str) -> tuple[int | None, bool]:
        """The number, and whether the field could be used: `null` can."""
        if value is None:
            return None, True
        if isinstance(value, int) and 0 <= value < 10**9:
            return value, True
        self.add(AnomalyCode.IMPLAUSIBLE_VALUE, field=field, received=received_value(value))
        return None, False

    def _date(self, value: object, field: str) -> tuple[datetime | None, bool]:
        """Seconds since 1970, and whether the field could be used: `null` can."""
        if value is None:
            return None, True
        date = None
        if isinstance(value, int):
            try:
                date = datetime.fromtimestamp(value, UTC)
            except (OverflowError, ValueError, OSError):
                date = None
        if date is None or not _OLDEST_DATE <= date <= self.now + _FUTURE_TOLERANCE:
            self.add(AnomalyCode.IMPLAUSIBLE_VALUE, field=field, received=received_value(value))
            return None, False
        return date, True


def database_of(board: str) -> str:
    return "kanban.db" if board == DEFAULT_BOARD else f"{_BOARDS_DIR}/{board}/kanban.db"


def read_board(data_dir: Path, board: str, *, wanted: Wanted, now: datetime, waits: Waits) -> Board:
    """`now` must have a time zone."""
    source = database_of(board)
    parser = _Parser(source, wanted.adapter, now)
    counts = parser.counts(parser.rows(read_table(data_dir, source, _COUNTS, waits=waits)))
    tasks: tuple[Task, ...] = ()
    if parser.complete:  # a database that failed once is not tried again
        query = _tasks_query(wanted.failing_streak)
        tasks = parser.tasks(parser.rows(read_table(data_dir, source, query, waits=waits)))
    return Board(
        name=board,
        tasks=tasks,
        counts=counts,
        unknown_status=parser.unknown_status,
        complete=parser.complete,
        anomalies=tuple(parser.anomalies.values()),
    )


def _unlisted(error: OSError) -> Anomaly:
    reason = (
        UnreadableReason.PERMISSION_DENIED
        if isinstance(error, PermissionError)
        else UnreadableReason.OTHER
    )
    return Anomaly(
        code=AnomalyCode.SOURCE_UNREADABLE, module=MODULE, source=_BOARDS_DIR, reason=reason
    )


def _has_database(folder: Path) -> bool:
    """Whether a board folder holds a database. Raises `OSError` when that cannot be told."""
    mode = folder.lstat().st_mode
    # A link is not followed: what it leads to cannot be told.
    if stat.S_ISLNK(mode):
        raise OSError(errno.ELOOP, "linked board folder")
    if not stat.S_ISDIR(mode):
        return False
    try:
        (folder / "kanban.db").lstat()
    except FileNotFoundError:
        return False
    return True


def discover_boards(data_dir: Path) -> tuple[tuple[str, ...], tuple[Anomaly, ...]]:
    """The other boards that have a database: a board folder may hold none yet.

    Each anomaly means that some board may be missing from the list.
    """
    try:
        check_folders(data_dir, f"{_BOARDS_DIR}/<board>")
        folders = sorted((data_dir / _BOARDS_DIR).iterdir())
    except FileNotFoundError:
        return (), ()
    except OSError as error:
        return (), (_unlisted(error),)
    names: list[str] = []
    anomalies: dict[tuple[str | None, ...], Anomaly] = {}
    for folder in folders:
        if folder.name == DEFAULT_BOARD:
            continue
        try:
            if not _has_database(folder):
                continue
        except OSError as error:
            failure = _unlisted(error)
            anomalies[failure.key] = failure
            continue
        if PROFILE_NAME.fullmatch(folder.name):
            names.append(folder.name)
        else:
            strange = Anomaly(
                code=AnomalyCode.SCHEMA_CHANGED,
                module=MODULE,
                source=_BOARDS_DIR,
                field="<board>",
            )
            anomalies[strange.key] = strange
    return tuple(names), tuple(anomalies.values())


def _board_name(content: bytes) -> str:
    name = content.strip()
    if not name:
        raise InvalidContentError
    return name.decode("utf-8", "replace")


def default_is_active(data_dir: Path, *, sleep: Sleep) -> tuple[bool, tuple[Anomaly, ...]]:
    """A command without a board acts on the active one: NURSE only handles the default one."""
    try:
        check_folders(data_dir, _ACTIVE_BOARD)
    except FileNotFoundError:
        return True, ()
    except OSError:
        failure = Anomaly(
            code=AnomalyCode.SOURCE_UNREADABLE,
            module=MODULE,
            source=_ACTIVE_BOARD,
            reason=UnreadableReason.OTHER,
        )
        return False, (failure,)
    result = read_source(
        data_dir / _ACTIVE_BOARD, _board_name, max_bytes=_MAX_BOARD_BYTES, sleep=sleep
    )
    if not isinstance(result, SourceFailure):
        return result == DEFAULT_BOARD, ()
    if result.code is AnomalyCode.SOURCE_MISSING:
        return True, ()
    failure = Anomaly(code=result.code, module=MODULE, source=_ACTIVE_BOARD, reason=result.reason)
    return False, (failure,)
