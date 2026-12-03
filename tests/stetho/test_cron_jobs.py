"""The cron jobs sensor, from made-up job files."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from stetho.anomalies import AnomalyCode, describe
from stetho.config import CRON_JOBS_THRESHOLDS, Config, ConfigError, Language, parse_config
from stetho.i18n import load_translator
from stetho.modules.cron_jobs.rules import load_rules
from stetho.modules.cron_jobs.sensor import CronJobsSensor
from stetho.modules.gateway.rules import RulesError
from stetho.results import Item, SensorOutcome, Status

ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "hermes-0.21"
NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
RULES_FILE = ROOT / "stetho" / "modules" / "cron_jobs" / "rules.yaml"
JOB = "abcdef012345"
OTHER = "012345abcdef"
MARKER = "made-up-private-text"


def config(data_dir: Path, **changes: Any) -> Config:
    document = yaml.safe_load((ROOT / "config" / "stetho.example.yaml").read_text("utf-8"))
    document["hermes"]["data_dir"] = str(data_dir)
    for name, values in changes.items():
        if name == "profiles":
            document["hermes"]["profiles"] = values
        else:
            document["modules"][name] |= values
    return parse_config(document)


def epoch(ago: float) -> str:
    return f"{(NOW - timedelta(seconds=ago)).timestamp()}\n"


def gateway(home: Path, **changes: Any) -> None:
    home.mkdir(parents=True, exist_ok=True)
    document = {
        "gateway_state": "running",
        "updated_at": at(30),
        "pid": 101,
        "start_time": 123456,
        "platforms": {},
        **changes,
    }
    (home / "gateway_state.json").write_text(json.dumps(document))


def ticker(home: Path, heartbeat: str = epoch(30)) -> None:
    (home / "cron").mkdir(parents=True, exist_ok=True)
    (home / "cron" / "ticker_heartbeat").write_text(heartbeat)


def at(seconds_ago: float) -> str:
    return (NOW - timedelta(seconds=seconds_ago)).isoformat()


def job(**changes: Any) -> dict[str, Any]:
    document = {
        "id": JOB,
        "name": MARKER,
        "prompt": MARKER,
        "schedule": {"kind": "interval", "minutes": 60, "display": MARKER},
        "schedule_display": MARKER,
        "enabled": True,
        "state": "scheduled",
        "next_run_at": at(-1800),
        "last_run_at": at(1800),
        "last_status": "ok",
        "last_error": None,
        "last_delivery_error": None,
        "failure_streak": 0,
        "fire_claim": None,
    }
    return document | changes


def jobs_file(home: Path, *jobs: Any, content: str | None = None) -> None:
    (home / "cron").mkdir(parents=True, exist_ok=True)
    text = json.dumps({"jobs": list(jobs)}) if content is None else content
    (home / "cron" / "jobs.json").write_text(text)


def run(home: Path, language: Language = Language.EN, **changes: Any) -> SensorOutcome:
    sensor = CronJobsSensor(config(home, **changes), load_translator(language))
    return sensor.read(NOW, lambda _: None)


def outcome(home: Path, *jobs: Any, **changes: Any) -> SensorOutcome:
    gateway(home)
    ticker(home)
    jobs_file(home, *jobs)
    return run(home, **changes)


def only(home: Path, **changes: Any) -> Item:
    (item,) = outcome(home, job(**changes)).result.items
    return item


# --- The rules ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "status", "actions", "summary"),
    [
        ({}, Status.OK, (), "The last run succeeded"),
        ({"last_status": None, "last_run_at": None}, Status.OK, (), "Never run yet"),
        ({"last_status": "delivery_queued"}, Status.OK, (), "waits to be sent"),
        ({"last_status": "error", "failure_streak": 2}, Status.WARN, ("RERUN_JOB",), "last run"),
        (
            {"last_status": "error", "failure_streak": 3},
            Status.CRITICAL,
            ("RERUN_JOB", "PAUSE_JOB"),
            "Its last 3 runs failed",
        ),
        ({"last_status": "error", "failure_streak": None}, Status.WARN, ("RERUN_JOB",), "last"),
        ({"last_status": "delivery_failed"}, Status.WARN, ("RERUN_JOB",), "not sent"),
        ({"last_status": "blocked_config"}, Status.WARN, (), "Blocked"),
        ({"state": "error", "next_run_at": None}, Status.WARN, (), "next run"),
        ({"state": "error", "enabled": False}, Status.WARN, (), "next run"),
        ({"enabled": False, "state": "paused"}, Status.INFO, (), "Paused"),
        ({"enabled": False, "state": "completed"}, Status.INFO, (), "Finished"),
        ({"enabled": False}, Status.INFO, (), "Disabled"),
        ({"enabled": False, "last_status": "error"}, Status.INFO, (), "Disabled"),
    ],
)
def test_each_case_has_its_status_and_actions(
    tmp_path: Path, changes: dict[str, Any], status: Status, actions: tuple[str, ...], summary: str
) -> None:
    item = only(tmp_path, **changes)

    assert (item.status, item.actions) == (status, actions)
    assert summary in item.summary


@pytest.mark.parametrize(("ago", "status"), [(900, Status.OK), (901, Status.WARN)])
def test_a_job_is_late_after_fifteen_minutes(tmp_path: Path, ago: int, status: Status) -> None:
    item = only(tmp_path, next_run_at=at(ago))

    assert item.status is status
    assert item.actions == (("RERUN_JOB",) if status is Status.WARN else ())


@pytest.mark.parametrize("claim", ["run_claim", "fire_claim"])
@pytest.mark.parametrize(("ago", "status"), [(7200, Status.OK), (7201, Status.WARN)])
def test_a_running_job_may_be_stuck_after_two_hours(
    tmp_path: Path, claim: str, ago: int, status: Status
) -> None:
    item = only(tmp_path, next_run_at=at(7300), **{claim: {"at": at(ago), "by": "made-up"}})

    # Running: neither late nor to be run again.
    assert (item.status, item.actions) == (status, ())


@pytest.mark.parametrize(("streak", "actions"), [(1, ()), (3, ("PAUSE_JOB",))])
def test_a_running_job_is_never_offered_to_run_again(
    tmp_path: Path, streak: int, actions: tuple[str, ...]
) -> None:
    claim = {"at": at(10), "by": "made-up"}

    item = only(tmp_path, last_status="error", failure_streak=streak, run_claim=claim)

    assert item.actions == actions


def test_the_thresholds_can_be_changed(tmp_path: Path) -> None:
    overrides = {"late_after_minutes": 60, "stuck_after_minutes": 300, "failing_streak": 5}
    result = outcome(
        tmp_path,
        job(next_run_at=at(1800)),
        job(id=OTHER, last_status="error", failure_streak=4),
        cron_jobs={"overrides": overrides},
    ).result

    assert [item.status for item in result.items] == [Status.OK, Status.WARN]
    assert tuple(overrides) == CRON_JOBS_THRESHOLDS


@pytest.mark.parametrize(
    "change",
    [
        {"thresholds": {"late_after_minutes": 15}},
        {"repairs": {"rerun": "rerun", "pause": "PAUSE_JOB"}},
        {"repairs": {"rerun": "RERUN_JOB"}},
        {"extra": 1},
    ],
)
def test_wrong_rules_are_refused(tmp_path: Path, change: dict[str, object]) -> None:
    document = yaml.safe_load(RULES_FILE.read_text("utf-8")) | change
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(document))

    with pytest.raises(RulesError):
        load_rules(path=path)


# --- What is never read ------------------------------------------------------------------------


def test_no_name_prompt_or_error_text_is_kept(tmp_path: Path) -> None:
    found = outcome(
        tmp_path,
        job(
            last_status="error",
            last_error=MARKER,
            last_delivery_error=MARKER,
            script=MARKER,
            paused_reason=MARKER,
            schedule={"kind": "cron", "expr": MARKER * 3, "display": MARKER},
        ),
    )

    assert MARKER not in repr(found)
    assert "Not shown: see the Hermes logs" in repr(found)


@pytest.mark.parametrize("field", ["id", "state", "last_status", "failure_streak", "next_run_at"])
def test_a_wrong_value_never_carries_a_text_out(tmp_path: Path, field: str) -> None:
    found = outcome(tmp_path, job(**{field: f"{MARKER} with spaces"}))

    translator = load_translator(Language.EN)
    assert MARKER not in repr(found)
    assert found.anomalies
    assert MARKER not in " ".join(describe(item, translator) for item in found.anomalies)


@pytest.mark.parametrize(
    ("schedule", "shown"),
    [
        ({"kind": "interval", "minutes": 30}, "Every 30 min"),
        ({"kind": "cron", "expr": "0 8 * * 1-5"}, "Cron: 0 8 * * 1-5"),
        ({"kind": "once", "run_at": at(0)}, "Once"),
        ({"kind": "interval", "minutes": True}, None),
        ({"kind": "other"}, None),
    ],
)
def test_the_schedule_is_rebuilt(
    tmp_path: Path, schedule: dict[str, Any], shown: str | None
) -> None:
    details = {detail.label: detail.value for detail in only(tmp_path, schedule=schedule).details}

    assert details.get("Schedule") == shown


def test_a_job_has_the_name_given_in_the_settings(tmp_path: Path) -> None:
    result = outcome(
        tmp_path, job(last_status="error"), cron_jobs={"job_labels": {JOB: "Daily report"}}
    ).result

    assert result.items[0].label == "Daily report"
    assert result.summary == "Daily report: The last run failed"
    assert result.items[0].details[0].value == JOB


@pytest.mark.parametrize("labels", [{"NOT-AN-ID": "x"}, {123456789012: "x"}, {JOB: ""}, []])
def test_wrong_job_labels_stop_stetho(labels: object) -> None:
    with pytest.raises(ConfigError, match="job_labels"):
        config(FIXTURES, cron_jobs={"job_labels": labels})


# --- Files that cannot be used -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (None, AnomalyCode.SOURCE_MISSING),
        ('{"jobs": [', AnomalyCode.PARSE_ERROR),
        ("[]", AnomalyCode.PARSE_ERROR),
        ("{}", AnomalyCode.SCHEMA_CHANGED),
        ('{"jobs": {}}', AnomalyCode.SCHEMA_CHANGED),
    ],
)
def test_a_file_that_cannot_be_used_is_never_healthy(
    tmp_path: Path, content: str | None, code: AnomalyCode
) -> None:
    gateway(tmp_path)
    if content is not None:
        jobs_file(tmp_path, content=content)

    found = run(tmp_path)

    assert (found.result.status, found.result.assessed) == (Status.UNKNOWN, True)
    assert found.result.summary == "The cron jobs cannot be checked"
    assert [item.code for item in found.anomalies] == [code]


@pytest.mark.parametrize(
    "bad",
    [
        "text",
        job(id=None),
        job(id="../../etc"),
        job(id="-abcdef123456"),
        job(id="ABCDEF123456"),
        job(id="abc12"),
        job(enabled="yes"),
    ],
)
def test_a_job_that_cannot_be_listed_makes_the_card_unknown(tmp_path: Path, bad: Any) -> None:
    result = outcome(tmp_path, job(id=OTHER), bad).result

    assert result.status is Status.UNKNOWN
    assert [item.id for item in result.items] == [f"default/{OTHER}"]


@pytest.mark.parametrize(
    ("identifier", "actions"),
    [
        ("daily-report-of-the-team", ()),
        ("daily_report", ()),
        ("a" * 33, ()),
        ("dailyreport", ("RERUN_JOB", "PAUSE_JOB")),
    ],
)
def test_a_job_made_outside_hermes_is_listed(
    tmp_path: Path, identifier: str, actions: tuple[str, ...]
) -> None:
    item = only(tmp_path, id=identifier, last_status="error", failure_streak=3)

    # The catalogue refuses such a target: no action is offered for it.
    assert (item.id, item.status, item.actions) == (
        f"default/{identifier}",
        Status.CRITICAL,
        actions,
    )
    assert item.target == (identifier if actions else None)


def test_a_label_can_name_a_job_made_outside_hermes() -> None:
    found = config(FIXTURES, cron_jobs={"job_labels": {"daily-report": "Daily report"}})

    assert dict(found.modules.cron_jobs.job_labels) == {"daily-report": "Daily report"}


def test_two_jobs_with_one_identifier_are_not_listed(tmp_path: Path) -> None:
    found = outcome(tmp_path, job(), job(last_status="error"))

    assert (found.result.status, found.result.items) == (Status.UNKNOWN, ())


@pytest.mark.parametrize(
    "changes",
    [
        {"next_run_at": "tomorrow"},
        {"next_run_at": "2026-01-15T12:00:00"},
        {"next_run_at": "1999-01-01T00:00:00+00:00"},
        {"run_claim": "yes"},
        {"run_claim": {"by": "made-up"}},
        {"run_claim": {"at": at(-3600)}},
        {"enabled": False, "next_run_at": "tomorrow"},
    ],
)
def test_a_job_that_cannot_be_checked_is_never_healthy(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    item = only(tmp_path, **changes)

    assert (item.status, item.actions) == (Status.UNKNOWN, ())


@pytest.mark.parametrize("field", ["last_status", "next_run_at"])
def test_a_missing_field_is_never_healthy(tmp_path: Path, field: str) -> None:
    document = job()
    del document[field]

    found = outcome(tmp_path, document)

    assert found.result.status is Status.UNKNOWN
    assert [item.code for item in found.anomalies] == [AnomalyCode.SCHEMA_CHANGED]


@pytest.mark.parametrize("field", ["state", "last_status"])
def test_an_unknown_value_is_a_warning(tmp_path: Path, field: str) -> None:
    found = outcome(tmp_path, job(**{field: "dormant"}))

    assert found.result.status is Status.WARN
    assert [item.code for item in found.anomalies] == [AnomalyCode.UNEXPECTED_VALUE]


def test_a_problem_shared_by_many_jobs_is_one_anomaly(tmp_path: Path) -> None:
    found = outcome(tmp_path, job(last_status="dormant"), job(id=OTHER, last_status="dormant"))

    assert len(found.anomalies) == 1


# --- The card ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("jobs", "status", "summary"),
    [
        ((), Status.INFO, "No scheduled job"),
        ((job(enabled=False),), Status.INFO, "No enabled job"),
        ((job(), job(id=OTHER, enabled=False)), Status.OK, "No problem with the enabled jobs (1)"),
    ],
)
def test_the_card_sums_up_the_jobs(
    tmp_path: Path, jobs: tuple[Any, ...], status: Status, summary: str
) -> None:
    result = outcome(tmp_path, *jobs).result

    assert (result.status, result.summary) == (status, summary)


def test_nothing_is_assessed_while_the_gateway_does_not_run(tmp_path: Path) -> None:
    gateway(tmp_path, gateway_state="stopped")
    jobs_file(tmp_path, job(last_status="error", failure_streak=9))

    found = run(tmp_path)

    assert (found.result.status, found.result.assessed) == (Status.UNKNOWN, False)
    assert [(item.assessed, item.actions) for item in found.result.items] == [(False, ())]
    assert found.anomalies == ()


def test_without_the_gateway_card_this_one_says_what_is_wrong(tmp_path: Path) -> None:
    gateway(tmp_path, gateway_state="stopped")
    jobs_file(tmp_path, job())

    result = run(tmp_path, gateway={"enabled": False}).result

    assert (result.status, result.assessed) == (Status.UNKNOWN, True)
    assert result.advice is not None
    assert "Check that the Hermes gateway runs" in result.advice


def silent_scheduler(home: Path, *jobs: Any, **changes: Any) -> SensorOutcome:
    gateway(home)
    ticker(home, heartbeat=epoch(900))
    jobs_file(home, *jobs)
    return run(home, **changes)


def test_a_silent_scheduler_does_not_make_each_job_late(tmp_path: Path) -> None:
    result = silent_scheduler(tmp_path, job(next_run_at=at(3600))).result

    assert (result.status, result.assessed) == (Status.UNKNOWN, False)
    assert result.summary == "Not assessed: the scheduler is silent"
    assert (result.items[0].assessed, result.items[0].actions) == (False, ())


def test_a_silent_scheduler_hides_no_other_problem(tmp_path: Path) -> None:
    result = silent_scheduler(
        tmp_path, job(next_run_at=at(3600)), job(id=OTHER, last_status="error")
    ).result

    assert (result.status, result.assessed) == (Status.WARN, True)


def test_without_the_scheduler_card_a_job_is_still_late(tmp_path: Path) -> None:
    result = silent_scheduler(
        tmp_path, job(next_run_at=at(3600)), scheduler={"enabled": False}
    ).result

    assert result.status is Status.WARN


def test_an_anomaly_beside_a_stopped_profile_does_not_hide_the_others(tmp_path: Path) -> None:
    second = tmp_path / "profiles" / "second"
    gateway(second, gateway_state="stopped")
    jobs_file(second, job())

    result = outcome(tmp_path, job(last_run_at="yesterday")).result

    assert (result.status, result.assessed) == (Status.UNKNOWN, True)
    assert result.summary.startswith("Some jobs are not assessed")


# --- Profiles ----------------------------------------------------------------------------------


def test_only_the_jobs_of_the_main_profile_have_actions(tmp_path: Path) -> None:
    second = tmp_path / "profiles" / "second"
    gateway(second)
    jobs_file(second, job(last_status="error"))
    gateway(tmp_path / "profiles" / "without")  # no job file: not followed

    result = outcome(tmp_path, job(last_status="error")).result

    assert [(item.id, item.label, item.actions, item.target) for item in result.items] == [
        (f"default/{JOB}", f"Main · {JOB}", ("RERUN_JOB",), JOB),
        (f"second/{JOB}", f"second · {JOB}", (), None),
    ]


def test_a_profile_served_by_the_main_gateway_is_judged_with_it(tmp_path: Path) -> None:
    jobs_file(tmp_path / "profiles" / "second", job(last_status="error"))
    gateway(tmp_path, served_profiles=["second"])
    jobs_file(tmp_path, job())

    result = run(tmp_path).result

    assert result.status is Status.WARN


@pytest.mark.parametrize("language", list(Language))
def test_every_case_has_its_words(tmp_path: Path, language: Language) -> None:
    gateway(tmp_path)
    for scenario in ("healthy", "degraded"):
        jobs_file(tmp_path, content=(FIXTURES / scenario / "cron" / "jobs.json").read_text("utf-8"))

        found = run(tmp_path, language)

        assert "Made-up" not in repr(found)
        assert "Sample" not in repr(found)


@pytest.mark.parametrize(
    ("language", "value"),
    [(Language.EN, "Authentication, for 3 h"), (Language.FR, "Authentification, depuis 3 h")],
)
def test_an_incident_of_hermes_is_shown_without_changing_the_status(
    tmp_path: Path, language: Language, value: str
) -> None:
    (tmp_path / "cron").mkdir(parents=True)
    schema = (FIXTURES / "schema" / "incidents.sql").read_text("utf-8")
    with closing(sqlite3.connect(tmp_path / "cron" / "executions.db")) as connection:
        connection.executescript(schema)
        connection.execute(
            "INSERT INTO cron_incidents (id, job_id, error_sig, state, failure_type, "
            "first_seen_at, last_seen_at, error) VALUES ('1', ?, 'x', 'alerted', 'auth', ?, ?, ?)",
            (JOB, at(3 * 3600), at(60), MARKER),
        )
        connection.commit()
    gateway(tmp_path)
    ticker(tmp_path)
    jobs_file(tmp_path, job())

    found = run(tmp_path, language)

    (item,) = found.result.items
    assert (item.status, item.details[-1].value) == (Status.OK, value)
    assert MARKER not in repr(found)


@pytest.mark.parametrize(
    "expression",
    ["my secret token is hunter2", "a b c d e", "0 8 * * made-up", "\u017fun 0 0 0 0"],
)
def test_a_schedule_that_holds_words_is_not_shown(tmp_path: Path, expression: str) -> None:
    item = only(tmp_path, schedule={"kind": "cron", "expr": expression})

    assert "Schedule" not in [detail.label for detail in item.details]


@pytest.mark.parametrize("expression", ["0 8 * * MON-FRI", "0 0 L JAN,jul ?", "*/5 * 15W * 5#3"])
def test_the_usual_cron_lines_are_shown(tmp_path: Path, expression: str) -> None:
    item = only(tmp_path, schedule={"kind": "cron", "expr": expression})

    assert f"Cron: {expression}" in [detail.value for detail in item.details]


@pytest.mark.parametrize("streak", ["x", -1, True])
def test_a_count_that_cannot_be_used_is_never_healthy(tmp_path: Path, streak: object) -> None:
    assert only(tmp_path, failure_streak=streak).status is Status.UNKNOWN


def test_no_action_on_a_file_that_nurse_would_refuse_whole(tmp_path: Path) -> None:
    result = outcome(tmp_path, job(last_status="error"), "not a job").result

    assert [(item.status, item.actions, item.target) for item in result.items] == [
        (Status.WARN, (), None)
    ]


@pytest.mark.parametrize("kind", ["real", "broken"])
def test_the_jobs_are_not_read_behind_a_link(tmp_path: Path, kind: str) -> None:
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    jobs_file(elsewhere, job(last_status="error"))
    gateway(home)
    target = elsewhere / "cron" if kind == "real" else tmp_path / "nowhere"
    (home / "cron").symlink_to(target)

    result = run(home).result

    assert (result.status, result.items) == (Status.UNKNOWN, ())


def orphan(home: Path) -> Path:
    """A named profile with jobs, without a gateway state file."""
    profile = home / "profiles" / "orphan"
    jobs_file(profile, job(last_status="error", failure_streak=9))
    return profile


def test_jobs_that_no_gateway_card_covers_are_a_problem(tmp_path: Path) -> None:
    orphan(tmp_path)

    result = outcome(tmp_path, job()).result

    found = next(item for item in result.items if item.id == f"orphan/{JOB}")
    assert (found.status, found.assessed, found.actions) == (Status.UNKNOWN, True, ())
    assert "no gateway state" in found.summary
    assert (result.status, result.assessed) == (Status.UNKNOWN, True)
    assert result.advice is not None


def test_a_profile_without_gateway_or_job_is_still_told(tmp_path: Path) -> None:
    jobs_file(tmp_path / "profiles" / "orphan")

    result = outcome(tmp_path, job()).result

    assert (result.status, result.assessed) == (Status.UNKNOWN, True)
    assert "no gateway state" in result.summary


def test_a_listed_profile_is_covered_by_the_gateway_card(tmp_path: Path) -> None:
    orphan(tmp_path)

    result = outcome(tmp_path, job(), profiles=["default", "orphan"]).result

    assert (result.status, result.assessed) == (Status.UNKNOWN, False)


@pytest.mark.parametrize(
    ("alerted", "last_status", "quiet"),
    [
        (True, "error", True),
        (True, "delivery_failed", True),
        (False, "error", False),
        (True, "ok", False),
    ],
)
def test_a_failed_job_that_hermes_already_told_is_marked_quiet(
    tmp_path: Path, alerted: bool, last_status: str, quiet: bool
) -> None:
    (tmp_path / "cron").mkdir(parents=True)
    schema = (FIXTURES / "schema" / "incidents.sql").read_text("utf-8")
    with closing(sqlite3.connect(tmp_path / "cron" / "executions.db")) as connection:
        connection.executescript(schema)
        connection.execute(
            "INSERT INTO cron_incidents (id, job_id, error_sig, state, failure_type, "
            "first_seen_at, last_seen_at, alerted_at, error) VALUES ('1', ?, 'x', 'detected', "
            "'auth', ?, ?, ?, ?)",
            (JOB, at(3600), at(60), at(3500) if alerted else None, MARKER),
        )
        connection.commit()
    gateway(tmp_path)
    ticker(tmp_path)
    jobs_file(tmp_path, job(last_status=last_status))

    (item,) = run(tmp_path).result.items

    assert item.quiet is quiet
    assert MARKER not in repr(run(tmp_path))
