"""The incidents behind the alerts, and the messages they give.

A message holds only texts of STETHO, and the names it shows for what is followed. Nothing that
Hermes wrote reaches it: STETHO never keeps it.
"""

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from stetho import exchange
from stetho.alerts import state as saved
from stetho.alerts.channel import MAX_MESSAGE_CHARS, Channel, Delivery
from stetho.alerts.state import Element, State
from stetho.config import Config
from stetho.durations import duration_text
from stetho.exchange import REFUSAL_REASONS
from stetho.i18n import Translator
from stetho.probe import ProbeReport
from stetho.results import Item, SensorResult, Status

_LOG = logging.getLogger(__name__)
# Without a diagnosis for this long, STETHO is blind: that is told too.
UNKNOWN_AFTER = timedelta(minutes=10)
# Each is bounded by the time limit of the call, not by a total: a few at a time.
MAX_SENDS = 5
_SEPARATOR = "|"  # between the sensor and the element: the identifier of a sensor has none
_LEVELS = {Status.OK: 0, Status.INFO: 0, Status.UNKNOWN: 1, Status.WARN: 2, Status.CRITICAL: 3}
_PROBLEM = 2  # from `warn`


@dataclass(frozen=True)
class _Seen:
    """One thing followed, as the last reading shows it."""

    key: str
    name: str
    status: Status
    level: int | None  # None: not assessed, which says nothing
    summary: str
    advice: str | None
    quiet: bool  # Hermes already alerted about it


def _level(status: Status, *, assessed: bool) -> int | None:
    return _LEVELS[status] if assessed else None  # what was not assessed says nothing


def _covered(sensor: SensorResult) -> bool:
    """Whether an element says what the card says."""
    return any(item.assessed and item.status is sensor.status for item in sensor.items)


def _seen_of(sensor: SensorResult) -> Iterator[_Seen]:
    level = _level(sensor.status, assessed=sensor.assessed)
    if level is not None and not (level >= 1 and _covered(sensor)):
        yield _Seen(
            sensor.id, sensor.title, sensor.status, level, sensor.summary, sensor.advice, False
        )
    for item in sensor.items:
        yield _item_seen(sensor, item)


def _item_seen(sensor: SensorResult, item: Item) -> _Seen:
    return _Seen(
        f"{sensor.id}{_SEPARATOR}{item.id}",
        f"{sensor.title} · {item.label}",
        item.status,
        _level(item.status, assessed=item.assessed),
        item.summary,
        item.advice,
        item.quiet,
    )


def _reliable(report: ProbeReport) -> set[str]:
    """The cards whose list of elements can be believed: a missing element means something."""
    return {
        sensor.id
        for sensor in report.sensors
        if sensor.assessed and sensor.status is not Status.UNKNOWN
    }


