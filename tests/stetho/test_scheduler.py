"""The scheduler sensor, from made-up ticker files."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from stetho.anomalies import AnomalyCode
from stetho.config import SCHEDULER_THRESHOLDS, Config, ConfigError, Language, parse_config
from stetho.i18n import load_translator
from stetho.modules.gateway.rules import RulesError
from stetho.modules.scheduler.rules import load_rules
from stetho.modules.scheduler.sensor import SchedulerSensor
from stetho.results import Item, SensorOutcome, SensorResult, Status

ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "hermes-0.21"
RULES_FILE = ROOT / "stetho" / "modules" / "scheduler" / "rules.yaml"
NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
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


def sensor(data_dir: Path, language: Language = Language.EN, **changes: Any) -> SchedulerSensor:
    return SchedulerSensor(config(data_dir, **changes), load_translator(language))


def read(item: SchedulerSensor, now: datetime = NOW) -> SensorOutcome:
    return item.read(now, lambda _: None)


def epoch(ago: float) -> str:
    return f"{(NOW - timedelta(seconds=ago)).timestamp()}\n"


def gateway(home: Path, ago: float = 30, **changes: Any) -> None:
    home.mkdir(parents=True, exist_ok=True)
    document = {
        "gateway_state": "running",
        "updated_at": (NOW - timedelta(seconds=ago)).isoformat(),
        "pid": 101,
        "start_time": 123456,
        "platforms": {},
        **changes,
    }
    (home / "gateway_state.json").write_text(json.dumps(document))


def ticker(
    home: Path,
    heartbeat: str | bytes | None = epoch(30),
    success: str | bytes | None = epoch(30),
    error: str | bytes | None = None,
) -> None:
    (home / "cron").mkdir(parents=True, exist_ok=True)
    files = {
        "ticker_heartbeat": heartbeat,
        "ticker_last_success": success,
        "ticker_last_error": error,
    }
    for name, content in files.items():
        path = home / "cron" / name
        path.unlink(missing_ok=True)
        if content is not None:
            path.write_bytes(content.encode() if isinstance(content, str) else content)


def card(home: Path, **files: Any) -> SensorResult:
    gateway(home)
    ticker(home, **files)
    return read(sensor(home)).result


def codes(outcome: SensorOutcome) -> list[tuple[AnomalyCode, str | None]]:
    return [(anomaly.code, anomaly.source) for anomaly in outcome.anomalies]


def by_id(result: SensorResult) -> dict[str, Item]:
    return {item.id: item for item in result.items}


# --- The rules ---------------------------------------------------------------------------------


def test_the_healthy_fixture_is_running() -> None:
    result = read(sensor(FIXTURES / "healthy")).result

    assert (result.status, result.summary, result.actions) == (Status.OK, "Running", ())
    assert result.advice is None
    assert [detail.label for detail in result.details] == ["Last loop", "Last successful pass"]


@pytest.mark.parametrize(
    ("ago", "status"), [(0, Status.OK), (180, Status.OK), (181, Status.CRITICAL)]
)
def test_a_silent_scheduler_is_critical_after_three_minutes(
    tmp_path: Path, ago: int, status: Status
) -> None:
    result = card(tmp_path, heartbeat=epoch(ago))

    assert result.status is status
    assert result.actions == (("RESTART_GATEWAY",) if status is Status.CRITICAL else ())


def test_a_silent_scheduler_says_for_how_long(tmp_path: Path) -> None:
    result = card(tmp_path, heartbeat=epoch(600))

    assert result.summary == "Silent for 10 min: scheduled tasks are no longer started"
    assert result.advice is not None
    assert "does not repair a rights, disk or file problem" in result.advice


@pytest.mark.parametrize(("ago", "status"), [(600, Status.OK), (601, Status.WARN)])
def test_passes_that_all_fail_are_a_warning_without_repair(
    tmp_path: Path, ago: int, status: Status
) -> None:
    result = card(tmp_path, success=epoch(ago))

    assert (result.status, result.actions) == (status, ())


def test_the_silence_is_told_before_the_failures(tmp_path: Path) -> None:
    result = card(tmp_path, heartbeat=epoch(900), success=epoch(900))

    assert result.status is Status.CRITICAL


def test_the_thresholds_can_be_changed(tmp_path: Path) -> None:
    gateway(tmp_path)
    ticker(tmp_path, heartbeat=epoch(200), success=epoch(700))
    overrides = {"silent_after_minutes": 10, "failing_after_minutes": 20}

    result = read(sensor(tmp_path, scheduler={"overrides": overrides})).result

    assert result.status is Status.OK
    assert tuple(overrides) == SCHEDULER_THRESHOLDS


@pytest.mark.parametrize("value", [0, -1, "3", True])
def test_a_wrong_threshold_stops_stetho(value: object) -> None:
    with pytest.raises(ConfigError, match="silent_after_minutes"):
        config(FIXTURES, scheduler={"overrides": {"silent_after_minutes": value}})


@pytest.mark.parametrize(
    "change",
    [
        {"thresholds": {"silent_after_minutes": 3}},
        {"thresholds": {"silent_after_minutes": 0, "failing_after_minutes": 10}},
        {"thresholds": {"silent_after_minutes": True, "failing_after_minutes": 10}},
        {"repair": "restart"},
        {"extra": 1},
    ],
)
def test_wrong_rules_are_refused(tmp_path: Path, change: dict[str, object]) -> None:
    document = yaml.safe_load(RULES_FILE.read_text("utf-8")) | change
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(document))

    with pytest.raises(RulesError):
        load_rules(path=path)


# --- Files that cannot be used -----------------------------------------------------------------


@pytest.mark.parametrize("name", ["heartbeat", "success"])
@pytest.mark.parametrize(
    ("content", "code"),
    [
        (None, AnomalyCode.SOURCE_MISSING),
        ("", AnomalyCode.PARSE_ERROR),
        ("not-a-number", AnomalyCode.PARSE_ERROR),
        ("nan", AnomalyCode.PARSE_ERROR),
        ("-5", AnomalyCode.PARSE_ERROR),
        ("1e9", AnomalyCode.PARSE_ERROR),
        ("1768478370\n12", AnomalyCode.PARSE_ERROR),
        (b"\xff", AnomalyCode.PARSE_ERROR),
        ("1" * 300, AnomalyCode.SOURCE_UNREADABLE),
        ("0", AnomalyCode.IMPLAUSIBLE_VALUE),
        ("999999999999", AnomalyCode.IMPLAUSIBLE_VALUE),
        (epoch(-301), AnomalyCode.IMPLAUSIBLE_VALUE),
    ],
)
def test_a_file_that_cannot_be_used_is_never_healthy(
    tmp_path: Path, name: str, content: str | bytes | None, code: AnomalyCode
) -> None:
    gateway(tmp_path)
    ticker(tmp_path, **{name: content})

    outcome = read(sensor(tmp_path))

    assert (outcome.result.status, outcome.result.actions) == (Status.UNKNOWN, ())
    assert [item[0] for item in codes(outcome)] == [code]
    assert (
        codes(outcome)[0][1]
        == f"cron/ticker_{'heartbeat' if name == 'heartbeat' else 'last_success'}"
    )


def test_a_silent_scheduler_is_told_even_without_its_last_success(tmp_path: Path) -> None:
    result = card(tmp_path, heartbeat=epoch(900), success=None)

    assert result.status is Status.CRITICAL


@pytest.mark.parametrize("kind", ["link", "folder"])
def test_a_marker_that_is_not_a_file_is_not_read(tmp_path: Path, kind: str) -> None:
    gateway(tmp_path)
    ticker(tmp_path, heartbeat=None)
    path = tmp_path / "cron" / "ticker_heartbeat"
    if kind == "link":
        (tmp_path / "real").write_text(epoch(30))
        path.symlink_to(tmp_path / "real")
    else:
        path.mkdir()

    assert read(sensor(tmp_path)).result.status is Status.UNKNOWN


# --- The last error ----------------------------------------------------------------------------


def test_the_text_of_the_last_error_is_never_kept(tmp_path: Path) -> None:
    outcome_card = card(tmp_path, success=epoch(900), error=f"{epoch(60)}{MARKER}\nsecond {MARKER}")

    assert outcome_card.status is Status.WARN
    assert outcome_card.details[-1].label == "Last failed pass"
    assert outcome_card.details[-1].value == "1 min ago: the error is in the Hermes logs"
    assert MARKER not in repr(read(sensor(tmp_path)))


def test_an_error_that_is_not_text_after_its_date_is_still_dated(tmp_path: Path) -> None:
    result = card(tmp_path, error=epoch(60).encode() + b"\xff\xfe")

    assert result.status is Status.OK  # a pass succeeded less than 10 minutes ago
    assert result.details[-1].label == "Last failed pass"


@pytest.mark.parametrize("content", [MARKER, "", "x" * (256 * 1024 + 1)])
def test_a_wrong_error_file_is_an_anomaly_that_changes_no_status(
    tmp_path: Path, content: str
) -> None:
    gateway(tmp_path)
    ticker(tmp_path, error=content)

    outcome = read(sensor(tmp_path))

    assert outcome.result.status is Status.OK
    assert [source for _, source in codes(outcome)] == ["cron/ticker_last_error"]
    assert MARKER not in repr(outcome)


# --- When the gateway does not run -------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"gateway_state": "stopped"},
        {"gateway_state": "startup_failed"},
        {"gateway_state": "degraded", "exit_reason": "loop_liveness_watchdog"},
        {"ago": 121},
        {"updated_at": int(NOW.timestamp())},
        {"updated_at": "yesterday"},
    ],
)
def test_nothing_is_assessed_while_the_gateway_does_not_run(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    gateway(tmp_path, **changes)
    ticker(tmp_path, heartbeat="not-a-number")

    outcome = read(sensor(tmp_path))

    result = outcome.result
    assert (result.status, result.assessed, result.advice, result.actions) == (
        Status.UNKNOWN,
        False,
        None,
        (),
    )
    assert result.summary == "Not assessed: the gateway is not running normally"
    assert (outcome.anomalies, result.details) == ((), ())


def test_a_missing_gateway_file_leaves_the_scheduler_not_assessed(tmp_path: Path) -> None:
    ticker(tmp_path)

    assert read(sensor(tmp_path)).result.assessed is False


@pytest.mark.parametrize(
    ("changes", "advice"),
    [
        ({"gateway_state": "stopped"}, "Check that the Hermes gateway runs"),
        ({"gateway_state": "stopped", "desired_state": "stopped"}, "start Hermes again"),
        (None, "Check the version of Hermes"),
    ],
)
def test_without_the_gateway_card_this_one_says_what_is_wrong(
    tmp_path: Path, changes: dict[str, Any] | None, advice: str
) -> None:
    if changes is not None:
        gateway(tmp_path, **changes)
    ticker(tmp_path)

    outcome = read(sensor(tmp_path, gateway={"enabled": False}))

    result = outcome.result
    assert (result.status, result.assessed, result.actions) == (Status.UNKNOWN, True, ())
    assert result.advice is not None
    assert advice in result.advice
    if changes is None:
        assert (AnomalyCode.SOURCE_MISSING, "gateway_state.json") in codes(outcome)


# --- The repair --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "actions"),
    [
        ({}, ("RESTART_GATEWAY",)),
        ({"desired_state": "running"}, ("RESTART_GATEWAY",)),
        ({"desired_state": "stopped"}, ()),
        ({"desired_state": "made-up"}, ()),
    ],
)
def test_the_repair_never_works_against_the_operator(
    tmp_path: Path, changes: dict[str, Any], actions: tuple[str, ...]
) -> None:
    gateway(tmp_path, **changes)
    ticker(tmp_path, heartbeat=epoch(900))

    assert read(sensor(tmp_path)).result.actions == actions


# --- Profiles ----------------------------------------------------------------------------------


def test_each_profile_with_a_scheduler_is_an_item_and_only_the_main_one_is_repaired(
    tmp_path: Path,
) -> None:
    gateway(tmp_path)
    ticker(tmp_path, heartbeat=epoch(900))
    other = tmp_path / "profiles" / "second"
    gateway(other)
    ticker(other, heartbeat=epoch(900))
    gateway(tmp_path / "profiles" / "without")  # no ticker: not followed

    result = read(sensor(tmp_path)).result

    items = by_id(result)
    assert list(items) == ["default", "second"]
    assert (items["default"].actions, items["second"].actions) == (("RESTART_GATEWAY",), ())
    assert items["default"].label == "Main"
    assert (result.status, result.actions) == (Status.CRITICAL, ())
    assert result.summary.startswith("Main: Silent for 15 min")


def test_all_running_schedulers_are_counted(tmp_path: Path) -> None:
    for home in (tmp_path, tmp_path / "profiles" / "second"):
        gateway(home)
        ticker(home)

    result = read(sensor(tmp_path)).result

    assert (result.status, result.summary) == (Status.OK, "All schedulers are running (2)")


def test_a_profile_served_by_the_main_gateway_is_judged_with_it(tmp_path: Path) -> None:
    gateway(tmp_path, served_profiles=["second"])
    ticker(tmp_path)
    ticker(tmp_path / "profiles" / "second", heartbeat=epoch(900))

    items = by_id(read(sensor(tmp_path)).result)

    assert (items["second"].status, items["second"].assessed) == (Status.CRITICAL, True)
    assert items["second"].actions == ()


def test_one_stopped_profile_makes_the_card_unknown_without_a_problem(tmp_path: Path) -> None:
    gateway(tmp_path)
    ticker(tmp_path)
    gateway(tmp_path / "profiles" / "second", gateway_state="stopped")
    ticker(tmp_path / "profiles" / "second")

    result = read(sensor(tmp_path)).result

    assert (result.status, result.assessed, result.advice) == (Status.UNKNOWN, False, None)
    assert by_id(result)["default"].status is Status.OK


def test_an_anomaly_beside_a_stopped_profile_does_not_hide_the_others(tmp_path: Path) -> None:
    gateway(tmp_path)
    ticker(tmp_path, error="not-a-date")
    gateway(tmp_path / "profiles" / "second", gateway_state="stopped")
    ticker(tmp_path / "profiles" / "second")

    result = read(sensor(tmp_path)).result

    assert (result.status, result.assessed) == (Status.UNKNOWN, True)
    assert result.summary.startswith("Some schedulers are not assessed")
    assert by_id(result)["default"].status is Status.OK


def test_a_profile_that_disappears_is_still_expected(tmp_path: Path) -> None:
    gateway(tmp_path)
    ticker(tmp_path)
    other = tmp_path / "profiles" / "second"
    gateway(other)
    ticker(other)
    item = sensor(tmp_path)
    read(item)
    (other / "cron" / "ticker_heartbeat").unlink()

    outcome = read(item)

    assert by_id(outcome.result)["second"].status is Status.UNKNOWN
    assert outcome.result.assessed


def test_a_listed_profile_without_files_is_reported(tmp_path: Path) -> None:
    gateway(tmp_path)
    ticker(tmp_path)
    gateway(tmp_path / "profiles" / "second")

    result = read(sensor(tmp_path, profiles=["default", "second"])).result

    assert by_id(result)["second"].status is Status.UNKNOWN


@pytest.mark.parametrize("language", [Language.FR, Language.ES])
def test_the_card_is_in_the_language_of_the_installation(
    tmp_path: Path, language: Language
) -> None:
    gateway(tmp_path)
    ticker(tmp_path, heartbeat=epoch(900), error=epoch(60))

    result = read(sensor(tmp_path, language)).result

    assert "Silent" not in result.summary
    assert result.title != "Scheduler"


def test_a_scheduler_that_no_gateway_card_covers_is_a_problem(tmp_path: Path) -> None:
    gateway(tmp_path)
    ticker(tmp_path)
    ticker(tmp_path / "profiles" / "orphan", heartbeat=epoch(900))

    result = read(sensor(tmp_path)).result

    item = by_id(result)["orphan"]
    assert (item.status, item.assessed, item.actions) == (Status.UNKNOWN, True, ())
    assert "no gateway state" in item.summary
    assert (result.status, result.assessed) == (Status.UNKNOWN, True)
