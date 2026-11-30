import json
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from nurse.proof import HermesProof
from nurse.settings import load_catalogue

ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "hermes-0.21"
ACTIONS = load_catalogue(ROOT / "config" / "actions.example.toml")
SINCE = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
NOW = SINCE + timedelta(seconds=90)
LATER = "2026-01-15T12:00:30+00:00"
EARLIER = "2026-01-15T11:59:30+00:00"
FUTURE = "2026-01-15T12:10:00+00:00"
JOB = "111111111111"
TASK = "t_000000a1"


def build(path: Path, *scripts: Path) -> None:
    with closing(sqlite3.connect(path)) as connection:
        for script in scripts:
            connection.executescript(script.read_text(encoding="utf-8"))


def sql(path: Path, statement: str, *values: object) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(statement, values)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    data = tmp_path / "hermes"
    shutil.copytree(FIXTURES / "degraded", data)
    schema = FIXTURES / "schema"
    build(
        data / "cron" / "executions.db",
        schema / "executions.sql",
        schema / "incidents.sql",
        data / "cron" / "executions.sql",
    )
    build(data / "kanban.db", schema / "kanban.sql", data / "kanban.sql")
    return data


def write(path: Path, document: object) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(document))


# --- Restarts ---------------------------------------------------------------------------------

RESTARTS = ["RESTART_GATEWAY", "RESTART_CONTAINER"]


def old_gateway(home: Path) -> None:
    write(
        home / "gateway_state.json",
        {"pid": 101, "start_time": 1000, "gateway_state": "running", "updated_at": EARLIER},
    )


def new_gateway(
    home: Path, changes: dict[str, object] | None = None, life: dict[str, object] | None = None
) -> None:
    state: dict[str, object] = {
        "pid": 202,
        "start_time": 2000,
        "gateway_state": "running",
        "exit_reason": None,
        "updated_at": LATER,
    }
    state.update(changes or {})
    write(home / "gateway_state.json", state)
    lifecycle: dict[str, object] = {"phase": "running", "pid": state["pid"], "started_at": LATER}
    lifecycle.update(life or {})
    write(home / "state" / "gateway.lifecycle.json", lifecycle)


def restarted(home: Path, code: str = "RESTART_GATEWAY") -> bool:
    new = {name: (home / name).read_bytes() for name in ("gateway_state.json",)}
    old_gateway(home)
    proof = HermesProof(home)
    before = proof.note(ACTIONS[code], None)
    assert before is not None
    for name, content in new.items():
        (home / name).write_bytes(content)
    return proof.shows(ACTIONS[code], None, before, SINCE, NOW)


@pytest.mark.parametrize("code", RESTARTS)
def test_a_new_serving_gateway_proves_a_restart(home: Path, code: str) -> None:
    new_gateway(home)
    assert restarted(home, code)


@pytest.mark.parametrize(
    "changes",
    [
        {"start_time": 1000},  # a container may give the same number to the new process
        {"pid": 101},
        {"gateway_state": "degraded"},
    ],
)
def test_accepted_restarts(home: Path, changes: dict[str, object]) -> None:
    new_gateway(home, changes)
    assert restarted(home)


@pytest.mark.parametrize(
    "changes",
    [
        {"pid": 101, "start_time": 1000},  # the same process
        {"pid": None},
        {"pid": True},
        {"start_time": "2000"},
        {"gateway_state": "starting"},
        {"gateway_state": "draining"},
        {"gateway_state": "stopped"},
        {"gateway_state": "startup_failed"},
        {"gateway_state": ["running"]},
        {"gateway_state": "degraded", "exit_reason": "loop_liveness_watchdog"},
        {"gateway_state": "degraded", "exit_reason": "shutdown_watchdog"},
        {"gateway_state": "degraded", "exit_reason": "made-up other reason"},
        {"gateway_state": "degraded", "exit_reason": ""},
        {"updated_at": int(SINCE.timestamp()) + 30},  # written by a command
        {"updated_at": EARLIER},
        {"updated_at": SINCE.isoformat()},
        {"updated_at": FUTURE},
        {"updated_at": "2026-01-15T12:00:30"},  # no time zone
        {"updated_at": "soon"},
    ],
)
def test_a_state_that_proves_no_restart(home: Path, changes: dict[str, object]) -> None:
    new_gateway(home, changes)
    assert not restarted(home)


