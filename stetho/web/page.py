"""What the status page shows, prepared in Python: the template only presents it."""

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from math import ceil
from zoneinfo import ZoneInfo

from stetho.anomalies import HIDDEN, AnomalyEntry, describe
from stetho.durations import duration_text
from stetho.exchange import REFUSAL_REASONS, Catalogue, Document
from stetho.i18n import Translator
from stetho.results import Item, SensorResult, Status
from stetho.web import weaknesses
from stetho.web.report import View

_PROBLEMS = (Status.CRITICAL, Status.WARN, Status.UNKNOWN)  # most severe first
# Runs a whole job again, even to repeat a lost delivery: its confirmation says so.
_RERUN = "RERUN_JOB"


@dataclass(frozen=True)
class Moment:
    """A time as shown: how long ago, and the exact date on hover."""

    relative: str
    exact: str
    machine: str


@dataclass(frozen=True)
class Problem:
    status: Status
    rank: int  # 0 is the most severe
    source: str
    summary: str
    advice: str
    key: str  # of the card or element: its buttons are shown on the line too


@dataclass(frozen=True)
class AnomalyRow:
    module: str
    source: str
    code: str
    message: str
    received: str
    expected: str
    first_seen: Moment
    last_seen: Moment
    count: int


@dataclass(frozen=True)
class Button:
    key: str  # unique in the page, to find the button again after a refresh
    action: str
    label: str
    subject: str  # the card, or the element of a card, that offers it
    restart: bool
    wait: int  # seconds before a restart may be asked again, or 0
    target: str | None  # sent with the request, for an action that needs one
    rerun: bool


@dataclass(frozen=True)
class FromNurse:
    """What was read of NURSE for one page."""

    catalogue: Catalogue | None = None  # None: no action can be offered
    log: Sequence[Document] | None = None  # None: it cannot be read


_NOTHING_FROM_NURSE = FromNurse()


@dataclass(frozen=True)
class LogRow:
    """One request of the log of NURSE, in words."""

    moment: Moment | None
    action: str
    target: str
    requester: str
    result: str


@dataclass(frozen=True)
class Tool:
    """An action of the Actions tab, offered whatever the diagnosis."""

    key: str  # of its buttons
    label: str
    last: str  # its last run in the log of NURSE, in words
    last_moment: Moment | None


@dataclass(frozen=True)
class ToolsTab:
    notice: str | None  # why no action is offered, or None
    gateway: SensorResult | None  # the card of the gateway, shown for context
    tools: tuple[Tool, ...]


@dataclass(frozen=True)
class Page:
    status: Status
    summary: str
    checked: Moment | None
    problems: tuple[Problem, ...]
    sensors: tuple[SensorResult, ...]
    anomalies: tuple[AnomalyRow, ...]
    buttons: Mapping[str, tuple[Button, ...]]  # by sensor, or by sensor and item
    # By sensor: the elements with a problem, the most severe first, shown on the card; the
    # others, folded in its details.
    pinned: Mapping[str, tuple[Item, ...]]
    folded: Mapping[str, tuple[Item, ...]]
    log: tuple[LogRow, ...] | None  # None: the log cannot be read, which is not an empty one
    weaknesses: weaknesses.Tab | None  # None: the module is off
    tools: ToolsTab


def _offers(
    sensors: tuple[SensorResult, ...],
) -> Iterator[tuple[str, str, tuple[str, ...], str | None]]:
    """For each card and element: its key, its name, the actions of its diagnosis and the
    target it can be named by."""
    for sensor in sensors:
        yield sensor.id, sensor.title, sensor.actions, None
        for item in sensor.items:
            key, name = f"{sensor.id}/{item.id}", f"{sensor.title} · {item.label}"
            yield key, name, item.actions, item.target


