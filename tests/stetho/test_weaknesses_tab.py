"""The history of the weaknesses, their tab and their route."""

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from test_api import NOW, Api, config, conforming, result
from test_page import page_of, published

from stetho.modules.weaknesses.history import History
from stetho.probe import ProbeReport
from stetho.results import Item, Measure, Point, Status, Unit

GIB = 1024**3
HOSTILE = '<img src=x onerror="alert(1)">'


# --- History ------------------------------------------------------------------------------------


def test_one_point_per_hour_is_kept(tmp_path: Path) -> None:
    history = History(tmp_path / "history.json")

    history.record({"a": 1}, NOW)
    history.record({"a": 2}, NOW + timedelta(minutes=30))
    found = history.record({"a": 3}, NOW + timedelta(hours=1))

    assert [point.value for point in found["a"]] == [1, 3]


def test_points_older_than_7_days_are_dropped(tmp_path: Path) -> None:
    history = History(tmp_path / "history.json")
    history.record({"a": 1}, NOW)

    found = history.record({"a": 2}, NOW + timedelta(days=7, hours=1))

    assert [point.value for point in found["a"]] == [2]


def test_the_history_survives_a_restart(tmp_path: Path) -> None:
    History(tmp_path / "history.json").record({"a": 1}, NOW)

    found = History(tmp_path / "history.json").record({"a": 2}, NOW + timedelta(hours=1))

    assert [point.value for point in found["a"]] == [1, 2]
    assert json.loads((tmp_path / "history.json").read_text())["version"] == 1


@pytest.mark.parametrize(
    "content",
    ["not json", '{"version": 2, "items": {}}', '{"version": 1, "items": {"a": [["x", 1]]}}'],
)
def test_a_history_that_cannot_be_read_starts_afresh(tmp_path: Path, content: str) -> None:
    (tmp_path / "history.json").write_text(content)

    found = History(tmp_path / "history.json").record({"a": 5}, NOW)

    assert [point.value for point in found["a"]] == [5]


def test_items_no_longer_measured_are_forgotten_after_7_days(tmp_path: Path) -> None:
    history = History(tmp_path / "history.json")
    history.record({"gone": 1}, NOW)

    history.record({"a": 1}, NOW + timedelta(days=8))

    saved = json.loads((tmp_path / "history.json").read_text())
    assert set(saved["items"]) == {"a"}


def test_an_incomplete_measure_keeps_its_past_points(tmp_path: Path) -> None:
    history = History(tmp_path / "history.json")
    history.record({"a": 1}, NOW)

    found = history.record({}, NOW + timedelta(hours=2), ["a"])

    assert [point.value for point in found["a"]] == [1]


def test_points_are_read_in_order(tmp_path: Path) -> None:
    later, earlier = (NOW + timedelta(hours=1)).isoformat(), NOW.isoformat()
    (tmp_path / "history.json").write_text(
        json.dumps({"version": 1, "items": {"a": [[later, 2], [earlier, 1]]}})
    )

    found = History(tmp_path / "history.json").record({"a": 3}, NOW + timedelta(hours=2))

    assert [point.value for point in found["a"]] == [1, 2, 3]


def test_a_history_that_cannot_be_saved_is_still_given(tmp_path: Path) -> None:
    history = History(tmp_path / "missing" / "history.json")

    assert [point.value for point in history.record({"a": 1}, NOW)["a"]] == [1]


# --- Tab and route ------------------------------------------------------------------------------


def measured(**changes: object) -> Item:
    values: dict[str, object] = {
        "check": "state_db_size",
        "profile": "default",
        "value": 3 * GIB,
        "unit": Unit.BYTES,
        "warn": GIB,
        "critical": 4 * GIB,
        "why": "The database grows.",
        "history": (Point(NOW - timedelta(days=6), GIB), Point(NOW, 3 * GIB)),
    }
    values.update(changes)
    return Item(
        id="state_db_size/default",
        label="Session database · default",
        status=Status.WARN,
        summary="3.0 GiB",
        advice="Prune the sessions.",
        measure=Measure(**values),  # type: ignore[arg-type]  # built from the defaults above
    )


