"""The alerts: when a message is sent, what it says, and what is remembered."""

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_api import NOW, config, result

from stetho.alerts import state as saved
from stetho.alerts.channel import Channel, Delivery
from stetho.alerts.engine import UNKNOWN_AFTER, Alerts
from stetho.alerts.runner import AlertRunner
from stetho.config import Language
from stetho.i18n import load_translator
from stetho.probe import ProbeReport
from stetho.results import Item, SensorResult, Status

MARKER = "made-up-private-text"
STEP = timedelta(seconds=30)


class FakeChannel:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.answers: list[Delivery] = []

    def send(self, text: str) -> Delivery:
        delivery = self.answers.pop(0) if self.answers else Delivery.SENT
        if delivery is not Delivery.RETRY:
            self.sent.append(text)
        return delivery


class World:
    """One installation: its alerts, a clock that only the test moves, and a fake channel."""

    def __init__(self, tmp_path: Path, language: str = "en", **settings: object) -> None:
        self.folder = tmp_path
        self.config = config(language=language)
        object.__setattr__(self.config.paths, "results_dir", tmp_path)
        for name, value in settings.items():
            object.__setattr__(self.config.alerts, name, value)
        self.channel = FakeChannel()
        self.now = NOW
        self.alerts = self.start()

    def start(self) -> Alerts:
        translator = load_translator(self.config.language)
        return Alerts(self.config, translator, self.channel, self.folder / "alerts.json")

    def read(self, *sensors: SensorResult, times: int = 1, step: timedelta = STEP) -> list[str]:
        """Follow the same reading `times` times. The messages that these gave."""
        before = len(self.channel.sent)
        for _ in range(times):
            report = ProbeReport(Status.OK, self.now, sensors, ())
            self.alerts.run_pass(report, self.now)
            self.now += step
        return self.channel.sent[before:]


def card(status: Status, sensor: str = "one", **changes: Any) -> SensorResult:
    return result(sensor, status, **changes)


def element(item: str, status: Status, **changes: Any) -> Item:
    values: dict[str, Any] = {"id": item, "label": f"Label {item}", "status": status}
    return Item(**({"summary": f"Item {item}"} | values | changes))


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


# --- Incidents ---------------------------------------------------------------------------------


def test_a_problem_is_told_once_it_lasts_two_readings_and_only_once(world: World) -> None:
    assert world.read(card(Status.WARN)) == []
    first = world.read(card(Status.WARN, advice="Do this"))
    again = world.read(card(Status.WARN), times=5)

    assert len(first) == 1
    assert "Title one: Summary one" in first[0]
    assert "Warning" in first[0]
    assert again == []


@pytest.mark.parametrize("status", [Status.OK, Status.INFO])
def test_a_problem_that_goes_away_before_two_readings_is_never_told(
    world: World, status: Status
) -> None:
    world.read(card(Status.CRITICAL))

    assert world.read(card(status), times=3) == []
    assert world.read(card(Status.CRITICAL)) == []  # counted again from one


def test_the_end_is_told_after_two_readings_with_the_duration(world: World) -> None:
    world.read(card(Status.WARN), times=2, step=timedelta(minutes=5))

    assert world.read(card(Status.OK)) == []
    ended = world.read(card(Status.OK))

    assert len(ended) == 1
    assert "Resolved · Title one, after 10 min" in ended[0]
    assert world.read(card(Status.OK), times=3) == []


def test_a_better_reading_between_two_bad_ones_restarts_the_end(world: World) -> None:
    world.read(card(Status.WARN), times=2)

    assert world.read(card(Status.OK), card(Status.WARN)) == []
    assert world.read(card(Status.OK)) == []
    assert len(world.read(card(Status.OK))) == 1