@pytest.mark.parametrize(
    "life",
    [
        {"phase": "exited"},
        {"pid": 101},
        {"started_at": EARLIER},
        {"started_at": FUTURE},
        {"started_at": None},
    ],
)
def test_a_lifecycle_that_proves_no_restart(home: Path, life: dict[str, object]) -> None:
    new_gateway(home, life=life)
    assert not restarted(home)


def test_a_restart_needs_the_lifecycle_file(home: Path) -> None:
    new_gateway(home)
    (home / "state" / "gateway.lifecycle.json").unlink()
    assert not restarted(home)


def test_a_command_alone_proves_no_restart(home: Path) -> None:
    source = FIXTURES / "invalid" / "restart-written-by-cli" / "gateway_state.json"
    shutil.copy(source, home / "gateway_state.json")
    assert not restarted(home)


def test_nothing_is_noted_without_a_gateway_state(home: Path) -> None:
    (home / "gateway_state.json").unlink()
    assert HermesProof(home).note(ACTIONS["RESTART_GATEWAY"], None) is None


@pytest.mark.parametrize("missing", ["pid", "start_time"])
@pytest.mark.parametrize("value", [None, "101"])
def test_nothing_is_noted_without_both_process_values(
    home: Path, missing: str, value: object
) -> None:
    old_gateway(home)
    path = home / "gateway_state.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {missing: value}))
    assert HermesProof(home).note(ACTIONS["RESTART_GATEWAY"], None) is None


@pytest.mark.parametrize("source", ["gateway_state.json", "state/gateway.lifecycle.json"])
@pytest.mark.parametrize("content", [None, b"", b'{"pid": 2', b"[]"])
def test_a_restart_file_that_cannot_be_read_proves_nothing(
    home: Path, source: str, content: bytes | None
) -> None:
    new_gateway(home)
    if content is None:
        (home / source).unlink()
    else:
        (home / source).write_bytes(content)
    proof = HermesProof(home)
    assert not proof.shows(ACTIONS["RESTART_GATEWAY"], None, (101, 1000), SINCE, NOW)


@pytest.mark.parametrize(("ahead", "expected"), [(60, True), (61, False)])
@pytest.mark.parametrize("date", ["updated_at", "started_at"])
def test_how_far_ahead_a_restart_date_may_be(
    home: Path, date: str, ahead: int, expected: bool
) -> None:
    value: dict[str, object] = {date: (NOW + timedelta(seconds=ahead)).isoformat()}
    if date == "updated_at":
        new_gateway(home, value)
    else:
        new_gateway(home, life=value)
    proof = HermesProof(home)
    assert proof.shows(ACTIONS["RESTART_GATEWAY"], None, (101, 1000), SINCE, NOW) is expected


# --- Rerun ------------------------------------------------------------------------------------


def add_run(
    home: Path,
    status: str = "completed",
    delivery: str | None = "delivered",
    job: str = JOB,
    claimed: str = LATER,
) -> None:
    sql(
        home / "cron" / "executions.db",
        "INSERT INTO executions (id, job_id, source, process_id, pid, status, claimed_at, "
        "delivery_outcome) VALUES (?, ?, 'manual', 'made-up', 1, ?, ?, ?)",
        uuid4().hex,
        job,
        status,
        claimed,
        delivery,
    )


def ran(home: Path, **run: object) -> bool:
    proof = HermesProof(home)
    before = proof.note(ACTIONS["RERUN_JOB"], JOB)
    assert before is not None
    add_run(home, **run)  # type: ignore[arg-type]
    return proof.shows(ACTIONS["RERUN_JOB"], JOB, before, SINCE, NOW)


@pytest.mark.parametrize(
    "delivery", [None, "delivered", "queued", "not_configured", "suppressed", "suppressed_acked"]
)
def test_a_new_successful_run_proves_a_rerun(home: Path, delivery: str | None) -> None:
    assert ran(home, delivery=delivery)


@pytest.mark.parametrize(
    "run",
    [
        {"delivery": "failed"},
        {"delivery": "made-up unknown outcome"},
        {"status": "claimed"},
        {"status": "running"},
        {"status": "failed"},
        {"status": "unknown"},
        {"job": "222222222222"},
        {"claimed": EARLIER},
        {"claimed": FUTURE},
        {"claimed": "soon"},
    ],
)
def test_a_run_that_proves_no_rerun(home: Path, run: dict[str, object]) -> None:
    assert not ran(home, **run)