def _buttons(
    sensors: tuple[SensorResult, ...], catalogue: Catalogue | None, language: str, now: datetime
) -> dict[str, tuple[Button, ...]]:
    """Only the actions that the diagnosis offers and that NURSE says it can run."""
    if catalogue is None:
        return {}
    wait = _wait(catalogue, now)
    found: dict[str, tuple[Button, ...]] = {}
    for key, subject, codes, target in _offers(sensors):
        buttons = []
        for code in codes:
            action = catalogue.actions.get(code)
            # NURSE refuses an action without the target it needs.
            if action is None or (action.target is not None and target is None):
                continue
            label = action.labels.get(language, action.labels["en"])
            delay = wait if action.restart else 0
            buttons.append(
                Button(
                    key=f"{key}:{code}",
                    action=code,
                    label=label,
                    subject=subject,
                    restart=action.restart,
                    wait=delay,
                    target=None if action.target is None else target,
                    rerun=code == _RERUN,
                )
            )
        if buttons:
            found[key] = tuple(buttons)
    return found


_TOOLS = "tools"  # prefix of the keys of the Actions tab


def _wait(catalogue: Catalogue, now: datetime) -> int:
    allowed_at = catalogue.restart_allowed_at
    return 0 if allowed_at is None else max(0, ceil((allowed_at - now).total_seconds()))


def _tool_buttons(
    current: View, catalogue: Catalogue | None, translator: Translator, now: datetime
) -> dict[str, tuple[Button, ...]]:
    """Every action without target that NURSE can run, on data that is not outdated."""
    if catalogue is None or current.stale or current.report is None:
        return {}
    language, wait = translator.language.value, _wait(catalogue, now)
    found: dict[str, tuple[Button, ...]] = {}
    for code, action in catalogue.actions.items():
        if action.target is not None:
            continue
        key = f"{_TOOLS}/{code}"
        found[key] = (
            Button(
                key=f"{key}:{code}",
                action=code,
                label=action.labels.get(language, action.labels["en"]),
                subject=translator.text("page.tools.subject"),
                restart=action.restart,
                wait=wait if action.restart else 0,
                target=None,
                rerun=code == _RERUN,
            ),
        )
    return found


def _last_run(
    code: str, nurse: FromNurse, translator: Translator, now: datetime, zone: ZoneInfo
) -> tuple[str, Moment | None]:
    if nurse.log is None:
        return translator.text("page.tools.last_unknown"), None
    for entry in nurse.log:  # the most recent first
        asked, result = entry["prescription"], entry["result"]
        # A refused request never ran: only an action that started counts.
        if asked is not None and asked["action"] == code and result["started_at"] is not None:
            moment = _logged_at(result["finished_at"], now, translator, zone)
            return _result_words(result, translator), moment
    return translator.text("page.tools.not_logged"), None


def _tools(
    current: View,
    buttons: Mapping[str, tuple[Button, ...]],
    nurse: FromNurse,
    translator: Translator,
    last_run: Callable[[str], tuple[str, Moment | None]],
) -> ToolsTab:
    gateway = next((sensor for sensor in current.sensors if sensor.id == "gateway"), None)
    if current.report is None:
        notice: str | None = translator.text("page.tools.no_reading")
    elif current.stale:
        notice = translator.text("page.tools.outdated")
    elif nurse.catalogue is None:
        notice = translator.text("page.tools.unavailable")
    elif not buttons:
        notice = translator.text("page.tools.none")
    else:
        notice = None
    tools = []
    for key, (button,) in buttons.items():
        last, moment = last_run(button.action)
        tools.append(Tool(key, button.label, last, moment))
    return ToolsTab(notice, gateway, tuple(tools))


def _moment(value: datetime, now: datetime, translator: Translator, zone: ZoneInfo) -> Moment:
    age = duration_text(now - value, translator)
    exact = value.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")
    return Moment(translator.text("page.ago", age=age), f"{exact} ({zone.key})", value.isoformat())


def _failing(sensor: SensorResult) -> list[Item]:
    """The assessed elements with a problem, the most severe first, otherwise in their order."""
    items = [item for item in sensor.items if item.status in _PROBLEMS and item.assessed]
    return sorted(items, key=lambda item: _PROBLEMS.index(item.status))


def _calm(sensor: SensorResult) -> tuple[Item, ...]:
    """The other elements, in their order."""
    failing = {item.id for item in _failing(sensor)}
    return tuple(item for item in sensor.items if item.id not in failing)


