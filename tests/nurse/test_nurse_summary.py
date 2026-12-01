"""The summary of the catalogue that NURSE publishes for STETHO."""

import json
import logging
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_nurse_reception import ACTIONS, EPOCH, NOW, check_schema, result, settings
from test_nurse_wiring import Nurse

from nurse import reception as reception_module
from nurse import records


def published(tmp_path: Path) -> dict[str, Any]:
    document = json.loads((tmp_path / "results" / "_catalogue.json").read_bytes())
    check_schema("CatalogueSummary", document)
    assert isinstance(document, dict)
    return document


def later(nurse: Nurse, seconds: int) -> None:
    nurse.moment += timedelta(seconds=seconds)
    nurse.reception.run_once()


def disabled(tmp_path: Path) -> bool:
    document = published(tmp_path)
    return document["actions"] == [] and not document["actions_allowed"]


def test_the_summary_lists_the_actions_of_the_catalogue(tmp_path: Path) -> None:
    Nurse(tmp_path).reception.run_once()

    document = published(tmp_path)

    assert document["written_at"] == "2026-01-15T12:00:00Z"
    assert document["actions_allowed"] is True
    assert document["restart_allowed_at"] is None
    # The switch of automatic actions is off in the example.
    assert [(a["code"], a["target"], a["auto"], a["restart"]) for a in document["actions"]] == [
        ("RESTART_GATEWAY", None, False, True),
        ("RESTART_CONTAINER", None, False, True),
        ("RERUN_JOB", "cron_job", False, False),
        ("PAUSE_JOB", "cron_job", False, False),
        ("UNBLOCK_KANBAN_TASK", "kanban_task", False, False),
    ]
    for item in document["actions"]:
        assert item["label"] == dict(ACTIONS[item["code"]].labels)


def test_the_summary_holds_nothing_of_how_an_action_is_run(tmp_path: Path) -> None:
    Nurse(tmp_path).reception.run_once()

    document = published(tmp_path)

    assert set(document) == {"written_at", "actions_allowed", "restart_allowed_at", "actions"}
    assert all(
        set(a) == {"code", "label", "target", "auto", "restart"} for a in document["actions"]
    )
    text = json.dumps(document)
    for secret in ("argv", "--reason", "hermes cron", "[a-z0-9]", "timeout"):
        assert secret not in text