@pytest.mark.parametrize(
    ("status", "delivery"),
    [("failed", None), ("running", None), ("claimed", None), ("completed", "failed")],
)
@pytest.mark.parametrize("success_first", [True, False])
def test_a_success_next_to_another_new_run_proves_nothing(
    home: Path, status: str, delivery: str | None, success_first: bool
) -> None:
    proof = HermesProof(home)
    before = proof.note(ACTIONS["RERUN_JOB"], JOB)
    assert before is not None
    runs = [("completed", "delivered"), (status, delivery)]
    for run in runs if success_first else list(reversed(runs)):
        add_run(home, *run)
    assert not proof.shows(ACTIONS["RERUN_JOB"], JOB, before, SINCE, NOW)


def test_several_new_successful_runs_prove_a_rerun(home: Path) -> None:
    proof = HermesProof(home)
    before = proof.note(ACTIONS["RERUN_JOB"], JOB)
    assert before is not None
    add_run(home)
    add_run(home)
    assert proof.shows(ACTIONS["RERUN_JOB"], JOB, before, SINCE, NOW)


def test_an_earlier_successful_run_proves_nothing(home: Path) -> None:
    add_run(home)
    proof = HermesProof(home)
    before = proof.note(ACTIONS["RERUN_JOB"], JOB)
    assert before is not None
    assert not proof.shows(ACTIONS["RERUN_JOB"], JOB, before, SINCE, NOW)


def test_a_first_run_in_an_empty_history_counts(home: Path) -> None:
    sql(home / "cron" / "executions.db", "DELETE FROM executions")
    assert ran(home)


@pytest.mark.parametrize(
    ("claimed", "expected"),
    [
        (SINCE, True),
        (NOW + timedelta(seconds=60), True),
        (NOW + timedelta(seconds=61), False),
    ],
)
def test_when_a_run_may_have_been_claimed(home: Path, claimed: datetime, expected: bool) -> None:
    assert ran(home, claimed=claimed.isoformat()) is expected


# --- Pause ------------------------------------------------------------------------------------


def set_jobs(home: Path, jobs: object) -> None:
    write(home / "cron" / "jobs.json", {"jobs": jobs})


@pytest.mark.parametrize(
    ("jobs", "expected"),
    [
        ([{"id": JOB, "enabled": False}], True),
        ([{"id": JOB, "enabled": True}], False),
        ([{"id": JOB, "enabled": 0}], False),
        ([{"id": JOB}], False),
        ([], False),
        ([{"id": JOB, "enabled": False}, {"id": JOB, "enabled": False}], False),
        (None, False),
    ],
)
def test_only_a_disabled_job_proves_a_pause(home: Path, jobs: object, expected: bool) -> None:
    set_jobs(home, [{"id": JOB, "enabled": True}])
    proof = HermesProof(home)
    before = proof.note(ACTIONS["PAUSE_JOB"], JOB)
    assert before is not None
    set_jobs(home, jobs)
    assert proof.shows(ACTIONS["PAUSE_JOB"], JOB, before, SINCE, NOW) is expected


@pytest.mark.parametrize("jobs", [[], [{"id": JOB, "enabled": False}], [{"id": JOB}]])
def test_nothing_is_noted_unless_the_job_is_enabled(home: Path, jobs: object) -> None:
    set_jobs(home, jobs)
    assert HermesProof(home).note(ACTIONS["PAUSE_JOB"], JOB) is None


# --- Kanban -----------------------------------------------------------------------------------


def end_attempt(home: Path, attempt: object, outcome: str | None, ended: int | None) -> None:
    sql(
        home / "kanban.db",
        "UPDATE task_runs SET outcome = ?, ended_at = ? WHERE id = ?",
        outcome,
        ended,
        attempt,
    )


@pytest.mark.parametrize(
    ("outcome", "offset", "expected"),
    [
        ("reclaimed", 0, True),
        ("reclaimed", 30, True),
        ("reclaimed", -1, False),
        ("reclaimed", 600, False),
        ("reclaimed", None, False),
        ("completed", 30, False),
        ("stale", 30, False),
        (None, None, False),
    ],
)
def test_only_the_current_attempt_reclaimed_proves_it(
    home: Path, outcome: str | None, offset: int | None, expected: bool
) -> None:
    proof = HermesProof(home)
    before = proof.note(ACTIONS["UNBLOCK_KANBAN_TASK"], TASK)
    assert before is not None
    since = SINCE + timedelta(milliseconds=500)
    ended = None if offset is None else int(SINCE.timestamp()) + offset
    end_attempt(home, before[0], outcome, ended)
    assert proof.shows(ACTIONS["UNBLOCK_KANBAN_TASK"], TASK, before, since, NOW) is expected


