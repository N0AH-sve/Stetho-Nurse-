"""From a request to its result, with a made-up Docker and Hermes."""

import json
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_nurse_reception import (
    ACTIONS,
    NOW,
    allow,
    check_schema,
    drop,
    journal,
    log,
    request,
    result,
    settings,
)

from nurse import __main__ as program
from nurse import reception as reception_module
from nurse import records
from nurse import runner as runner_module
from nurse.execution import Outcome
from nurse.proof import Before
from nurse.reception import Reception
from nurse.records import load_state
from nurse.runner import Runner
from nurse.settings import Action

DONE = Outcome("done", exit_code=0, output_excerpt="Ran now: succeeded.", verified=True)


class Hermes:
    def __init__(self, before: Before | None = ("noted",)) -> None:
        self.before = before

    def note(self, action: Action, target: str | None) -> Before | None:  # noqa: ARG002  # protocol
        return self.before


class Execution:
    def __init__(self, outcome: Outcome | Exception = DONE) -> None:
        self.outcome = outcome
        self.runs: list[tuple[str, str | None, Before]] = []
        self.seen: Callable[[], None] = lambda: None

    def run(self, action: Action, target: str | None, before: Before) -> Outcome:
        self.runs.append((action.code, target, before))
        self.seen()
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class Nurse:
    """An action runs only when `finish` is called."""

    def __init__(
        self,
        tmp_path: Path,
        execution: Execution | None = None,
        hermes: Hermes | None = None,
        enabled: bool = True,
        auto: bool = False,
    ) -> None:
        self.path = tmp_path
        self.moment = NOW
        self.execution = execution or Execution()
        self.waiting: list[Callable[[], None]] = []
        self.settings = replace(settings(tmp_path), manual_actions=enabled, auto_actions=auto)
        records.create_state_files(self.settings.log_dir, load_state(self.settings.log_dir))
        runner = Runner(
            hermes or Hermes(), self.execution, lambda: self.moment, self.waiting.append
        )
        self.reception = Reception(
            self.settings,
            ACTIONS,
            lambda: self.moment,
            check_hermes=allow,
            runner=runner,
        )

    def send(self, rx_id: str = "rx-1", **changes: object) -> None:
        drop(self.path, request(rx_id, **changes), f"{rx_id}.json")
        self.reception.run_once()

    def finish(self) -> None:
        self.waiting.pop(0)()
        self.reception.run_once()

    def state(self) -> records.State:
        return load_state(self.settings.log_dir)


def has_result(tmp_path: Path, rx_id: str = "rx-1") -> bool:
    return (tmp_path / "results" / f"{rx_id}.json").exists()


def test_an_accepted_request_is_recorded_run_once_and_answered(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    nurse.send()

    state = nurse.state()
    assert list(state.pending) == ["rx-1"]
    assert [(item.action, item.origin, item.restart) for item in state.launches] == [
        ("RERUN_JOB", "manual", False)
    ]
    assert not has_result(tmp_path)
    assert not (tmp_path / "prescriptions" / "rx-1.json").exists()
    assert not nurse.execution.runs

    nurse.moment = NOW + timedelta(seconds=40)
    nurse.finish()

    assert nurse.execution.runs == [("RERUN_JOB", "111111111111", ("noted",))]
    assert result(tmp_path) == {
        "rx_id": "rx-1",
        "status": "done",
        "refusal_reason": None,
        "exit_code": 0,
        "output_excerpt": "Ran now: succeeded.",
        "anomaly": None,
        "started_at": "2026-01-15T12:00:00Z",
        "finished_at": "2026-01-15T12:00:40Z",
        "verified": True,
    }
    check_schema("PrescriptionResult", result(tmp_path))
    check_schema("ActionLogEntry", log(tmp_path)[0])
    assert (nurse.state().pending, len(nurse.state().actions)) == ({}, 1)
    assert len((tmp_path / "log" / "actions.jsonl").read_text().splitlines()) == 1
    assert not (tmp_path / "log" / "journal.jsonl").exists()


def test_the_start_is_saved_before_anything_runs(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    saved: list[list[str]] = []
    nurse.execution.seen = lambda: saved.append(list(nurse.state().pending))
    nurse.send()
    nurse.finish()
    assert saved == [["rx-1"]]


def test_a_restart_is_recorded_as_one(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    nurse.send(action="RESTART_CONTAINER", target=None)
    assert [item.restart for item in nurse.state().launches] == [True]


def test_nothing_runs_while_manual_actions_are_off(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path, enabled=False)
    nurse.send()
    assert result(tmp_path)["refusal_reason"] == "execution_disabled"
    assert not nurse.waiting
    assert not nurse.state().launches


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"action": "RESTART_GATEWAY", "target": None},
        {"target": "abc"},  # a target that does not fit the action
    ],
)
def test_a_request_received_during_an_action_is_refused_and_forgotten(
    tmp_path: Path, changes: dict[str, object]
) -> None:
    nurse = Nurse(tmp_path)
    nurse.send()
    nurse.send("rx-2", **changes)

    assert result(tmp_path, "rx-2")["refusal_reason"] == "busy"
    assert len(nurse.waiting) == 1
    nurse.finish()
    assert len(nurse.execution.runs) == 1  # no queue
    assert result(tmp_path, "rx-2")["status"] == "refused"


