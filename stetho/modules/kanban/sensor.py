"""The Kanban sensor: the number of tasks, and one item for each that needs attention."""

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime

from stetho.anomalies import Anomaly
from stetho.config import Config
from stetho.databases import DATABASE_SHARE, Waits
from stetho.durations import duration_text
from stetho.i18n import Translator
from stetho.modules.gateway.reader import ROOT_PROFILE, GatewayState, read_state_file, runs_now
from stetho.modules.gateway.reader import load_adapter as load_gateway_adapter
from stetho.modules.gateway.rules import load_rules as load_gateway_rules
from stetho.modules.kanban.reader import (
    DEFAULT_BOARD,
    MODULE,
    Board,
    Task,
    Wanted,
    default_is_active,
    discover_boards,
    load_adapter,
    read_board,
)
from stetho.modules.kanban.rules import Verdict, evaluate, load_rules
from stetho.results import Detail, Item, SensorOutcome, SensorResult, Status, worst_status
from stetho.sources import Sleep


@dataclass(frozen=True)
class _Judged:
    board: Board
    task: Task
    verdict: Verdict


class KanbanSensor:
    """Remembers, until STETHO restarts, the boards seen."""

    id = MODULE

    def __init__(self, config: Config, translator: Translator) -> None:
        self._config = config
        self._translator = translator
        self._adapter = load_adapter()
        self._gateway_adapter = load_gateway_adapter()
        self._rules = load_rules(config.modules.kanban.overrides)  # may raise `RulesError`
        gateway_rules = load_gateway_rules(config.modules.gateway.overrides)
        self._late_after = gateway_rules.threshold("late_after_minutes")
        self._seen: set[str] = set()

    @property
    def title(self) -> str:
        return self._translator.text("kanban.title")

    @property
    def group(self) -> str:
        return self._translator.text("kanban.group")

    def read(self, now: datetime, sleep: Sleep) -> SensorOutcome:
        # The boards are shared by all profiles: the main gateway is theirs.
        state = read_state_file(
            self._config.hermes.data_dir,
            ROOT_PROFILE,
            adapter=self._gateway_adapter,
            now=now,
            sleep=sleep,
        )
        if not runs_now(state.state, now, self._late_after):
            if self._config.modules.gateway.enabled:
                # The gateway card says why: the databases may say anything.
                return self._without_tasks(now, "not_assessed")
            anomalies = tuple(replace(item, module=MODULE) for item in state.anomalies)
            return self._unexplained(state.state, anomalies, now)
        return self._assess(now, sleep)

    def _boards(self) -> tuple[tuple[str, ...], tuple[Anomaly, ...]]:
        wanted = self._config.modules.kanban.boards
        if wanted != "all":
            return wanted, ()
        found, anomalies = discover_boards(self._config.hermes.data_dir)
        # A database that disappears must not do so unnoticed.
        self._seen.update(found)
        return (DEFAULT_BOARD, *sorted(self._seen)), anomalies

    def _assess(self, now: datetime, sleep: Sleep) -> SensorOutcome:
        data_dir = self._config.hermes.data_dir
        names, unlisted = self._boards()
        wanted = Wanted(self._adapter, self._rules.failing_streak)
        waits = Waits(sleep, self._config.probe.sensor_timeout_seconds * DATABASE_SHARE)
        boards = tuple(
            read_board(data_dir, name, wanted=wanted, now=now, waits=waits) for name in names
        )
        judged = tuple(
            _Judged(board, task, verdict)
            for board in boards
            for task in board.tasks
            if (verdict := evaluate(task, self._rules, now)) is not None
        )
        actionable = False
        # What hides no task: it only takes buttons away.
        unknown_active: tuple[Anomaly, ...] = ()
        if any(j.verdict.repair and j.board.name == DEFAULT_BOARD for j in judged):
            actionable, unknown_active = default_is_active(data_dir, sleep=sleep)
        several = len(boards) > 1
        items = tuple(self._item(j, now, several, actionable) for j in judged)
        anomalies = (
            *unlisted,
            *unknown_active,
            *(a for board in boards for a in board.anomalies),
        )
        result = self._result(boards, items, anomalies, now, all_listed=not unlisted)
        return SensorOutcome(result, anomalies)

    def _item(self, judged: _Judged, now: datetime, several: bool, actionable: bool) -> Item:
        text = self._translator.text
        board, task, verdict = judged.board, judged.task, judged.verdict
        values: dict[str, str | int] = {}
        if verdict.since is not None:
            values["age"] = duration_text(now - verdict.since, self._translator)
        if verdict.summary == "failing":
            values["count"] = task.failures or 0
        repairable = actionable and board.name == DEFAULT_BOARD and verdict.repair is not None
        actions = (verdict.repair,) if repairable and verdict.repair is not None else ()
        return Item(
            id=f"{board.name}/{task.id}",
            label=f"{board.name} · {task.id}" if several else task.id,
            status=verdict.status,
            summary=text(f"kanban.summary.{verdict.summary}", **values),
            advice=None if verdict.advice is None else text(f"kanban.advice.{verdict.advice}"),
            details=self._details(board, task, now),
            actions=actions,
            target=task.id if actions else None,
        )

    def _details(self, board: Board, task: Task, now: datetime) -> tuple[Detail, ...]:
        text = self._translator.text
        values = [("board", board.name), ("status", text(f"kanban.status.{task.status}"))]
        if task.assignee is not None:
            values.append(("assignee", task.assignee))
        for name, date in (("started", task.started), ("heartbeat", task.heartbeat)):
            if date is not None:
                age = duration_text(now - date, self._translator)
                values.append((name, text("kanban.value.ago", age=age)))
        if task.status == "blocked" and task.block_kind is not None:
            values.append(("block_kind", text(f"kanban.block_kind.{task.block_kind}")))
        if task.last_outcome is not None:
            values.append(("last_outcome", text(f"kanban.outcome.{task.last_outcome}")))
        if task.failures:
            values.append(("failures", str(task.failures)))
        return tuple(
            Detail(label=text(f"kanban.detail.{name}"), value=value) for name, value in values
        )

    def _card(self, status: Status, summary: str, now: datetime, **fields: object) -> SensorResult:
        return SensorResult(
            id=MODULE,
            title=self.title,
            group=self.group,
            status=status,
            summary=summary,
            checked_at=now,
            **fields,  # type: ignore[arg-type]
        )

    def _without_tasks(self, now: datetime, summary: str) -> SensorOutcome:
        text = self._translator.text(f"kanban.summary.{summary}")
        return SensorOutcome(self._card(Status.UNKNOWN, text, now, assessed=False), ())

    def _unexplained(
        self, gateway: GatewayState | None, anomalies: tuple[Anomaly, ...], now: datetime
    ) -> SensorOutcome:
        """Without the gateway card, this one must say that something is wrong."""
        text = self._translator.text
        if gateway is None or gateway.heartbeat is None:
            summary, advice = "unusable_card", "kanban.advice.check_data"
        else:
            summary = "gateway_down"
            # The same words as the gateway card for a stop that was meant.
            stopped = gateway.desired_state == "stopped"
            advice = "gateway.advice.deliberate_stop" if stopped else "kanban.advice.check_gateway"
        card = self._card(
            Status.UNKNOWN,
            text(f"kanban.summary.{summary}"),
            now,
            advice=text(advice),
            anomalies=tuple(dict.fromkeys(item.code for item in anomalies)),
        )
        return SensorOutcome(card, anomalies)

    def _result(
        self,
        boards: tuple[Board, ...],
        items: tuple[Item, ...],
        anomalies: tuple[Anomaly, ...],
        now: datetime,
        *,
        all_listed: bool,
    ) -> SensorResult:
        text = self._translator.text
        counts: Counter[str] = Counter()
        for board in boards:
            counts.update(dict(board.counts))
        total = counts.total()
        unchecked = not all_listed or not all(board.complete for board in boards)
        statuses = [item.status for item in items]
        if unchecked:
            statuses.append(Status.UNKNOWN)
        if any(board.unknown_status for board in boards):
            statuses.append(Status.WARN)
        status = worst_status(statuses) or (Status.OK if total else Status.INFO)
        worst = next((item for item in items if item.status is status), None)
        advice: str | None = None
        if worst is not None:
            summary = text("kanban.summary.of_task", name=worst.label, summary=worst.summary)
            advice = worst.advice
        elif status is Status.OK:
            summary = text("kanban.summary.fine", count=total)
        elif status is Status.INFO:
            summary = text("kanban.summary.none")
        elif status is Status.WARN:
            summary = text("kanban.summary.unknown_status")
            advice = text("kanban.advice.check_version")
        else:
            summary = text("kanban.summary.unusable_card")
            advice = text("kanban.advice.check_data")
        details = tuple(
            Detail(label=text(f"kanban.status.{name}"), value=str(counts[name]))
            for name in self._adapter.statuses
            if counts[name]
        )
        return self._card(
            status,
            summary,
            now,
            advice=advice,
            details=details,
            items=items,
            anomalies=tuple(dict.fromkeys(item.code for item in anomalies)),
        )