def test_another_attempt_reclaimed_proves_nothing(home: Path) -> None:
    proof = HermesProof(home)
    before = proof.note(ACTIONS["UNBLOCK_KANBAN_TASK"], TASK)
    assert before is not None
    sql(
        home / "kanban.db",
        "INSERT INTO task_runs (id, task_id, status, started_at, ended_at, outcome) "
        "VALUES (9000, ?, 'reclaimed', 1, ?, 'reclaimed')",
        TASK,
        int(NOW.timestamp()),
    )
    assert not proof.shows(ACTIONS["UNBLOCK_KANBAN_TASK"], TASK, before, SINCE, NOW)


def test_nothing_is_noted_without_an_open_attempt(home: Path) -> None:
    sql(home / "kanban.db", "UPDATE tasks SET current_run_id = NULL WHERE id = ?", TASK)
    assert HermesProof(home).note(ACTIONS["UNBLOCK_KANBAN_TASK"], TASK) is None


def test_nothing_is_noted_on_another_active_board(home: Path) -> None:
    (home / "kanban").mkdir(exist_ok=True)
    (home / "kanban" / "current").write_text("made-up\n")
    assert HermesProof(home).note(ACTIONS["UNBLOCK_KANBAN_TASK"], TASK) is None


@pytest.mark.parametrize(("ahead", "expected"), [(60, True), (61, False)])
def test_how_far_ahead_a_reclaim_may_be(home: Path, ahead: int, expected: bool) -> None:
    proof = HermesProof(home)
    before = proof.note(ACTIONS["UNBLOCK_KANBAN_TASK"], TASK)
    assert before is not None
    end_attempt(home, before[0], "reclaimed", int(NOW.timestamp()) + ahead)
    assert proof.shows(ACTIONS["UNBLOCK_KANBAN_TASK"], TASK, before, SINCE, NOW) is expected


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE task_runs SET outcome = 'reclaimed' WHERE id = ?",
        "UPDATE task_runs SET task_id = 't_ffffffff' WHERE id = ?",
    ],
)
def test_nothing_is_noted_for_an_attempt_ended_or_of_another_task(home: Path, change: str) -> None:
    proof = HermesProof(home)
    before = proof.note(ACTIONS["UNBLOCK_KANBAN_TASK"], TASK)
    assert before is not None
    sql(home / "kanban.db", change, before[0])
    assert proof.note(ACTIONS["UNBLOCK_KANBAN_TASK"], TASK) is None


def test_the_noted_attempt_of_another_task_proves_nothing(home: Path) -> None:
    proof = HermesProof(home)
    before = proof.note(ACTIONS["UNBLOCK_KANBAN_TASK"], TASK)
    assert before is not None
    end_attempt(home, before[0], "reclaimed", int(NOW.timestamp()))
    assert not proof.shows(ACTIONS["UNBLOCK_KANBAN_TASK"], "t_ffffffff", before, SINCE, NOW)


# --- Unreadable -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "target", "source"),
    [
        ("RERUN_JOB", JOB, "cron/executions.db"),
        ("PAUSE_JOB", JOB, "cron/jobs.json"),
        ("UNBLOCK_KANBAN_TASK", TASK, "kanban.db"),
    ],
)
def test_an_unreadable_source_notes_and_proves_nothing(
    home: Path, code: str, target: str, source: str
) -> None:
    proof = HermesProof(home)
    (home / source).write_bytes(b"made-up broken content")
    assert proof.note(ACTIONS[code], target) is None
    assert not proof.shows(ACTIONS[code], target, (1,), SINCE, NOW)


@pytest.mark.parametrize("code", ["RERUN_JOB", "PAUSE_JOB", "UNBLOCK_KANBAN_TASK"])
def test_a_missing_target_notes_and_proves_nothing(home: Path, code: str) -> None:
    proof = HermesProof(home)
    assert proof.note(ACTIONS[code], None) is None
    assert not proof.shows(ACTIONS[code], None, (1,), SINCE, NOW)


@pytest.mark.parametrize("code", RESTARTS)
def test_a_restart_with_a_target_notes_and_proves_nothing(home: Path, code: str) -> None:
    new_gateway(home)
    proof = HermesProof(home)
    assert proof.note(ACTIONS[code], JOB) is None
    assert not proof.shows(ACTIONS[code], JOB, (101, 1000), SINCE, NOW)