def test_two_requests_of_the_same_pass_run_one_action(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    drop(tmp_path, request("rx-1"), "rx-1.json")
    drop(tmp_path, request("rx-2"), "rx-2.json")
    nurse.reception.run_once()
    assert len(nurse.waiting) == 1
    assert result(tmp_path, "rx-2")["refusal_reason"] == "busy"


def test_another_action_may_run_once_the_first_is_answered(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    nurse.send()
    nurse.finish()
    nurse.send("rx-2")
    assert list(nurse.state().pending) == ["rx-2"]


@pytest.mark.parametrize("during", [True, False])
def test_a_replay_of_an_action_never_runs_or_replaces_its_result(
    tmp_path: Path, during: bool
) -> None:
    nurse = Nurse(tmp_path)
    nurse.send()
    if not during:
        nurse.finish()
    nurse.send()
    if during:
        assert not has_result(tmp_path)
        nurse.finish()
    assert result(tmp_path)["status"] == "done"
    assert not nurse.waiting
    assert len(nurse.execution.runs) == 1
    assert journal(tmp_path)[-1]["result"]["refusal_reason"] == "duplicate"


def test_nothing_runs_when_no_effect_could_be_proven(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path, hermes=Hermes(before=None))
    nurse.send()
    assert result(tmp_path)["refusal_reason"] == "state_unreadable"
    assert not nurse.waiting
    assert not nurse.state().launches


@pytest.mark.parametrize("failing", ["write_state", "write_started"])
def test_nothing_runs_when_the_start_cannot_be_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    nurse = Nurse(tmp_path)
    original = records._write_atomically
    name = records.STATE_NAME if failing == "write_state" else records.STARTED_NAME

    def write(path: Path, value: object, mode: int) -> None:
        if path.name == name:
            raise OSError("made-up")
        original(path, value, mode)

    monkeypatch.setattr(records, "_write_atomically", write)
    nurse.send()
    nurse.reception.run_once()
    assert not nurse.waiting
    assert not has_result(tmp_path)
    assert (tmp_path / "prescriptions" / "rx-1.json").exists()

    monkeypatch.setattr(records, "_write_atomically", original)
    # After a restart, the request left in place is a replay if its identifier was saved.
    again = Nurse(tmp_path)
    again.reception.recover()
    again.reception.run_once()
    assert len(again.waiting) == (1 if failing == "write_started" else 0)
    assert not nurse.execution.runs


def test_a_failed_start_does_not_leave_nurse_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nurse = Nurse(tmp_path)
    start = reception_module.__dict__["start_action"]

    def fail(*_: object) -> None:
        raise OSError("made-up")

    monkeypatch.setattr(reception_module, "start_action", fail)
    nurse.send()
    monkeypatch.setattr(reception_module, "start_action", start)
    nurse.send("rx-2")
    assert list(nurse.state().pending) == ["rx-2"]


def test_a_start_saved_but_not_synced_runs_nothing_and_is_unverified_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nurse = Nurse(tmp_path)
    original = records._write_atomically

    def write(path: Path, value: object, mode: int) -> None:
        original(path, value, mode)
        if path.name == records.STATE_NAME:
            raise OSError("made-up")

    monkeypatch.setattr(records, "_write_atomically", write)
    nurse.send()
    monkeypatch.setattr(records, "_write_atomically", original)
    again = Nurse(tmp_path)
    again.reception.recover()
    again.reception.run_once()
    assert not nurse.waiting
    assert not again.waiting
    assert result(tmp_path)["status"] == "unverified"


def test_a_refusal_by_docker_ends_the_action_and_counts(tmp_path: Path) -> None:
    refused = Outcome("refused", refusal_reason="proxy_denied", anomaly="proxy_denied")
    nurse = Nurse(tmp_path, Execution(refused))
    nurse.send(action="RESTART_CONTAINER", target=None)
    nurse.finish()

    assert result(tmp_path)["refusal_reason"] == "proxy_denied"
    assert result(tmp_path)["started_at"] == "2026-01-15T12:00:00Z"
    check_schema("PrescriptionResult", result(tmp_path))
    state = nurse.state()
    assert (len(state.actions), state.recent, len(state.launches)) == (1, [], 1)
    nurse.send("rx-2", action="RESTART_CONTAINER", target=None)
    assert result(tmp_path, "rx-2")["refusal_reason"] == "too_soon"


def test_an_error_during_an_action_is_unverified_without_its_message(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    nurse = Nurse(tmp_path, Execution(ValueError("MADE-UP content")))
    nurse.send()
    nurse.finish()
    assert (result(tmp_path)["status"], result(tmp_path)["anomaly"]) == (
        "unverified",
        "action_unverified",
    )
    assert "MADE-UP" not in caplog.text + json.dumps(result(tmp_path))


def test_nurse_stays_busy_until_the_end_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    nurse = Nurse(tmp_path)
    nurse.send()
    finish_action = records.finish_action

    def fail(*_: object) -> None:
        raise OSError("made-up")

    monkeypatch.setattr(reception_module, "finish_action", fail)
    nurse.finish()
    nurse.reception.run_once()
    assert not has_result(tmp_path)
    assert caplog.text.count("cannot be written") == 1
    nurse.send("rx-2")
    assert result(tmp_path, "rx-2")["refusal_reason"] == "busy"

    monkeypatch.setattr(reception_module, "finish_action", finish_action)
    nurse.reception.run_once()
    assert result(tmp_path)["status"] == "done"
    nurse.send("rx-3")
    assert list(nurse.state().pending) == ["rx-3"]


def test_the_end_waits_for_a_state_that_can_be_read(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    nurse.send()
    path = tmp_path / "log" / "state.json"
    good = path.read_bytes()
    path.write_bytes(b"{")
    nurse.finish()
    assert not has_result(tmp_path)
    path.write_bytes(good)
    nurse.reception.run_once()
    assert result(tmp_path)["status"] == "done"


@pytest.mark.parametrize("identifiers_too", [True, False])
def test_an_action_gone_from_a_restored_state_is_recorded_again(
    tmp_path: Path, identifiers_too: bool
) -> None:
    nurse = Nurse(tmp_path)
    names = ["state.json", "started.json"] if identifiers_too else ["state.json"]
    older = {name: (tmp_path / "log" / name).read_bytes() for name in names}
    nurse.send()
    for name, content in older.items():
        (tmp_path / "log" / name).write_bytes(content)
    nurse.finish()

    assert result(tmp_path)["status"] == "done"
    state = nurse.state()
    assert (state.pending, len(state.actions), len(state.launches)) == ({}, 1, 1)
    assert "rx-1" in state.known_actions()
    assert len((tmp_path / "log" / "actions.jsonl").read_text().splitlines()) == 1
    nurse.send()
    assert not nurse.waiting
    assert result(tmp_path)["status"] == "done"


def restored_during_an_action(tmp_path: Path) -> Nurse:
    """Both state files go back to what they were before the start."""
    nurse = Nurse(tmp_path)
    names = ["state.json", "started.json"]
    older = {name: (tmp_path / "log" / name).read_bytes() for name in names}
    nurse.send()
    for name, content in older.items():
        (tmp_path / "log" / name).write_bytes(content)
    return nurse


def test_a_replay_after_a_restore_gets_no_answer_while_the_action_runs(tmp_path: Path) -> None:
    nurse = restored_during_an_action(tmp_path)
    nurse.send()
    assert not has_result(tmp_path)
    assert list(nurse.state().pending) == ["rx-1"]
    assert len(nurse.state().launches) == 1
    assert len(nurse.waiting) == 1


def test_a_restart_after_a_restore_does_not_run_the_action_again(tmp_path: Path) -> None:
    nurse = restored_during_an_action(tmp_path)
    nurse.reception.run_once()  # the action has not ended

    again = Nurse(tmp_path)
    again.reception.recover()
    again.send()
    assert result(tmp_path)["status"] == "unverified"
    assert not again.waiting


def test_a_replay_gets_no_answer_while_the_action_cannot_be_recorded_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    nurse = restored_during_an_action(tmp_path)
    start = reception_module.__dict__["start_action"]

    def fail(*_: object) -> None:
        raise OSError("made-up")

    monkeypatch.setattr(reception_module, "start_action", fail)
    nurse.send()
    nurse.finish()
    assert not has_result(tmp_path)
    assert len(nurse.waiting) == 0
    assert caplog.text.count("cannot be written") == 1

    monkeypatch.setattr(reception_module, "start_action", start)
    nurse.reception.run_once()
    assert result(tmp_path)["status"] == "done"
    assert len(nurse.execution.runs) == 1
    assert len(nurse.state().launches) == 1


@pytest.mark.parametrize(
    ("failing", "name", "stays_busy"),
    [
        ("result", "rx-1.json", True),
        ("identifiers", "started.json", True),
        ("state", "state.json", True),
        ("public log", "_log.json", False),
        ("journal", "actions.jsonl", True),
        ("folder after the state", "state.json", False),
    ],
)
def test_each_failed_write_of_the_end_keeps_one_trace_and_one_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    name: str,
    stays_busy: bool,
) -> None:
    nurse = Nurse(tmp_path)
    nurse.send()
    write, append = records._write_atomically, records.append_journal

    def failing_write(path: Path, value: object, mode: int) -> None:
        if failing == "folder after the state" and path.name == name:
            write(path, value, mode)
            raise OSError("made-up")
        if path.name == name:
            raise OSError("made-up")
        write(path, value, mode)

    def failing_append(*args: Any, **kwargs: Any) -> None:
        if failing == "journal":
            raise OSError("made-up")
        append(*args, **kwargs)

    monkeypatch.setattr(records, "_write_atomically", failing_write)
    monkeypatch.setattr(records, "append_journal", failing_append)
    nurse.finish()
    # Written on disk before the failure: the next pass finds the action ended.
    if failing == "folder after the state":
        nurse.reception.run_once()
    drop(tmp_path, request("rx-2"), "rx-2.json")
    if stays_busy:
        nurse.reception.run_once()
        assert not nurse.waiting
    monkeypatch.setattr(records, "_write_atomically", write)
    monkeypatch.setattr(records, "append_journal", append)
    nurse.reception.run_once()
    nurse.send("rx-3")

    assert result(tmp_path)["status"] == "done"
    lines = (tmp_path / "log" / "actions.jsonl").read_text().splitlines()
    assert len(lines) == 1
    assert len(nurse.execution.runs) == 1
    assert [item["result"]["rx_id"] for item in nurse.state().actions] == ["rx-1"]
    assert len(nurse.waiting) == 1  # NURSE is free again, for one action


def test_an_action_cut_by_a_stop_is_unverified_and_never_run_again(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    nurse.send()
    again = Nurse(tmp_path)
    again.reception.recover()
    again.send()
    assert result(tmp_path)["status"] == "unverified"
    assert not again.waiting


def test_a_real_thread_leaves_requests_received_meanwhile(tmp_path: Path) -> None:
    release = threading.Event()
    execution = Execution()
    threads: list[threading.Thread] = []

    def wait() -> None:
        assert release.wait(5)

    def spawn(task: Callable[[], None]) -> None:
        threads.append(threading.Thread(target=task, daemon=True))
        threads[-1].start()

    execution.seen = wait
    runner = Runner(Hermes(), execution, spawn=spawn)
    configured = replace(settings(tmp_path), manual_actions=True)
    records.create_state_files(configured.log_dir, load_state(configured.log_dir))
    service = Reception(configured, ACTIONS, lambda: NOW, check_hermes=allow, runner=runner)
    drop(tmp_path, request())
    service.run_once()
    drop(tmp_path, request("rx-2"), "rx-2.json")
    service.run_once()
    assert result(tmp_path, "rx-2")["refusal_reason"] == "busy"
    release.set()
    threads[0].join(5)
    service.run_once()
    assert result(tmp_path)["status"] == "done"


def test_the_runner_refuses_a_second_action() -> None:
    runner = Runner(Hermes(), Execution(), spawn=lambda _: None)
    runner.start("rx-1", ACTIONS["PAUSE_JOB"], "111111111111", (), "made-up")
    with pytest.raises(RuntimeError, match="already running"):
        runner.start("rx-2", ACTIONS["PAUSE_JOB"], "111111111111", (), "made-up")


@pytest.mark.parametrize("failure", [RuntimeError("made-up"), MemoryError()])
def test_without_a_thread_the_action_is_answered_unverified(failure: Exception) -> None:
    def no_thread(_: Callable[[], None]) -> None:
        raise failure

    execution = Execution()
    runner = Runner(Hermes(), execution, spawn=no_thread)
    runner.start("rx-1", ACTIONS["PAUSE_JOB"], "111111111111", (), "made-up")
    ended: Any = runner.ended()
    assert ended["status"] == "unverified"
    assert not execution.runs


def test_no_action_starts_once_a_stop_is_asked(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    drop(tmp_path, request())
    nurse.reception.run_once(lambda: True)
    assert not nurse.waiting
    assert not nurse.state().launches
    assert (tmp_path / "prescriptions" / "rx-1.json").exists()


@pytest.mark.parametrize("enabled", [True, False])
def test_the_program_gives_the_runner_to_the_reception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    configured = replace(settings(tmp_path), manual_actions=enabled)
    monkeypatch.setattr(program, "load_settings", lambda _: configured)
    monkeypatch.setattr(program, "load_catalogue", lambda _: ACTIONS)
    monkeypatch.setattr("signal.signal", lambda *_: None)
    given: dict[str, Any] = {}

    class Recording(Reception):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            given.update(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(program, "Reception", Recording)
    stop = threading.Event()
    stop.set()
    assert program.main(["--config", "unused"], stop) == 0
    assert isinstance(given["runner"], Runner) is enabled


def test_the_loop_stops_taking_requests_once_a_stop_is_asked(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    drop(tmp_path, request())
    stop = threading.Event()
    original = nurse.reception.collect

    def asked_during_the_pass() -> None:
        original()
        stop.set()

    nurse.reception.collect = asked_during_the_pass  # type: ignore[method-assign]  # test hook
    program.watch(nurse.reception, stop)
    assert not nurse.waiting
    assert (tmp_path / "prescriptions" / "rx-1.json").exists()


def test_the_thread_of_an_action_does_not_delay_a_stop() -> None:
    daemon: list[bool] = []
    ended = threading.Event()

    def task() -> None:
        daemon.append(threading.current_thread().daemon)
        ended.set()

    runner_module._in_thread(task)
    assert ended.wait(5)
    assert daemon == [True]


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit()])
def test_even_a_task_that_is_torn_down_leaves_a_result(error: BaseException) -> None:
    class Torn(Execution):
        def run(self, *_: object) -> Outcome:
            raise error

    tasks: list[Callable[[], None]] = []
    runner = Runner(Hermes(), Torn(), spawn=tasks.append)
    runner.start("rx-1", ACTIONS["PAUSE_JOB"], "111111111111", (), "made-up")
    with pytest.raises(type(error)):
        tasks[0]()
    ended: Any = runner.ended()
    assert ended["status"] == "unverified"


@pytest.mark.parametrize("enabled", [True, False])
def test_the_program_calls_docker_only_when_actions_are_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    configured = replace(settings(tmp_path), manual_actions=enabled)
    built: list[object] = []
    monkeypatch.setattr(program, "load_settings", lambda _: configured)
    monkeypatch.setattr(program, "load_catalogue", lambda _: ACTIONS)
    monkeypatch.setattr(program, "Docker", lambda *args: built.append(args))
    monkeypatch.setattr("signal.signal", lambda *_: None)
    stop = threading.Event()
    stop.set()
    assert program.main(["--config", "unused"], stop) == 0
    assert built == ([(configured.proxy_url, configured.container)] if enabled else [])


def test_a_stop_still_writes_the_action_that_ended(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    nurse.send()
    nurse.waiting.pop(0)()
    stop = threading.Event()
    stop.set()
    program.watch(nurse.reception, stop)
    assert result(tmp_path)["status"] == "done"