def test_a_worse_state_is_told_after_two_readings_and_a_better_one_is_not(world: World) -> None:
    world.read(card(Status.WARN), times=2)

    assert world.read(card(Status.CRITICAL)) == []
    worse = world.read(card(Status.CRITICAL))
    assert len(worse) == 1
    assert "Worse · now Critical" in worse[0]
    assert world.read(card(Status.WARN), times=3) == []
    assert world.read(card(Status.CRITICAL), times=3) == []  # told once at that level


def test_what_cannot_be_checked_is_told_only_after_ten_minutes(world: World) -> None:
    blind = card(Status.UNKNOWN)

    early = world.read(blind, times=19)  # 9 min 30 s
    late = world.read(blind, times=2)

    assert early == []
    assert len(late) == 1
    assert "Cannot be checked for 10 min" in late[0]
    assert timedelta(minutes=10) == UNKNOWN_AFTER


def test_a_reading_that_can_be_checked_again_restarts_the_ten_minutes(world: World) -> None:
    world.read(card(Status.UNKNOWN), times=19)
    world.read(card(Status.OK))

    assert world.read(card(Status.UNKNOWN), times=19) == []


def test_what_was_not_assessed_is_never_told_and_ends_nothing(world: World) -> None:
    not_assessed = card(Status.UNKNOWN, assessed=False)

    assert world.read(not_assessed, times=60) == []
    world.read(card(Status.WARN), times=2)
    # Nothing is known meanwhile: neither worse nor better.
    assert world.read(not_assessed, times=5) == []
    assert world.read(card(Status.OK)) == []
    assert len(world.read(card(Status.OK))) == 1


def test_a_problem_that_cannot_be_checked_any_more_does_not_end_the_incident(
    world: World,
) -> None:
    world.read(card(Status.CRITICAL), times=2)

    assert world.read(card(Status.UNKNOWN), times=5) == []
    assert world.read(card(Status.OK)) == []  # a doubt then one good reading: not yet


def test_an_unknown_state_that_lasts_then_gets_worse_is_told_as_worse(world: World) -> None:
    world.read(card(Status.UNKNOWN), times=21)

    world.read(card(Status.CRITICAL))
    worse = world.read(card(Status.CRITICAL))

    assert len(worse) == 1
    assert "Worse" in worse[0]


# --- Elements ----------------------------------------------------------------------------------


def test_each_element_has_its_incident_and_the_card_is_not_told_again(world: World) -> None:
    sensor = card(
        Status.CRITICAL,
        items=(element("a", Status.CRITICAL), element("b", Status.OK)),
    )

    world.read(sensor)
    sent = world.read(sensor)

    assert len(sent) == 1
    assert "Title one · Label a: Item a" in sent[0]
    assert "Label b" not in sent[0]
    assert "Title one: Summary one" not in sent[0]


def test_a_card_problem_that_no_element_explains_is_told(world: World) -> None:
    sensor = card(Status.WARN, items=(element("a", Status.OK),))

    world.read(sensor)

    assert "Title one: Summary one" in world.read(sensor)[0]


def test_an_element_that_disappears_is_told_after_two_readings(world: World) -> None:
    broken = card(Status.WARN, items=(element("a", Status.WARN),))
    world.read(broken, times=2)
    gone = card(Status.OK, items=(element("z", Status.OK),))

    assert world.read(gone) == []
    sent = world.read(gone)

    assert len(sent) == 1
    assert "No longer followed · Title one · Label a" in sent[0]
    assert world.read(gone, times=3) == []


@pytest.mark.parametrize(
    "unreliable",
    [card(Status.UNKNOWN), card(Status.UNKNOWN, assessed=False)],
)
def test_an_element_is_not_missing_while_its_card_cannot_list_it(
    world: World, unreliable: SensorResult
) -> None:
    world.read(card(Status.WARN, items=(element("a", Status.WARN),)), times=2)

    assert world.read(unreliable, times=1) == []
    assert world.read(card(Status.WARN, items=(element("a", Status.WARN),))) == []
    assert world.read(unreliable, times=3) == []


