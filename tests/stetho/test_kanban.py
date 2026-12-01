"""The Kanban sensor, from databases built from the made-up SQL."""

import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from nurse.hermes import HermesReader
from nurse.settings import Action
from stetho.anomalies import AnomalyCode
from stetho.config import KANBAN_THRESHOLDS, Config, ConfigError, Language, parse_config
from stetho.databases import Waits
from stetho.i18n import load_translator
from stetho.modules.gateway.rules import RulesError
from stetho.modules.kanban import reader
from stetho.modules.kanban import sensor as kanban_sensor
from stetho.modules.kanban.rules import load_rules
from stetho.modules.kanban.sensor import KanbanSensor
from stetho.results import Item, SensorOutcome, Status

ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "hermes-0.21"
NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
RULES_FILE = ROOT / "stetho" / "modules" / "kanban" / "rules.yaml"
TASK = "t_0000abcd"
OTHER = "t_0000ef01"
MARKER = "made-up-private-text"
REPAIR = "UNBLOCK_KANBAN_TASK"


def ago(seconds: int) -> int:
    return int(NOW.timestamp()) - seconds


def config(data_dir: Path, **changes: Any) -> Config:
    document = yaml.safe_load((ROOT / "config" / "stetho.example.yaml").read_text("utf-8"))
    document["hermes"]["data_dir"] = str(data_dir)
    for name, values in changes.items():
        document["modules"][name] |= values
    return parse_config(document)


def gateway(home: Path, state: str = "running") -> None:
    home.mkdir(parents=True, exist_ok=True)
    document = {
        "gateway_state": state,
        "updated_at": NOW.isoformat(),
        "pid": 101,
        "start_time": 123456,
        "platforms": {},
    }
    (home / "gateway_state.json").write_text(json.dumps(document))