class Alerts:
    def __init__(
        self, config: Config, translator: Translator, channel: Channel, state_file: Path
    ) -> None:
        self._config = config
        self._translator = translator
        self._channel = channel
        self._file = state_file
        self._state: State = saved.load(state_file)
        self._debounce = config.alerts.debounce_checks
        self._unsaved: str | None = None  # why the state could not be written, if it could not

    def _text(self, key: str, **values: str | int) -> str:
        return self._translator.text(f"alerts.{key}", **values)

    def _age(self, since: datetime, now: datetime) -> str:
        return duration_text(now - since, self._translator)

    def run_pass(self, report: ProbeReport, now: datetime) -> None:
        """Follow one reading, then send what it gave and what was left unsent."""
        blocks: list[str] = []
        blocks += self._follow(report, now)
        blocks += self._actions(now)
        self._state.outbox += self._messages_of(blocks)
        if len(self._state.outbox) > saved.MAX_OUTBOX:
            lost = len(self._state.outbox) - saved.MAX_OUTBOX
            _LOG.error("%s alert messages were lost: too many wait to be sent", lost)
            del self._state.outbox[:lost]
        try:
            self._flush()
        finally:
            failure = saved.save(self._file, self._state)
        # Said when it starts and when it ends: not at every reading.
        if failure != self._unsaved:
            if failure is None:
                _LOG.info("the state of the alerts is written again")
            else:
                _LOG.error("the state of the alerts cannot be written: %s", failure)
            self._unsaved = failure

    # --- Incidents -----------------------------------------------------------------------------

    def _follow(self, report: ProbeReport, now: datetime) -> list[str]:
        blocks: list[str] = []
        seen = {item.key: item for sensor in report.sensors for item in _seen_of(sensor)}
        for item in seen.values():
            blocks += self._step(item, now)
        reliable = _reliable(report)
        present = {sensor.id for sensor in report.sensors}
        explained = {sensor.id for sensor in report.sensors if _covered(sensor)}
        for key in list(self._state.elements):
            sensor = key.partition(_SEPARATOR)[0]
            if key in explained:
                # Still a problem, now said by an element: not a card that is gone.
                del self._state.elements[key]
            elif key not in seen and (sensor in reliable or sensor not in present):
                blocks += self._missing(key, now)
        return blocks

    def _step(self, item: _Seen, now: datetime) -> list[str]:
        elements = self._state.elements
        element = elements.get(item.key)
        if item.level is None:
            return []
        if item.level == 0:
            return self._healthy(item.key, element, now)
        if element is None:
            element = elements[item.key] = Element(item.name, now)
        element.name = item.name
        element.absent = 0
        if item.level >= _PROBLEM:
            return self._problem(element, item, item.level)
        return self._unknown(element, item, now, item.level)

    def _healthy(self, key: str, element: Element | None, now: datetime) -> list[str]:
        if element is None:
            return []
        if not element.announced:
            del self._state.elements[key]  # it was only a doubt
            return []
        element.up, element.absent = 0, 0
        element.ok += 1
        if element.ok < self._debounce:
            return []
        del self._state.elements[key]
        if element.silent:
            return []
        return [self._text("line.resolved", name=element.name, age=self._age(element.since, now))]

    def _problem(self, element: Element, item: _Seen, level: int) -> list[str]:
        element.unknown_since = None
        element.ok = 0
        if element.announced:
            if level <= element.announced:
                element.up = 0
                return []
            element.up += 1
            if element.up < self._debounce:
                return []
            element.up, element.announced = 0, level
            return [] if element.silent else [self._describe("line.escalated", item)]
        element.seen += 1
        if element.seen < self._debounce:
            return []
        element.announced = level
        element.silent = item.quiet and self._config.alerts.skip_if_hermes_already_alerted
        return [] if element.silent else [self._describe("line.opened", item)]

    def _unknown(self, element: Element, item: _Seen, now: datetime, level: int) -> list[str]:
        if element.announced:
            element.ok = 0  # blind: it neither ends the incident nor adds to it
            return []
        if element.unknown_since is None:
            element.unknown_since, element.seen = now, 0
        if now - element.unknown_since < UNKNOWN_AFTER:
            return []
        element.announced = level
        return [self._describe("line.unknown", item, age=self._age(element.unknown_since, now))]

    def _missing(self, key: str, now: datetime) -> list[str]:
        element = self._state.elements[key]
        if not element.announced:
            del self._state.elements[key]
            return []
        element.absent += 1
        if element.absent < self._debounce:
            return []
        del self._state.elements[key]
        if element.silent:
            return []
        return [self._text("line.gone", name=element.name, age=self._age(element.since, now))]

    def _describe(self, key: str, item: _Seen, *, age: str | None = None) -> str:
        if age is not None:
            line = self._text(key, name=item.name, summary=item.summary, age=age)
        else:
            level = self._translator.text(f"status.{item.status.value}")
            line = self._text(key, name=item.name, summary=item.summary, level=level)
        if item.advice:
            return f"{line}\n{self._text('line.advice', advice=item.advice)}"
        return line

    # --- Actions of NURSE ----------------------------------------------------------------------

    def _actions(self, now: datetime) -> list[str]:
        try:
            entries = exchange.read_log(self._config.paths.results_dir)
        except (exchange.UnreadableError, OSError):
            return []  # tried again at the next reading
        known = set(self._state.actions_seen)
        # `queued` has no end yet: it is told when it has one.
        ended = [
            entry
            for entry in reversed(entries)
            if entry["result"]["rx_id"] not in known and entry["result"]["status"] != "queued"
        ]
        self._state.actions_seen += [entry["result"]["rx_id"] for entry in ended]
        del self._state.actions_seen[: -saved.MAX_ACTIONS_SEEN]
        if not self._state.actions_started:
            # What happened before the alerts started is not news.
            self._state.actions_started = True
            return []
        labels = self._labels(now)
        lines = (self._action_line(entry, labels) for entry in ended)
        return [line for line in lines if line is not None]

    def _labels(self, now: datetime) -> dict[str, str]:
        catalogue = exchange.read_catalogue(self._config.paths.results_dir, now)
        if catalogue is None:
            return {}
        language = self._translator.language.value
        return {
            code: action.labels.get(language, action.labels["en"])
            for code, action in catalogue.actions.items()
        }

    def _action_line(self, entry: exchange.Document, labels: dict[str, str]) -> str | None:
        asked, result = entry["prescription"], entry["result"]
        if asked is None:
            return None  # a request that could not even be read is not an action
        code = asked["action"]
        name = labels.get(code, code)
        if asked["target"]:
            name = f"{name} · {asked['target']}"
        if result["anomaly"] == "proxy_denied":
            return self._text("line.proxy_denied", action=name)
        if result["status"] == "refused" and result["started_at"] is None:
            return None  # a refused request: nothing was done
        words = self._translator.text(f"page.log.outcome.{result['status']}")
        reason = result["refusal_reason"]
        if result["status"] == "refused":
            known = reason if reason in REFUSAL_REASONS else "other"
            words = f"{words} {self._translator.text(f'page.log.reason.{known}')}"
        return self._text("line.action", action=name, result=words)

    # --- Messages ------------------------------------------------------------------------------

    def _messages_of(self, blocks: list[str]) -> list[str]:
        """Everything that one reading gave, in as few messages as possible."""
        if not blocks:
            return []
        title = self._text("title")
        room = MAX_MESSAGE_CHARS - len(title) - 2
        messages: list[str] = []
        current: list[str] = []
        size = 0
        for whole in blocks:
            block = whole[:room]
            if current and size + len(block) + 2 > room:
                messages.append("\n\n".join([title, *current]))
                current, size = [], 0
            current.append(block)
            size += len(block) + 2
        messages.append("\n\n".join([title, *current]))
        return messages

    def _flush(self) -> None:
        """At most `MAX_SENDS` messages: the others wait, so that one reading stays short."""
        sent = 0
        try:
            for text in self._state.outbox[:MAX_SENDS]:
                delivery = self._channel.send(text)
                if delivery is Delivery.RETRY:
                    break  # the next ones would wait as well, and the order is kept
                sent += 1  # sent, or refused for good
        finally:
            # Whatever went out is not sent again, even if the channel failed in a strange way.
            del self._state.outbox[:sent]