def report(*items: Item) -> ProbeReport:
    sensor = result("weaknesses", Status.WARN, items=items)
    return ProbeReport(Status.WARN, NOW, (sensor,), ())


def test_the_tab_shows_value_thresholds_and_growth() -> None:
    page = page_of(published(report(measured())))

    assert 'href="#tab-weaknesses"' in page
    table = page[page.index('<table id="weaknesses">') :]
    for text in (
        "Session database · default",
        "3.0 GiB",
        "Warning above 1.0 GiB, critical above 4.0 GiB",
        "+2.0 GiB in 6 d",
        "The database grows.",
        "Prune the sessions.",
    ):
        assert text in table
    assert re.search(r'<polyline points="0\.0,22\.0 100\.0,2\.0"/>', table)


def test_a_lower_bound_and_a_short_history_are_said() -> None:
    item = measured(complete=False, history=())

    page = page_of(published(report(item)))

    assert "At least 3.0 GiB" in page
    assert "Not enough history yet" in page


def test_without_the_module_there_is_no_tab() -> None:
    page = page_of(published(ProbeReport(Status.OK, NOW, (result("gateway", Status.OK),), ())))

    assert "#tab-weaknesses" not in page
    assert 'href="#tab-state"' in page


def test_texts_of_the_tab_are_escaped() -> None:
    item = measured(why=HOSTILE)

    page = page_of(published(report(item)))

    assert HOSTILE not in page


def test_the_route_gives_every_check_with_its_history() -> None:
    api = Api(config())
    api.store.publish(report(measured()))

    found = conforming(api, "/api/v1/weaknesses")

    assert found["stale"] is False
    (check,) = found["checks"]
    assert check["id"] == "state_db_size"
    assert check["item"] == "state_db_size/default"
    assert (check["value"], check["unit"], check["threshold_warn"]) == (3 * GIB, "bytes", GIB)
    assert [point["value"] for point in check["history"]] == [GIB, 3 * GIB]


def test_the_route_is_empty_before_the_first_reading() -> None:
    found = conforming(Api(config()), "/api/v1/weaknesses")

    assert found == {
        "checked_at": None,
        "stale": False,
        "status": None,
        "assessed": None,
        "summary": None,
        "checks": [],
    }


def failed() -> ProbeReport:
    sensor = result("weaknesses", Status.UNKNOWN, summary="The reading did not end in time")
    return ProbeReport(Status.UNKNOWN, NOW, (sensor,), ())


def test_a_failed_reading_is_not_an_empty_one_on_the_route() -> None:
    api = Api(config())
    api.store.publish(failed())

    found = conforming(api, "/api/v1/weaknesses")

    assert (found["status"], found["summary"], found["checks"]) == (
        "unknown",
        "The reading did not end in time",
        [],
    )


def test_a_failed_reading_is_not_an_empty_one_on_the_tab() -> None:
    page = page_of(published(failed()))

    tab = page[page.index('id="tab-weaknesses"') :]
    assert "The reading did not end in time" in tab
    assert "Nothing measured yet." not in tab


def test_a_stale_report_keeps_the_last_measures_on_the_route() -> None:
    api = Api(config())
    api.store.publish(report(measured()))
    api.time.seconds += 10**6

    found = conforming(api, "/api/v1/weaknesses")

    assert found["stale"] is True
    assert found["checks"][0]["value"] == 3 * GIB


def test_the_route_needs_the_password() -> None:
    assert Api(config()).get("/api/v1/weaknesses", authenticated=False).status == 401


def test_the_sensors_route_does_not_give_the_measures() -> None:
    api = Api(config())
    api.store.publish(report(measured()))

    sensor = conforming(api, "/api/v1/sensors/weaknesses", template="/api/v1/sensors/{sensor_id}")

    assert "measure" not in sensor["items"][0]
