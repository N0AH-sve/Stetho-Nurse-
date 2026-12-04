"""The "Weaknesses" tab and its API: the measures of the weaknesses sensor, with their history."""

from dataclasses import dataclass
from datetime import datetime

from stetho.durations import duration_text
from stetho.i18n import Translator
from stetho.results import Item, Measure, Point, SensorResult, Status, Unit
from stetho.sizes import size_text

SENSOR = "weaknesses"
# The drawing of a history: 100 wide, 24 high, with a margin for the line.
_WIDTH = 100
_HEIGHT = 24
_MARGIN = 2

type Json = dict[str, object]


@dataclass(frozen=True)
class Row:
    """One line of the tab. Texts are ready to show."""

    status: Status
    assessed: bool
    label: str
    summary: str
    value: str | None
    thresholds: str | None
    trend: str | None  # how much it changed over the history
    curve: str | None  # the points of an SVG polyline, or None without enough history
    why: str
    advice: str | None


def _amount(value: int, unit: Unit, translator: Translator) -> str:
    if unit is Unit.BYTES:
        return size_text(value, translator)
    return str(value)


def _thresholds(measure: Measure, translator: Translator) -> str | None:
    if measure.unit is None or measure.warn is None or measure.critical is None:
        return None
    key = "page.weaknesses.above" if measure.unit is Unit.BYTES else "page.weaknesses.from"
    return translator.text(
        key,
        warn=_amount(measure.warn, measure.unit, translator),
        critical=_amount(measure.critical, measure.unit, translator),
    )


def _trend(history: tuple[Point, ...], unit: Unit | None, translator: Translator) -> str | None:
    if unit is None or len(history) < 2:  # noqa: PLR2004  # a change needs two points
        return None
    first, last = history[0], history[-1]
    change = last.value - first.value
    amount = _amount(abs(change), unit, translator)
    period = duration_text(last.at - first.at, translator)
    if change == 0:
        return translator.text("page.weaknesses.steady", period=period)
    key = "page.weaknesses.grew" if change > 0 else "page.weaknesses.shrank"
    return translator.text(key, amount=amount, period=period)


def _curve(history: tuple[Point, ...]) -> str | None:
    """Polyline points: time across, value up. Flat in the middle when nothing changed."""
    if len(history) < 2:  # noqa: PLR2004  # a line needs two points
        return None
    start, end = history[0].at, history[-1].at
    span = (end - start).total_seconds() or 1.0
    low = min(point.value for point in history)
    high = max(point.value for point in history)
    room = _HEIGHT - 2 * _MARGIN
    points = []
    for point in history:
        x = (point.at - start).total_seconds() / span * _WIDTH
        share = 0.5 if high == low else (point.value - low) / (high - low)
        y = _HEIGHT - _MARGIN - share * room
        points.append(f"{x:.1f},{y:.1f}")
    return " ".join(points)


def _row(item: Item, measure: Measure, translator: Translator) -> Row:
    value = None
    if measure.value is not None and measure.unit is not None:
        value = _amount(measure.value, measure.unit, translator)
        if not measure.complete:
            value = translator.text("page.weaknesses.at_least", value=value)
    return Row(
        status=item.status,
        assessed=item.assessed,
        label=item.label,
        summary=item.summary,
        value=value,
        thresholds=_thresholds(measure, translator),
        trend=_trend(measure.history, measure.unit, translator),
        curve=_curve(measure.history),
        why=measure.why,
        advice=item.advice,
    )


def find(sensors: tuple[SensorResult, ...]) -> SensorResult | None:
    return next((sensor for sensor in sensors if sensor.id == SENSOR), None)


@dataclass(frozen=True)
class Tab:
    rows: tuple[Row, ...]
    # The sentence of the card when the sensor could not tell, so that a failed reading never
    # looks like an empty one.
    notice: str | None


def tab(sensor: SensorResult | None, translator: Translator) -> Tab | None:
    """The content of the tab, or None without the module."""
    if sensor is None:
        return None
    failed = sensor.status is Status.UNKNOWN or not sensor.assessed
    return Tab(
        rows=tuple(
            _row(item, item.measure, translator)
            for item in sensor.items
            if item.measure is not None
        ),
        notice=sensor.summary if failed else None,
    )


def _point(point: Point) -> Json:
    return {"at": point.at.isoformat(), "value": point.value}


def check_json(item: Item, measure: Measure, checked_at: datetime) -> Json:
    return {
        "id": measure.check,
        "item": item.id,
        "profile": measure.profile,
        "status": item.status.value,
        "assessed": item.assessed,
        "title": item.label,
        "summary": item.summary,
        "value": measure.value,
        "unit": None if measure.unit is None else measure.unit.value,
        "threshold_warn": measure.warn,
        "threshold_critical": measure.critical,
        "complete": measure.complete,
        "why": measure.why,
        "what_to_do": item.advice,
        "history": [_point(point) for point in measure.history],
        "checked_at": checked_at.isoformat(),
    }


def checks_json(sensor: SensorResult | None, *, stale: bool) -> Json:
    """Every check with its measure. An empty list without the module."""
    checks = []
    if sensor is not None:
        checks = [
            check_json(item, item.measure, sensor.checked_at)
            for item in sensor.items
            if item.measure is not None
        ]
    return {
        "checked_at": None if sensor is None else sensor.checked_at.isoformat(),
        "stale": stale,
        # The state of the module itself: a failed reading gives no check, but says so here.
        "status": None if sensor is None else sensor.status.value,
        "assessed": None if sensor is None else sensor.assessed,
        "summary": None if sensor is None else sensor.summary,
        "checks": checks,
    }