def test_the_summary_is_written_again_every_thirty_seconds(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    nurse.reception.run_once()

    later(nurse, 29)
    assert published(tmp_path)["written_at"] == "2026-01-15T12:00:00Z"

    later(nurse, 1)
    assert published(tmp_path)["written_at"] == "2026-01-15T12:00:30Z"


def test_a_clock_set_back_does_not_stop_the_summary(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    nurse.reception.run_once()

    later(nurse, -3600)

    assert published(tmp_path)["written_at"] == "2026-01-15T11:00:00Z"


def test_the_summary_goes_on_during_a_long_action(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    nurse.send()

    later(nurse, 600)

    assert nurse.waiting  # still running
    assert published(tmp_path)["written_at"] == "2026-01-15T12:10:00Z"
    assert published(tmp_path)["actions_allowed"] is True


def test_a_restart_is_announced_as_soon_as_it_starts(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    nurse.reception.run_once()
    nurse.moment += timedelta(seconds=5)

    nurse.send(action="RESTART_GATEWAY", target=None)

    assert published(tmp_path)["restart_allowed_at"] == "2026-01-15T12:02:05Z"


def test_the_countdown_ends_when_a_restart_may_be_asked_again(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    nurse.send(action="RESTART_CONTAINER", target=None)
    nurse.finish()

    later(nurse, 119)
    assert published(tmp_path)["restart_allowed_at"] == "2026-01-15T12:02:00Z"

    later(nurse, 31)
    assert published(tmp_path)["restart_allowed_at"] is None


def test_another_action_starts_no_countdown(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    nurse.send()

    assert published(tmp_path)["restart_allowed_at"] is None


def test_no_action_is_listed_while_manual_actions_are_off(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path, enabled=False)

    nurse.reception.run_once()

    assert disabled(tmp_path)
    assert published(tmp_path)["restart_allowed_at"] is None


@pytest.mark.parametrize("name", ["state.json", "started.json"])
def test_no_action_is_listed_while_the_state_is_unusable(tmp_path: Path, name: str) -> None:
    nurse = Nurse(tmp_path)
    nurse.reception.run_once()
    path = nurse.settings.log_dir / name
    sound = path.read_bytes()

    path.write_bytes(b"{")
    later(nurse, 30)
    assert disabled(tmp_path)

    path.write_bytes(sound)
    later(nurse, 30)
    assert published(tmp_path)["actions_allowed"] is True


def test_a_request_that_finds_the_state_unusable_updates_the_summary_at_once(
    tmp_path: Path,
) -> None:
    nurse = Nurse(tmp_path)
    nurse.reception.run_once()
    path = nurse.settings.log_dir / "state.json"
    sound = path.read_bytes()
    path.write_bytes(b"{")

    nurse.send("rx-1")
    assert disabled(tmp_path)

    path.write_bytes(sound)
    nurse.send("rx-2")
    assert published(tmp_path)["actions_allowed"] is True


def test_no_action_is_listed_while_nothing_more_can_be_remembered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nurse = Nurse(tmp_path)
    nurse.send(action="DELETE_ALL")
    monkeypatch.setattr(reception_module, "MAX_HANDLED", 1)

    later(nurse, 30)

    assert disabled(tmp_path)


def test_no_action_is_listed_while_too_many_requests_cannot_be_handled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nurse = Nurse(tmp_path)
    nurse.reception.run_once()
    monkeypatch.setattr(reception_module, "MAX_STUCK", 1)

    def fail(*_: object) -> None:
        raise OSError("made up")

    monkeypatch.setattr(reception_module, "append_journal", fail)
    nurse.send(action="DELETE_ALL")
    nurse.reception.run_once()  # the file left is now known as stuck

    assert disabled(tmp_path)


def test_a_summary_that_cannot_be_written_is_tried_again_and_said_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    nurse = Nurse(tmp_path)
    tried: list[int] = []

    def fail(*_: object) -> None:
        tried.append(1)
        raise OSError(f"cannot write in {tmp_path}")

    with monkeypatch.context() as patched, caplog.at_level(logging.ERROR, "nurse"):
        patched.setattr(reception_module, "write_summary", fail)
        nurse.reception.run_once()
        nurse.reception.run_once()

    assert len(tried) == 2
    assert caplog.text.count("the catalogue summary cannot be written: OSError") == 1
    assert str(tmp_path) not in caplog.text
    nurse.reception.run_once()
    assert published(tmp_path)["actions_allowed"] is True


def test_a_summary_that_cannot_be_written_stops_no_request(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)
    (nurse.settings.results_dir / "_catalogue.json").mkdir()

    nurse.send()
    nurse.finish()

    assert result(tmp_path)["status"] == "done"


@pytest.mark.parametrize("age", [30 * 86400, 0], ids=["old", "newest"])
def test_the_summary_is_never_pruned_nor_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, age: int
) -> None:
    folder = settings(tmp_path).results_dir
    monkeypatch.setattr(records, "MAX_RESULTS", 1)
    records.write_summary(folder, {})
    (folder / "kept.json").write_text("{}")
    os.utime(folder / "_catalogue.json", (EPOCH - age,) * 2)
    os.utime(folder / "kept.json", (EPOCH - 60,) * 2)

    records.prune_results(folder, NOW.timestamp())

    assert sorted(path.name for path in folder.iterdir()) == ["_catalogue.json", "kept.json"]


def test_a_request_cannot_take_the_name_of_the_summary() -> None:
    assert not records.RX_ID.fullmatch(records.SUMMARY_NAME.removesuffix(".json"))
