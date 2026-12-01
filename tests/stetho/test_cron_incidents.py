"""The incidents of the cron jobs, from databases built from the made-up SQL."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from stetho.anomalies import AnomalyCode, UnreadableReason
from stetho.databases import Query, Table, Waits, read_table
from stetho.modules.cron_jobs import incidents
from stetho.modules.cron_jobs.incidents import Incidents, Known, read_incidents
from stetho.modules.cron_jobs.reader import load_adapter
from stetho.sources import SourceFailure

FIXTURES = Path(__file__).parents[1] / "fixtures" / "hermes-0.21"
NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
SOURCE = "cron/executions.db"
JOB = "abcdef012345"
MARKER = "made-up-private-text"
ADAPTER = load_adapter()


def script(path: Path, sql: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(sql)
    return path


def schema(*names: str) -> str:
    return "".join((FIXTURES / "schema" / name).read_text("utf-8") for name in names)


def database(home: Path, *incidents: tuple[object, ...]) -> Path:
    path = script(home / SOURCE, schema("executions.sql", "incidents.sql"))
    with closing(sqlite3.connect(path)) as connection:
        for number, (job_id, state, kind, since) in enumerate(incidents):
            connection.execute(
                "INSERT INTO cron_incidents (id, job_id, error_sig, state, failure_type, "
                "first_seen_at, last_seen_at, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (str(number), job_id, str(number), state, kind, since, since, MARKER),
            )
        connection.commit()
    return path


def incident(state: str = "alerted", kind: str = "auth", hour: str = "09") -> tuple[object, ...]:
    return (JOB, state, kind, f"2026-01-15T{hour}:00:00+00:00")


def no_wait() -> Waits:
    return Waits(lambda _: None, 60)


def read(home: Path) -> Incidents:
    return read_incidents(
        home,
        SOURCE,
        known=Known(ADAPTER.open_incident_states, ADAPTER.failure_types),
        now=NOW,
        waits=no_wait(),
    )


def snapshot(home: Path) -> list[tuple[str, bytes, int]]:
    return sorted(
        (str(path), path.read_bytes(), path.stat().st_mtime_ns)
        for path in home.rglob("*")
        if path.is_file()
    )


def test_the_oldest_open_incident_of_a_job_is_kept_without_its_text(tmp_path: Path) -> None:
    database(tmp_path, incident("detected", "timeout", "11"), incident(hour="09"))

    found = read(tmp_path)

    assert found.anomalies == ()
    assert (found.by_job[JOB].failure_type, found.by_job[JOB].since) == (
        "auth",
        datetime(2026, 1, 15, 9, tzinfo=UTC),
    )
    assert MARKER not in repr(found)


@pytest.mark.parametrize("state", ["resolved", "closed"])
def test_an_incident_that_is_over_is_not_shown(tmp_path: Path, state: str) -> None:
    database(tmp_path, incident(state))

    assert read(tmp_path) == Incidents({}, ())


def test_the_database_is_never_modified_and_gets_no_side_file(tmp_path: Path) -> None:
    database(tmp_path, incident())
    before = snapshot(tmp_path)

    read(tmp_path)

    assert snapshot(tmp_path) == before


def test_a_database_that_hermes_is_writing_can_be_read(tmp_path: Path) -> None:
    path = database(tmp_path)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute(
            "INSERT INTO cron_incidents (id, job_id, error_sig, state, failure_type, "
            "first_seen_at, last_seen_at, error) VALUES ('1', ?, 'x', 'detected', 'auth', ?, ?, ?)",
            (JOB, NOW.isoformat(), NOW.isoformat(), MARKER),
        )
        writer.commit()

        assert JOB in read(tmp_path).by_job


@pytest.mark.parametrize("what", ["no database", "no table"])
def test_what_hermes_has_not_created_yet_is_no_anomaly(tmp_path: Path, what: str) -> None:
    if what == "no table":
        script(tmp_path / SOURCE, schema("executions.sql"))

    assert read(tmp_path) == Incidents({}, ())


@pytest.mark.parametrize(
    ("what", "code"),
    [
        ("corrupt", AnomalyCode.PARSE_ERROR),
        ("column", AnomalyCode.SCHEMA_CHANGED),
        ("link", AnomalyCode.SOURCE_UNREADABLE),
        ("linked folder", AnomalyCode.SOURCE_UNREADABLE),
        ("folder", AnomalyCode.SOURCE_UNREADABLE),
        ("journal", AnomalyCode.SOURCE_UNREADABLE),
    ],
)
def test_a_database_that_cannot_be_used_is_told(
    tmp_path: Path, what: str, code: AnomalyCode
) -> None:
    home = tmp_path / "home"
    (home / "cron").mkdir(parents=True)
    if what == "corrupt":
        (home / SOURCE).write_bytes(b"not a database" * 100)
    elif what == "column":
        script(home / SOURCE, "CREATE TABLE cron_incidents (id TEXT, state TEXT);")
    elif what == "link":
        (home / SOURCE).symlink_to(database(tmp_path / "other", incident()))
    elif what == "linked folder":
        database(tmp_path / "other", incident())
        (home / "cron").rmdir()
        (home / "cron").symlink_to(tmp_path / "other" / "cron")
    elif what == "folder":
        (home / SOURCE).mkdir()
    else:
        database(home, incident())
        (home / f"{SOURCE}-journal").write_bytes(b"x")

    found = read(home)

    assert (found.by_job, [item.code for item in found.anomalies]) == ({}, [code])


@pytest.fixture
def locked(tmp_path: Path) -> Iterator[Path]:
    path = database(tmp_path, incident())
    with closing(sqlite3.connect(path)) as holder:
        holder.execute("PRAGMA journal_mode=WAL")
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("DELETE FROM cron_incidents")
        holder.commit()
        yield tmp_path


def test_a_locked_database_is_read_again_then_told(locked: Path) -> None:
    waits: list[float] = []

    query = Query("cron_incidents", "SELECT job_id FROM cron_incidents", 1)
    found = read_table(locked, SOURCE, query, waits=Waits(waits.append, 60))

    assert found == SourceFailure(AnomalyCode.SOURCE_UNREADABLE, UnreadableReason.LOCKED)
    assert waits == [0.2, 0.5, 1.0]


def test_the_rows_are_limited(tmp_path: Path) -> None:
    database(tmp_path, incident(), incident(), incident())

    query = Query("cron_incidents", "SELECT job_id FROM cron_incidents", 2)
    found = read_table(tmp_path, SOURCE, query, waits=no_wait())

    assert isinstance(found, Table)
    assert len(found.rows) == 2


@pytest.mark.parametrize(
    ("row", "field"),
    [
        ((JOB, f"{MARKER} x", "auth", NOW.isoformat()), "state"),
        ((JOB, "alerted", f"{MARKER} x", NOW.isoformat()), "failure_type"),
        ((JOB, "alerted", "auth", f"{MARKER} x"), "first_seen_at"),
        ((JOB, "alerted", "auth", "2030-01-01T00:00:00+00:00"), "first_seen_at"),
    ],
)
def test_a_wrong_value_is_told_without_its_text(
    tmp_path: Path, row: tuple[object, ...], field: str
) -> None:
    database(tmp_path, row)

    found = read(tmp_path)

    assert [item.field for item in found.anomalies] == [f"cron_incidents.{field}"]
    assert MARKER not in repr(found)


def test_the_fixtures_of_hermes_are_read(tmp_path: Path) -> None:
    rows = (FIXTURES / "degraded" / "cron" / "executions.sql").read_text("utf-8")
    script(tmp_path / SOURCE, schema("executions.sql", "incidents.sql") + rows)

    found = read(tmp_path)

    assert sorted(found.by_job) == ["111111111111", "555555555555"]
    assert found.anomalies == ()
    assert "Made-up" not in repr(found)


def test_the_text_of_an_incident_is_never_selected() -> None:
    query = incidents._QUERY.sql
    assert "*" not in query
    assert "error" not in query


def selected(home: Path, waits: Waits) -> object:
    query = Query("cron_incidents", "SELECT job_id, state FROM cron_incidents", 10)
    return read_table(home, SOURCE, query, waits=waits)


def test_no_attempt_follows_once_the_time_is_spent(locked: Path) -> None:
    slept: list[float] = []

    found = selected(locked, Waits(slept.append, 0, lambda: 0.0))

    assert found == SourceFailure(AnomalyCode.SOURCE_UNREADABLE, UnreadableReason.LOCKED)
    assert slept == []


@pytest.mark.parametrize(
    ("seconds", "waited"),
    [(0.2, []), (0.3, [0.2]), (0.9, [0.2, 0.5]), (60, [0.2, 0.5, 1.0])],
)
def test_the_retries_stop_with_the_shared_time(
    locked: Path, seconds: float, waited: list[float]
) -> None:
    slept: list[float] = []

    # A clock that only the waits move.
    selected(locked, Waits(slept.append, seconds, lambda: sum(slept)))

    assert slept == waited


def test_a_database_is_still_read_once_the_time_is_spent(tmp_path: Path) -> None:
    database(tmp_path, incident())

    assert selected(tmp_path, Waits(lambda _: None, 0)) == Table(True, ((JOB, "alerted"),))


def test_a_value_that_is_not_utf_8_stops_no_reading_and_names_no_lock(tmp_path: Path) -> None:
    path = database(tmp_path, incident())
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE cron_incidents SET job_id = CAST(? AS TEXT)", (b"locked\xff",))
        connection.commit()

    found = selected(tmp_path, no_wait())

    assert isinstance(found, Table)
    assert found.rows == (("locked�", "alerted"),)


def test_a_value_that_is_too_long_is_not_loaded(tmp_path: Path) -> None:
    database(tmp_path, ("x" * 100_000, "alerted", "auth", NOW.isoformat()))

    slept: list[float] = []

    found = selected(tmp_path, Waits(slept.append, 60))

    assert found == SourceFailure(AnomalyCode.SOURCE_UNREADABLE, UnreadableReason.OTHER)
    assert slept == []  # reading it again could not succeed


def test_a_large_column_that_is_not_selected_changes_nothing(tmp_path: Path) -> None:
    path = database(tmp_path, incident())
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE cron_incidents SET error = ?", ("x" * 5_000_000,))
        connection.commit()

    assert selected(tmp_path, no_wait()) == Table(True, ((JOB, "alerted"),))