def board(path: Path, *tasks: dict[str, Any], rows: str = "") -> None:
    """A database with these tasks. A running one gets its current attempt."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript((FIXTURES / "schema" / "kanban.sql").read_text("utf-8") + rows)
        for number, given in enumerate(tasks, start=1):
            task = {
                "id": TASK,
                "title": MARKER,
                "body": MARKER,
                "result": MARKER,
                "last_failure_error": MARKER,
                "status": "running",
                "created_at": ago(9000),
                "consecutive_failures": 0,
                **given,
            }
            started = task.pop("run_started", ago(60) if task["status"] == "running" else None)
            if started is not None:
                task["current_run_id"] = number
                connection.execute(
                    "INSERT INTO task_runs (id, task_id, status, started_at, error, summary) "
                    "VALUES (?, ?, 'running', ?, ?, ?)",
                    (number, task["id"], started, MARKER, MARKER),
                )
            names = ", ".join(task)
            marks = ", ".join("?" for _ in task)
            # Column names come from the tests themselves.
            connection.execute(
                f"INSERT INTO tasks ({names}) VALUES ({marks})",  # noqa: S608
                tuple(task.values()),
            )
        connection.commit()


def run(home: Path, language: Language = Language.EN, **changes: Any) -> SensorOutcome:
    sensor = KanbanSensor(config(home, **changes), load_translator(language))
    return sensor.read(NOW, lambda _: None)


def outcome(home: Path, *tasks: dict[str, Any], **changes: Any) -> SensorOutcome:
    gateway(home)
    board(home / "kanban.db", *tasks)
    return run(home, **changes)


def only(home: Path, **task: Any) -> Item:
    (item,) = outcome(home, task).result.items
    return item


# --- The rules ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("silence", "listed"), [(900, False), (901, True)])
def test_a_running_task_is_silent_after_fifteen_minutes(
    tmp_path: Path, silence: int, listed: bool
) -> None:
    result = outcome(tmp_path, {"run_started": ago(5000), "last_heartbeat_at": ago(silence)}).result

    assert result.status is (Status.CRITICAL if listed else Status.OK)
    assert [(item.actions, item.target) for item in result.items] == (
        [((REPAIR,), TASK)] if listed else []
    )


def test_a_heartbeat_of_an_earlier_attempt_is_not_a_sign_of_life(tmp_path: Path) -> None:
    result = outcome(tmp_path, {"run_started": ago(60), "last_heartbeat_at": ago(9000)}).result

    assert (result.status, result.items) == (Status.OK, ())


def test_without_a_heartbeat_the_silence_counts_from_the_attempt(tmp_path: Path) -> None:
    item = only(tmp_path, run_started=ago(1000), started_at=ago(9000))

    assert (item.status, item.summary) == (Status.CRITICAL, "No sign of life for 16 min")


@pytest.mark.parametrize(("duration", "listed"), [(600, False), (601, True)])
def test_a_task_may_run_for_longer_than_planned(
    tmp_path: Path, duration: int, listed: bool
) -> None:
    result = outcome(
        tmp_path,
        {"run_started": ago(duration), "last_heartbeat_at": ago(1), "max_runtime_seconds": 600},
    ).result

    assert [item.status for item in result.items] == ([Status.WARN] if listed else [])
    assert all(item.actions == (REPAIR,) for item in result.items)


@pytest.mark.parametrize(
    ("task", "status", "summary"),
    [
        ({"status": "ready", "consecutive_failures": 2}, Status.WARN, "Failed 2 times in a row"),
        ({"status": "blocked", "consecutive_failures": 3}, Status.WARN, "Failed 3 times"),
        ({"status": "blocked", "block_kind": "needs_input"}, Status.INFO, "Blocked"),
        ({"consecutive_failures": 2}, Status.WARN, "Failed 2 times"),
    ],
)
def test_failing_and_blocked_tasks_have_no_action(
    tmp_path: Path, task: dict[str, Any], status: Status, summary: str
) -> None:
    item = only(tmp_path, **task)

    assert (item.status, item.actions, item.target) == (status, (), None)
    assert summary in item.summary


@pytest.mark.parametrize(
    "task",
    [
        {"status": "ready", "consecutive_failures": 1},
        {"status": "done", "consecutive_failures": 9},
        {"status": "archived", "consecutive_failures": 9},
        {"status": "todo"},
        {},
    ],
)
def test_a_task_that_needs_no_attention_is_only_counted(
    tmp_path: Path, task: dict[str, Any]
) -> None:
    result = outcome(tmp_path, task).result

    assert (result.status, result.items) == (Status.OK, ())
    assert result.summary == "No problem among the tasks (1)"
    assert [detail.value for detail in result.details] == ["1"]


def test_a_blocked_task_is_not_a_problem(tmp_path: Path) -> None:
    result = outcome(tmp_path, {"status": "blocked"}).result

    assert (result.status, [item.status for item in result.items]) == (Status.OK, [Status.INFO])


def test_an_empty_board_is_only_shown(tmp_path: Path) -> None:
    result = outcome(tmp_path).result

    assert (result.status, result.summary) == (Status.INFO, "No Kanban task")


@pytest.mark.parametrize(
    "task",
    [
        {"run_started": None},
        {"run_started": "yesterday"},
        {"run_started": ago(-400)},
        {"last_heartbeat_at": "yesterday"},
        {"max_runtime_seconds": -1},
        {"status": "ready", "consecutive_failures": "many"},
    ],
)
def test_a_task_that_cannot_be_checked_is_never_healthy(
    tmp_path: Path, task: dict[str, Any]
) -> None:
    found = outcome(tmp_path, task)

    assert found.result.status is Status.UNKNOWN
    assert [item.actions for item in found.result.items] == [()]
    assert found.anomalies


@pytest.mark.parametrize(
    ("silent_for", "status"), [(3000, "running"), (60, "running"), (3000, "blocked")]
)
def test_the_button_is_offered_when_nurse_would_accept(
    tmp_path: Path, silent_for: int, status: str
) -> None:
    result = outcome(tmp_path, {"status": status, "run_started": ago(silent_for)}).result
    # The check of NURSE reads nothing else of the action.
    task = cast(Action, SimpleNamespace(requires="task_running"))
    accepted = HermesReader(tmp_path)(task, TASK, NOW) is None

    assert any(item.actions for item in result.items) is accepted


# --- What is never read ------------------------------------------------------------------------


def test_no_title_content_or_error_is_kept(tmp_path: Path) -> None:
    found = outcome(tmp_path, {"run_started": ago(5000)}, {"id": OTHER, "status": "blocked"})

    assert len(found.result.items) == 2
    assert MARKER not in repr(found)


def test_the_queries_select_no_content() -> None:
    queries = reader._COUNTS.sql + reader._tasks_query(2).sql

    assert "SELECT *" not in queries
    for column in ("title", "body", "result", "error", "summary", "metadata"):
        assert column not in queries


@pytest.mark.parametrize(("assignee", "shown"), [("worker-1", True), (f"{MARKER} x", False)])
def test_an_assignee_is_shown_only_if_it_looks_like_a_profile(
    tmp_path: Path, assignee: str, shown: bool
) -> None:
    item = only(tmp_path, status="blocked", assignee=assignee)

    assert (assignee in [detail.value for detail in item.details]) is shown


@pytest.mark.parametrize("field", ["id", "status", "block_kind", "consecutive_failures"])
def test_a_wrong_value_never_carries_a_text_out(tmp_path: Path, field: str) -> None:
    task = {"status": "blocked", field: f"{MARKER} x"}

    found = outcome(tmp_path, task)

    assert found.anomalies
    assert MARKER not in repr(found)


def test_an_unknown_status_is_a_warning(tmp_path: Path) -> None:
    found = outcome(tmp_path, {"status": "dormant"})

    assert (found.result.status, found.result.items) == (Status.WARN, ())
    assert [item.code for item in found.anomalies] == [AnomalyCode.UNEXPECTED_VALUE]


# --- Databases that cannot be used -------------------------------------------------------------


@pytest.mark.parametrize(
    ("what", "code"),
    [
        ("missing", AnomalyCode.SOURCE_MISSING),
        ("corrupt", AnomalyCode.PARSE_ERROR),
        ("no tasks", AnomalyCode.SCHEMA_CHANGED),
        ("no runs", AnomalyCode.SCHEMA_CHANGED),
    ],
)
def test_a_database_that_cannot_be_used_is_never_healthy(
    tmp_path: Path, what: str, code: AnomalyCode
) -> None:
    gateway(tmp_path)
    if what == "corrupt":
        (tmp_path / "kanban.db").write_bytes(b"not a database" * 100)
    elif what != "missing":
        with closing(sqlite3.connect(tmp_path / "kanban.db")) as connection:
            if what == "no runs":
                schema = (FIXTURES / "schema" / "kanban.sql").read_text("utf-8")
                connection.executescript(schema + "DROP TABLE task_runs;")
            else:
                connection.execute("CREATE TABLE other (x)")

    found = run(tmp_path)

    assert (found.result.status, found.result.assessed) == (Status.UNKNOWN, True)
    assert [item.code for item in found.anomalies] == [code]


def test_too_many_tasks_to_list_are_never_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reader, "MAX_TASKS", 1)

    found = outcome(tmp_path, {"status": "blocked"}, {"id": OTHER, "status": "blocked"})

    assert (found.result.status, len(found.result.items)) == (Status.UNKNOWN, 1)


# --- Boards ------------------------------------------------------------------------------------


def silent(task: str = TASK) -> dict[str, Any]:
    return {"id": task, "run_started": ago(5000)}


def test_only_the_active_default_board_has_buttons(tmp_path: Path) -> None:
    board(tmp_path / "kanban" / "boards" / "second" / "kanban.db", silent())
    (tmp_path / "kanban" / "boards" / "empty").mkdir()

    result = outcome(tmp_path, silent()).result

    assert [(item.id, item.label, item.actions) for item in result.items] == [
        (f"default/{TASK}", f"default · {TASK}", (REPAIR,)),
        (f"second/{TASK}", f"second · {TASK}", ()),
    ]


@pytest.mark.parametrize(
    ("current", "actions"),
    [("default\n", (REPAIR,)), ("second\n", ()), ("", ()), ("x" * 300, ())],
)
def test_no_button_while_another_board_is_active(
    tmp_path: Path, current: str, actions: tuple[str, ...]
) -> None:
    (tmp_path / "kanban").mkdir(parents=True)
    (tmp_path / "kanban" / "current").write_text(current)

    result = outcome(tmp_path, silent()).result

    assert [item.actions for item in result.items] == [actions]


def test_a_board_that_disappears_is_still_expected(tmp_path: Path) -> None:
    other = tmp_path / "kanban" / "boards" / "second" / "kanban.db"
    board(other)
    gateway(tmp_path)
    board(tmp_path / "kanban.db")
    sensor = KanbanSensor(config(tmp_path), load_translator(Language.EN))
    assert sensor.read(NOW, lambda _: None).result.status is Status.INFO
    other.unlink()

    found = sensor.read(NOW, lambda _: None)

    assert found.result.status is Status.UNKNOWN
    assert [item.source for item in found.anomalies] == ["kanban/boards/second/kanban.db"]


def test_only_the_listed_boards_are_read(tmp_path: Path) -> None:
    board(tmp_path / "kanban" / "boards" / "second" / "kanban.db", silent())

    result = outcome(tmp_path, silent(), kanban={"boards": ["default"]}).result

    assert [item.id for item in result.items] == [f"default/{TASK}"]


# --- The gateway and the settings --------------------------------------------------------------


@pytest.mark.parametrize("enabled", [True, False])
def test_without_a_running_gateway_no_task_is_judged(tmp_path: Path, enabled: bool) -> None:
    gateway(tmp_path, "stopped")
    board(tmp_path / "kanban.db", silent())

    result = run(tmp_path, gateway={"enabled": enabled}).result

    assert (result.status, result.assessed, result.items) == (Status.UNKNOWN, not enabled, ())


def test_the_thresholds_can_be_changed(tmp_path: Path) -> None:
    overrides = {"silent_after_minutes": 120, "failing_streak": 5}

    result = outcome(
        tmp_path,
        silent(),
        {"id": OTHER, "status": "ready", "consecutive_failures": 4},
        kanban={"overrides": overrides},
    ).result

    assert (result.status, result.items) == (Status.OK, ())
    assert tuple(overrides) == KANBAN_THRESHOLDS


def test_a_silence_shorter_than_that_of_nurse_stops_stetho() -> None:
    with pytest.raises(RulesError, match="15 at least"):
        load_rules({"silent_after_minutes": 14})
    with pytest.raises(ConfigError, match="failing_streak"):
        config(FIXTURES, kanban={"overrides": {"failing_streak": 0}})


@pytest.mark.parametrize("change", [{"thresholds": {}}, {"repair": "reclaim"}, {"extra": 1}])
def test_wrong_rules_are_refused(tmp_path: Path, change: dict[str, object]) -> None:
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(yaml.safe_load(RULES_FILE.read_text("utf-8")) | change))

    with pytest.raises(RulesError):
        load_rules(path=path)


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("scenario", ["healthy", "degraded"])
def test_the_fixtures_have_their_words(tmp_path: Path, language: Language, scenario: str) -> None:
    gateway(tmp_path)
    board(tmp_path / "kanban.db", rows=(FIXTURES / scenario / "kanban.sql").read_text("utf-8"))

    found = run(tmp_path, language)

    assert found.anomalies == ()
    assert "Sample" not in repr(found)
    assert found.result.status is (Status.OK if scenario == "healthy" else Status.CRITICAL)


def test_every_value_of_the_adapter_has_its_words() -> None:
    adapter = reader.load_adapter()
    for language in Language:
        translator = load_translator(language)
        for group, values in (
            ("status", adapter.statuses),
            ("block_kind", adapter.block_kinds),
            ("outcome", adapter.outcomes),
        ):
            for value in values:
                assert translator.text(f"kanban.{group}.{value}")


# --- Boards that may hold tasks and cannot be listed -------------------------------------------


AS_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")


@pytest.mark.parametrize(
    "what",
    [
        pytest.param("boards refused", marks=AS_ROOT),
        pytest.param("board refused", marks=AS_ROOT),
        "linked board",
        "linked boards",
        "linked kanban",
        "strange name",
        "boards is a file",
    ],
)
def test_a_board_that_may_be_missed_is_never_healthy(tmp_path: Path, what: str) -> None:
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    boards = home / "kanban" / "boards"
    gateway(home)
    board(home / "kanban.db", {"status": "todo"})
    board(elsewhere / "boards" / "second" / "kanban.db", silent())
    refused: Path | None = None
    if what in ("boards refused", "board refused"):
        board(boards / "second" / "kanban.db", silent())
        refused = boards if what == "boards refused" else boards / "second"
    elif what == "linked board":
        boards.mkdir(parents=True)
        (boards / "second").symlink_to(elsewhere / "boards" / "second")
    elif what == "linked boards":
        boards.parent.mkdir()
        boards.symlink_to(elsewhere / "boards")
    elif what == "linked kanban":
        (home / "kanban").symlink_to(elsewhere)
    elif what == "strange name":
        board(boards / "a.b" / "kanban.db", silent())
    else:
        boards.parent.mkdir()
        boards.write_text("x")

    if refused is not None:
        refused.chmod(0)
    try:
        found = run(home)
    finally:
        if refused is not None:
            refused.chmod(0o755)

    assert (found.result.status, found.result.assessed) == (Status.UNKNOWN, True)
    assert found.result.items == ()
    assert found.anomalies


def test_an_empty_board_beside_a_missed_one_is_not_said_empty(tmp_path: Path) -> None:
    gateway(tmp_path)
    board(tmp_path / "kanban.db")
    board(tmp_path / "kanban" / "boards" / "a.b" / "kanban.db")

    assert run(tmp_path).result.status is Status.UNKNOWN


def test_a_missed_board_hides_no_problem_of_the_others(tmp_path: Path) -> None:
    board(tmp_path / "kanban" / "boards" / "a.b" / "kanban.db")

    result = outcome(tmp_path, silent()).result

    assert (result.status, len(result.items)) == (Status.CRITICAL, 1)


@pytest.mark.parametrize("target", ["real", "broken"])
def test_no_button_when_the_active_board_is_behind_a_link(tmp_path: Path, target: str) -> None:
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "current").write_text("default")
    gateway(home)
    board(home / "kanban.db", silent())
    (home / "kanban").symlink_to(elsewhere if target == "real" else tmp_path / "nowhere")

    found = run(home)

    assert [item.actions for item in found.result.items] == [()]
    assert "kanban/current" in [item.source for item in found.anomalies]


def test_locked_boards_do_not_cost_the_card_its_urgent_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    # Only the waits move this clock: the test does not depend on the speed of the machine.
    monkeypatch.setattr(kanban_sensor, "Waits", lambda sleep, seconds: Waits(sleep, seconds, clock))
    gateway(tmp_path)
    board(tmp_path / "kanban.db", silent())
    holders = []
    for name in ("second", "third", "fourth"):
        path = tmp_path / "kanban" / "boards" / name / "kanban.db"
        board(path)
        holder = sqlite3.connect(path)
        holder.execute("PRAGMA journal_mode=WAL")
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("DELETE FROM tasks")
        holder.commit()
        holders.append(holder)
    sensor = KanbanSensor(config(tmp_path), load_translator(Language.EN))
    try:
        result = sensor.read(NOW, clock.sleep).result
    finally:
        for holder in holders:
            holder.close()

    # 40 % of 5 s for the three locked boards, where each alone would wait 1.7 s: the first one
    # has all its retries, the second one gets what is left, the third one none.
    assert clock.slept == [0.2, 0.5, 1.0, 0.2]
    assert (result.status, [item.actions for item in result.items]) == (
        Status.CRITICAL,
        [(REPAIR,)],
    )


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds
