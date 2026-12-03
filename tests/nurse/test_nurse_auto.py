"""Actions that STETHO asks for without a person: when NURSE accepts them, and when it stops."""

import json
import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_nurse_reception import ACTIONS, NOW, ROOT, answer, check_schema, log, result
from test_nurse_wiring import Execution, Nurse

from nurse.execution import Outcome
from nurse.reception import AUTO_SUSPENSION, auto_suspended, summary
from nurse.records import LOG_ACTIONS, State
from nurse.settings import MAX_ACTIONS_WITH_AUTO, SettingsError, load_settings

RESTART: dict[str, Any] = {"action": "RESTART_GATEWAY", "target": None, "origin": "auto"}
UNVERIFIED = Outcome("unverified", exit_code=0, output_excerpt=None, verified=False)


def entry(status: str, minutes_ago: float, rx_id: str = "rx-0") -> dict[str, Any]:
    finished = NOW - timedelta(minutes=minutes_ago)
    return {
        "prescription": None,
        "result": answer(status, rx_id=rx_id, finished_at=finished.isoformat()),
    }


def ask(nurse: Nurse, rx_id: str = "rx-1", **changes: Any) -> None:
    """A request made just before the moment of NURSE: it is never too old."""
    made = (nurse.moment - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    nurse.send(rx_id, **{"created_at": made, **changes})


def published(tmp_path: Path) -> dict[str, Any]:
    document = json.loads((tmp_path / "results" / "_catalogue.json").read_bytes())
    check_schema("CatalogueSummary", document)
    assert isinstance(document, dict)
    return document


def autos(tmp_path: Path) -> dict[str, bool]:
    return {item["code"]: item["auto"] for item in published(tmp_path)["actions"]}


# --- Accepting a request that is marked automatic ------------------------------------------------


def test_with_the_switch_off_an_automatic_request_is_refused(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)

    nurse.send(**RESTART)

    assert result(tmp_path)["refusal_reason"] == "auto_disabled"
    assert nurse.waiting == []


def test_with_the_switch_on_the_gateway_restart_runs_as_an_automatic_action(
    tmp_path: Path,
) -> None:
    nurse = Nurse(tmp_path, auto=True)

    nurse.send(**RESTART)
    nurse.finish()

    assert result(tmp_path)["status"] == "done"
    assert [(item.action, item.origin, item.restart) for item in nurse.state().launches] == [
        ("RESTART_GATEWAY", "auto", True)
    ]
    assert log(tmp_path)[0]["prescription"]["origin"] == "auto"


@pytest.mark.parametrize(
    ("code", "target"),
    [
        ("RERUN_JOB", "111111111111"),
        ("PAUSE_JOB", "111111111111"),
        ("RESTART_CONTAINER", None),
        ("UNBLOCK_KANBAN_TASK", "t_0000abcd"),
    ],
)
def test_no_other_action_runs_by_itself_whatever_the_switch(
    tmp_path: Path, code: str, target: str | None
) -> None:
    nurse = Nurse(tmp_path, auto=True)

    nurse.send(action=code, target=target, origin="auto")

    assert result(tmp_path)["refusal_reason"] == "auto_disabled"
    assert nurse.waiting == []


def test_the_switch_does_not_touch_the_buttons(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path)

    nurse.send(action="RESTART_GATEWAY", target=None, origin="manual")
    nurse.finish()

    assert result(tmp_path)["status"] == "done"


def test_an_automatic_request_is_checked_like_any_other(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path, auto=True)
    nurse.send("rx-1", **{**RESTART, "target": "111111111111"})
    assert result(tmp_path, "rx-1")["refusal_reason"] == "invalid_target"

    nurse.send("rx-2", **RESTART)
    nurse.send("rx-3", **RESTART)  # one runs at a time
    assert result(tmp_path, "rx-3")["refusal_reason"] == "busy"
    nurse.finish()
    nurse.moment += timedelta(seconds=60)
    ask(nurse, "rx-4", **RESTART)
    assert result(tmp_path, "rx-4")["refusal_reason"] == "too_soon"


def test_no_more_than_two_run_in_an_hour_even_with_the_switch_on(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path, auto=True)
    reasons = []
    for number in range(3):
        ask(nurse, f"rx-{number}", **RESTART)
        if number < 2:
            nurse.finish()
        reasons.append(result(tmp_path, f"rx-{number}").get("refusal_reason"))
        nurse.moment += timedelta(minutes=3)

    assert reasons == [None, None, "rate_limited"]


# --- The suspension after an action that could not be verified ----------------------------------


def run_unverified(nurse: Nurse, origin: str = "manual") -> None:
    nurse.execution.outcome = UNVERIFIED
    ask(nurse, "rx-u", **{**RESTART, "origin": origin})
    nurse.finish()
    nurse.execution.outcome = Execution().outcome
    assert result(nurse.path, "rx-u")["status"] == "unverified"


@pytest.mark.parametrize("origin", ["manual", "auto"])
def test_after_an_unverified_action_nothing_runs_by_itself_for_an_hour(
    tmp_path: Path, origin: str
) -> None:
    nurse = Nurse(tmp_path, auto=True)
    run_unverified(nurse, origin)

    nurse.moment += timedelta(minutes=30)
    ask(nurse, "rx-1", **RESTART)
    assert result(tmp_path, "rx-1")["refusal_reason"] == "auto_disabled"

    nurse.moment += AUTO_SUSPENSION
    ask(nurse, "rx-2", **RESTART)
    nurse.finish()
    assert result(tmp_path, "rx-2")["status"] == "done"


def test_the_suspension_does_not_stop_the_buttons(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path, auto=True)
    run_unverified(nurse)

    nurse.moment += timedelta(minutes=3)
    ask(nurse, "rx-1", **{**RESTART, "origin": "manual"})
    nurse.finish()

    assert result(tmp_path, "rx-1")["status"] == "done"


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        ([], False),
        ([entry("done", 1), entry("failed", 1), entry("timeout", 1)], False),
        ([entry("unverified", 59)], True),
        ([entry("unverified", 60)], False),
        ([entry("unverified", 61)], False),
        ([entry("done", 1), entry("unverified", 10)], True),
        ([entry("unverified", -10)], True),  # dated in the future: the clock was changed
    ],
)
def test_what_suspends_the_automatic_actions(entries: list[dict[str, Any]], expected: bool) -> None:
    state = State(actions=entries)

    assert auto_suspended(state, NOW) is expected


@pytest.mark.parametrize("finished", ["yesterday", None, 5, "2026-01-15T11:59:00"])
def test_a_date_that_cannot_be_read_suspends_them(finished: object) -> None:
    result = answer("unverified", finished_at=finished)
    state = State(actions=[{"prescription": None, "result": result}])

    assert auto_suspended(state, NOW) is True


# --- What STETHO is told ------------------------------------------------------------------------


def test_the_summary_says_which_actions_may_run_by_themselves(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path, auto=True)
    nurse.reception.run_once()

    assert autos(tmp_path) == {
        "RESTART_GATEWAY": True,
        "RESTART_CONTAINER": False,
        "RERUN_JOB": False,
        "PAUSE_JOB": False,
        "UNBLOCK_KANBAN_TASK": False,
    }


def test_the_summary_says_none_while_the_switch_is_off(tmp_path: Path) -> None:
    Nurse(tmp_path).reception.run_once()

    assert not any(autos(tmp_path).values())


def test_the_summary_follows_the_suspension_at_once_and_its_end(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path, auto=True)
    nurse.reception.run_once()
    assert autos(tmp_path)["RESTART_GATEWAY"] is True

    run_unverified(nurse)
    assert autos(tmp_path)["RESTART_GATEWAY"] is False

    nurse.moment += AUTO_SUSPENSION + timedelta(seconds=31)
    nurse.reception.run_once()
    assert autos(tmp_path)["RESTART_GATEWAY"] is True


def test_an_action_that_does_not_allow_it_is_never_automatic_in_the_summary() -> None:
    state = State()
    allowed = {code: replace(action, auto=False) for code, action in ACTIONS.items()}

    document = summary(allowed, state, NOW, auto_actions=True)

    assert not any(item["auto"] for item in document["actions"])


def test_an_action_that_an_interruption_left_unanswered_suspends_them(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path, auto=True)
    nurse.send("rx-1", action="RESTART_GATEWAY", target=None, origin="manual")

    later = Nurse(tmp_path, auto=True)  # NURSE starts again: the action never ended
    later.moment += timedelta(minutes=5)
    later.reception.recover()
    ask(later, "rx-2", **RESTART)

    assert result(tmp_path, "rx-1")["status"] == "unverified"
    assert result(tmp_path, "rx-2")["refusal_reason"] == "auto_disabled"
    assert later.waiting == []
    assert autos(tmp_path)["RESTART_GATEWAY"] is False


# --- The checks that a manual request has too ---------------------------------------------------


def test_an_automatic_request_is_checked_in_hermes_like_a_manual_one(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path, auto=True)
    nurse.reception._check_hermes = lambda *_: "not_relevant"  # as Hermes would

    ask(nurse, "rx-1", **RESTART)

    assert result(tmp_path)["refusal_reason"] == "not_relevant"
    assert nurse.waiting == []


def test_an_automatic_request_cannot_be_replayed(tmp_path: Path) -> None:
    nurse = Nurse(tmp_path, auto=True)
    ask(nurse, "rx-1", **RESTART)
    nurse.finish()
    first = result(tmp_path)

    nurse.moment += timedelta(minutes=3)
    ask(nurse, "rx-1", **RESTART)

    assert result(tmp_path) == first
    assert len(nurse.state().launches) == 1


def test_a_cap_that_the_suspension_could_not_follow_stops_nurse_with_the_switch_on() -> None:
    assert MAX_ACTIONS_WITH_AUTO < LOG_ACTIONS  # an unverified action outlives the cap


@pytest.mark.parametrize(
    ("auto", "cap", "accepted"),
    [("true", 79, True), ("true", 80, False), ("false", 100, True)],
)
def test_the_cap_of_an_hour_must_fit_the_state_while_actions_may_run_by_themselves(
    tmp_path: Path, auto: str, cap: int, accepted: bool
) -> None:
    text = (ROOT / "config" / "nurse.example.toml").read_text("utf-8")
    text = text.replace("auto_actions = false", f"auto_actions = {auto}")
    text = re.sub(r"max_actions_per_hour = \d+", f"max_actions_per_hour = {cap}", text)
    path = tmp_path / "nurse.toml"
    path.write_text(text)

    if accepted:
        assert load_settings(path).max_actions_per_hour == cap
    else:
        with pytest.raises(SettingsError, match="at most 79 while auto_actions is true"):
            load_settings(path)