def _problems(sensors: tuple[SensorResult, ...]) -> tuple[Problem, ...]:
    found: list[Problem] = []
    for sensor in sensors:
        # The failing items say more than the card that sums them up.
        items = _failing(sensor)
        for item in items:
            found.append(
                Problem(
                    item.status,
                    _PROBLEMS.index(item.status),
                    f"{sensor.title} · {item.label}",
                    item.summary,
                    item.advice or "",
                    f"{sensor.id}/{item.id}",
                )
            )
        covered = any(item.status is sensor.status for item in items)
        if sensor.assessed and sensor.status in _PROBLEMS and not covered:
            found.append(
                Problem(
                    sensor.status,
                    _PROBLEMS.index(sensor.status),
                    sensor.title,
                    sensor.summary,
                    sensor.advice or "",
                    sensor.id,
                )
            )
    return tuple(sorted(found, key=lambda problem: problem.rank))


def _anomaly(
    entry: AnomalyEntry, now: datetime, translator: Translator, zone: ZoneInfo
) -> AnomalyRow:
    anomaly = entry.anomaly
    received = anomaly.received
    if received is HIDDEN:
        shown = translator.text("anomaly.hidden_value")
    else:
        shown = "" if received is None else str(received)
    return AnomalyRow(
        module=anomaly.module,
        source=anomaly.source or "",
        code=anomaly.code.value,
        message=describe(anomaly, translator)
        + ("" if anomaly.error is None else f" ({anomaly.error})"),
        received=shown,
        expected=", ".join(anomaly.expected),
        first_seen=_moment(entry.first_seen, now, translator, zone),
        last_seen=_moment(entry.last_seen, now, translator, zone),
        count=entry.count,
    )


def _logged_at(
    value: object, now: datetime, translator: Translator, zone: ZoneInfo
) -> Moment | None:
    if not isinstance(value, str):
        return None
    try:
        return _moment(datetime.fromisoformat(value), now, translator, zone)
    except OverflowError:  # a date at the very end of the calendar has no time zone to go to
        return None


def _result_words(result: Mapping[str, object], translator: Translator) -> str:
    status = result["status"]
    # Texts of their own: those of a request being followed speak of the present.
    words = translator.text(f"page.log.outcome.{status}")
    if status != "refused":
        return words
    reason = result["refusal_reason"]
    known = reason if reason in REFUSAL_REASONS else "other"
    return f"{words} {translator.text(f'page.log.reason.{known}')}"


def _log(
    nurse: FromNurse, translator: Translator, now: datetime, zone: ZoneInfo
) -> tuple[LogRow, ...] | None:
    """The log in the order of NURSE, the most recent first."""
    if nurse.log is None:
        return None
    catalogue = nurse.catalogue
    rows = []
    for entry in nurse.log:
        asked, result = entry["prescription"], entry["result"]
        if asked is None:
            action, target, requester = translator.text("page.log.unreadable_request"), "", ""
        else:
            code = asked["action"]
            known = None if catalogue is None else catalogue.actions.get(code)
            action = code
            if known is not None:
                action = known.labels.get(translator.language.value, known.labels["en"])
            target, requester = asked["target"] or "", asked["requested_by"]
        moment = _logged_at(result["finished_at"], now, translator, zone)
        rows.append(LogRow(moment, action, target, requester, _result_words(result, translator)))
    return tuple(rows)


def build_page(
    current: View,
    now: datetime,
    translator: Translator,
    zone: ZoneInfo,
    nurse: FromNurse = _NOTHING_FROM_NURSE,
) -> Page:
    checked = current.checked_at
    tool_buttons = _tool_buttons(current, nurse.catalogue, translator, now)
    buttons = _buttons(current.sensors, nurse.catalogue, translator.language.value, now)
    return Page(
        status=current.status,
        summary=current.summary,
        checked=None if checked is None else _moment(checked, now, translator, zone),
        problems=_problems(current.sensors),
        sensors=current.sensors,
        anomalies=tuple(_anomaly(entry, now, translator, zone) for entry in current.anomalies),
        buttons={**buttons, **tool_buttons},
        pinned={sensor.id: tuple(_failing(sensor)) for sensor in current.sensors},
        folded={sensor.id: _calm(sensor) for sensor in current.sensors},
        log=_log(nurse, translator, now, zone),
        weaknesses=weaknesses.tab(weaknesses.find(current.sensors), translator),
        tools=_tools(
            current,
            tool_buttons,
            nurse,
            translator,
            lambda code: _last_run(code, nurse, translator, now, zone),
        ),
    )