def test_a_card_that_disappears_is_told_as_no_longer_followed(world: World) -> None:
    world.read(card(Status.WARN), times=2)

    assert world.read(card(Status.OK, "two"), times=1) == []
    assert "No longer followed" in world.read(card(Status.OK, "two"))[0]


def test_an_element_that_was_never_told_leaves_no_trace(world: World) -> None:
    world.read(card(Status.WARN, items=(element("a", Status.WARN),)))

    assert world.read(card(Status.OK), times=3) == []
    assert json.loads((world.folder / "alerts.json").read_text())["elements"] == {}


# --- Hermes -----------------------------------------------------------------------------------


def quiet(status: Status = Status.CRITICAL) -> SensorResult:
    return card(status, items=(element("a", status, quiet=True),))


def test_a_problem_that_hermes_already_told_is_not_told_nor_its_end(world: World) -> None:
    assert world.read(quiet(), times=4) == []
    assert world.read(quiet(Status.OK), times=4) == []


def test_that_can_be_turned_off(tmp_path: Path) -> None:
    other = World(tmp_path, skip_if_hermes_already_alerted=False)

    assert len(other.read(quiet(), times=2)) == 1


# --- Remembering ------------------------------------------------------------------------------


def test_a_restart_during_an_incident_tells_nothing_new_and_still_ends_it(world: World) -> None:
    world.read(card(Status.WARN), times=2)

    world.alerts = world.start()

    assert world.read(card(Status.WARN), times=3) == []
    world.read(card(Status.OK))
    assert "Resolved" in world.read(card(Status.OK))[0]


def test_a_restart_before_the_second_reading_goes_on_counting(world: World) -> None:
    world.read(card(Status.WARN))

    world.alerts = world.start()

    assert len(world.read(card(Status.WARN))) == 1


@pytest.mark.parametrize(
    "content",
    [b"", b"not json", b"[]", b'{"version": 2}', b'{"version": 1}', b"x" * 2_000_000],
)
def test_a_state_that_cannot_be_read_starts_afresh(world: World, content: bytes) -> None:
    (world.folder / "alerts.json").write_bytes(content)

    world.alerts = world.start()

    assert world.read(card(Status.WARN)) == []
    assert len(world.read(card(Status.WARN))) == 1


def test_a_state_that_cannot_be_written_does_not_stop_the_alerts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(saved, "save", lambda *_: "PermissionError")

    world.read(card(Status.WARN))

    assert len(world.read(card(Status.WARN))) == 1


def test_a_state_that_cannot_be_written_is_said_once_by_its_error_type(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    (world.folder / "alerts.json").mkdir()  # a folder where the file should go

    world.read(card(Status.OK), times=4)

    assert caplog.text.count("cannot be written") == 1
    assert "IsADirectoryError" in caplog.text or "OSError" in caplog.text
    assert str(world.folder) not in caplog.text


def test_the_state_file_holds_no_text_of_hermes_and_is_replaced_whole(world: World) -> None:
    world.read(card(Status.WARN, items=(element("a", Status.WARN, details=()),)), times=2)

    written = (world.folder / "alerts.json").read_text()

    assert json.loads(written)["version"] == 1
    assert [path.name for path in world.folder.iterdir()] == ["alerts.json"]


# --- Delivery ---------------------------------------------------------------------------------


def test_a_message_that_cannot_be_sent_is_kept_and_sent_later_in_order(world: World) -> None:
    world.channel.answers = [Delivery.RETRY]
    first = card(Status.WARN)
    world.read(first, times=2)
    assert world.channel.sent == []

    both = (first, card(Status.WARN, "two"))
    world.read(*both)  # the first message goes, the second problem is only a doubt
    world.read(*both)

    assert [("Title one" in text, "Title two" in text) for text in world.channel.sent] == [
        (True, False),
        (False, True),
    ]


def test_a_message_that_the_channel_refuses_for_good_is_dropped(world: World) -> None:
    world.channel.answers = [Delivery.REFUSED]

    world.read(card(Status.WARN), times=2)
    world.read(card(Status.WARN), times=3)

    assert len(world.channel.sent) == 1  # not sent again


def test_the_messages_waiting_are_limited(world: World) -> None:
    world.channel.answers = [Delivery.RETRY] * 1000
    many = tuple(card(Status.WARN, f"s{number:03}") for number in range(30))

    for _ in range(80):
        world.read(*many, times=2)
        world.read(*[card(Status.OK, f"s{number:03}") for number in range(30)], times=2)

    assert len(json.loads((world.folder / "alerts.json").read_text())["outbox"]) <= saved.MAX_OUTBOX


def test_what_one_reading_gave_is_grouped_and_split_under_the_limit(world: World) -> None:
    many = tuple(card(Status.CRITICAL, f"s{number:03}", summary="x" * 200) for number in range(30))

    world.read(*many)
    sent = world.read(*many)

    assert 1 < len(sent) < 30
    assert all(len(text) <= 1900 for text in sent)
    assert sum(text.count("Critical") for text in sent) == 30


def test_a_text_that_is_too_long_is_cut(world: World) -> None:
    giant = card(Status.CRITICAL, summary="y" * 5000)

    world.read(giant)

    assert all(len(text) <= 1900 for text in world.read(giant))


# --- What a message holds ----------------------------------------------------------------------


def test_a_message_holds_no_detail_nor_hidden_text(world: World) -> None:
    sensor = card(
        Status.CRITICAL,
        details=(),
        items=(element("a", Status.CRITICAL, advice="Read the logs", quiet=False),),
    )
    world.read(sensor)

    text = world.read(sensor)[0]

    assert text.splitlines()[0] == "STETHO · Hermes"
    assert "What to do: Read the logs" in text
    assert MARKER not in text


@pytest.mark.parametrize(("language", "word"), [("fr", "Critique"), ("es", "Crítico")])
def test_the_messages_follow_the_language(tmp_path: Path, language: str, word: str) -> None:
    other = World(tmp_path, language)
    other.read(card(Status.CRITICAL, advice="x"), times=2)

    assert word in other.channel.sent[0]
    assert "What to do" not in other.channel.sent[0]
    other.read(card(Status.OK), times=2)
    assert len(other.channel.sent) == 2


@pytest.mark.parametrize("language", list(Language))
def test_every_kind_of_message_has_its_words(tmp_path: Path, language: Language) -> None:
    other = World(tmp_path, language.value)
    problem = card(Status.WARN, items=(element("a", Status.WARN, advice="Do"),))

    other.read(problem, times=2)  # opened, with its advice
    other.read(card(Status.CRITICAL, items=(element("a", Status.CRITICAL),)), times=2)  # worse
    other.read(card(Status.UNKNOWN, "two"), times=21)  # cannot be checked
    other.read(card(Status.OK, "two"), times=2)  # resolved
    other.read(card(Status.OK, "three"), times=2)  # the first card is gone

    text = "\n".join(other.channel.sent)
    assert len(other.channel.sent) == 5
    assert "alerts." not in text
    assert "{" not in text


# --- Actions of NURSE --------------------------------------------------------------------------


def entry(
    status: str = "done", action: str = "RESTART_GATEWAY", target: str | None = None, **result: Any
) -> dict[str, Any]:
    identifier = result.pop("rx_id", "rx-1")
    return {
        "prescription": {
            "rx_id": identifier,
            "action": action,
            "target": target,
            "origin": "manual",
            "requested_by": "someone-private",
            "created_at": "2026-01-15T11:00:00Z",
        },
        "result": {
            "rx_id": identifier,
            "status": status,
            "refusal_reason": None,
            "exit_code": 0,
            "output_excerpt": MARKER,
            "anomaly": None,
            "started_at": "2026-01-15T11:00:00Z",
            "finished_at": "2026-01-15T11:00:30Z",
            "verified": True,
            **result,
        },
    }


def log(world: World, *entries: Any) -> None:
    (world.folder / "_log.json").write_text(json.dumps(list(entries)))


def test_the_actions_that_ran_before_the_alerts_are_not_news(world: World) -> None:
    log(world, entry(rx_id="rx-old"))

    assert world.read(card(Status.OK)) == []
    log(world, entry(rx_id="rx-new"), entry(rx_id="rx-old"))

    sent = world.read(card(Status.OK))

    assert len(sent) == 1
    assert "Action · RESTART_GATEWAY: Done." in sent[0]
    assert world.read(card(Status.OK), times=3) == []


def test_each_ended_action_is_told_without_who_asked_or_what_it_printed(world: World) -> None:
    log(world)
    world.read(card(Status.OK))
    log(
        world,
        entry("failed", rx_id="rx-3", target="abcdef012345", exit_code=2),
        entry("timeout", rx_id="rx-2"),
        entry("done", rx_id="rx-1"),
    )

    sent = world.read(card(Status.OK))

    assert len(sent) == 1
    lines = sent[0].splitlines()
    assert [line for line in lines if line.startswith("Action")] == [
        "Action · RESTART_GATEWAY: Done.",
        "Action · RESTART_GATEWAY: The action took too long: it was not known whether it had"
        " ended.",
        "Action · RESTART_GATEWAY · abcdef012345: The action failed.",
    ]
    assert "someone-private" not in sent[0]
    assert MARKER not in sent[0]


def test_a_refused_request_is_not_an_action_but_a_refusal_after_the_start_is(
    world: World,
) -> None:
    log(world)
    world.read(card(Status.OK))
    log(
        world,
        entry("refused", rx_id="rx-2", refusal_reason="docker_failed"),
        entry("refused", rx_id="rx-1", refusal_reason="busy", started_at=None, finished_at=None),
    )

    sent = world.read(card(Status.OK))

    assert len(sent) == 1
    assert "Docker could not prepare the command" in sent[0]
    assert "Another action was running" not in sent[0]


def test_a_request_that_could_not_be_read_is_not_an_action(world: World) -> None:
    log(world)
    world.read(card(Status.OK))
    unreadable = entry("refused", rx_id="rx-1", refusal_reason="invalid_request")
    unreadable["prescription"] = None
    log(world, unreadable)

    assert world.read(card(Status.OK)) == []


def test_a_refusal_of_the_docker_proxy_is_told_at_once(world: World) -> None:
    log(world)
    world.read(card(Status.OK))
    log(
        world,
        entry("refused", refusal_reason="proxy_denied", anomaly="proxy_denied", started_at=None),
    )

    sent = world.read(card(Status.OK))

    assert len(sent) == 1
    assert "Check now · the Docker proxy refused a call of NURSE" in sent[0]


def test_the_label_of_an_action_comes_from_nurse_when_it_says_it(world: World) -> None:
    log(world)
    world.read(card(Status.OK))
    summary = {
        "written_at": NOW.isoformat(),
        "actions_allowed": True,
        "restart_allowed_at": None,
        "actions": [
            {
                "code": "RESTART_GATEWAY",
                "label": {"en": "Restart the gateway"},
                "target": None,
                "auto": False,
                "restart": True,
            }
        ],
    }
    (world.folder / "_catalogue.json").write_text(json.dumps(summary))
    log(world, entry())

    assert "Action · Restart the gateway: Done." in world.read(card(Status.OK))[0]


@pytest.mark.parametrize("content", [None, "not json", "[1]", "[]"])
def test_a_log_that_cannot_be_read_tells_nothing_and_breaks_nothing(
    world: World, content: str | None
) -> None:
    if content is not None:
        (world.folder / "_log.json").write_text(content)

    assert world.read(card(Status.WARN), times=2) != []


def test_an_action_is_never_told_twice_even_after_a_restart(world: World) -> None:
    log(world)
    world.read(card(Status.OK))
    log(world, entry())
    world.read(card(Status.OK))

    world.alerts = world.start()

    assert world.read(card(Status.OK), times=2) == []


# --- The runner --------------------------------------------------------------------------------


class Crashing:
    def __init__(self) -> None:
        self.reports: list[ProbeReport] = []

    def run_pass(self, report: ProbeReport, _now: object) -> None:
        self.reports.append(report)
        raise KeyError(MARKER)


def test_only_the_latest_reading_is_followed_and_a_crash_is_not_written_with_its_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    crashing = Crashing()
    runner = AlertRunner(crashing)  # type: ignore[arg-type]  # a stand-in with run_pass only
    first = ProbeReport(Status.OK, NOW, (), ())
    second = ProbeReport(Status.WARN, NOW, (), ())

    runner.run_once()
    runner.notify(first)
    runner.notify(second)
    runner.run_once()
    runner.run_once()

    assert crashing.reports == [second]
    assert MARKER not in caplog.text
    assert "alert pass failed: KeyError" in caplog.text


def test_the_channel_is_a_separate_part() -> None:
    channel: Channel = FakeChannel()

    assert channel.send("x") is Delivery.SENT


# --- Review of the alerts ----------------------------------------------------------------------


class Breaking:
    """A channel that fails in a way that no `Delivery` tells, on the given calls."""

    def __init__(self, fail_on: set[int]) -> None:
        self.calls: list[str] = []
        self.sent = self.calls  # what `World` counts
        self.fail_on = fail_on

    def send(self, text: str) -> Delivery:
        self.calls.append(text)
        if len(self.calls) in self.fail_on:
            raise RuntimeError(MARKER)
        return Delivery.SENT


def test_a_channel_that_breaks_neither_repeats_messages_nor_loses_the_state(
    world: World,
) -> None:
    breaking = Breaking({2})
    world.channel = breaking  # type: ignore[assignment]  # the stand-in has the same `send`
    world.alerts = world.start()
    many = tuple(card(Status.CRITICAL, f"s{number}", summary="x" * 1500) for number in range(3))
    world.read(*many)

    with pytest.raises(RuntimeError):
        world.read(*many)

    state = json.loads((world.folder / "alerts.json").read_text())
    assert len(breaking.calls) == 2
    assert len(state["outbox"]) == 2  # the first one went, the others wait
    world.read(*many)
    assert len(set(breaking.calls)) == len(breaking.calls) - 1  # only the broken one is repeated


def test_only_a_few_messages_go_out_at_each_reading_and_the_loss_is_said(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.channel.answers = [Delivery.RETRY]
    many = tuple(
        card(Status.CRITICAL, f"s{number:03}", summary="x" * 1500) for number in range(120)
    )

    world.read(*many)
    world.read(*many)

    assert len(world.channel.sent) == 0  # the first one is retried: nothing goes out
    assert "alert messages were lost" in caplog.text
    world.read(*many)
    assert len(world.channel.sent) == 5


def test_a_card_that_an_element_now_explains_is_not_told_as_gone(world: World) -> None:
    world.read(card(Status.WARN, items=(element("a", Status.OK),)), times=2)
    explained = card(Status.WARN, items=(element("a", Status.WARN),))

    sent = world.read(explained, times=4)

    assert [("No longer followed" in text, "Label a" in text) for text in sent] == [(False, True)]
    assert not any("Resolved" in text for text in sent)


def test_an_action_that_is_only_waiting_is_told_when_it_ends(world: World) -> None:
    log(world)
    world.read(card(Status.OK))
    log(world, entry("queued", rx_id="rx-1", started_at=None, finished_at=None))

    assert world.read(card(Status.OK)) == []
    log(world, entry("done", rx_id="rx-1"))

    assert "Done." in world.read(card(Status.OK))[0]
