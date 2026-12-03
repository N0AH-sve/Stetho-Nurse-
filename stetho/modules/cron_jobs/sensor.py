"""The cron jobs sensor: one item for each job of each profile."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from stetho.anomalies import Anomaly
from stetho.config import Config
from stetho.databases import DATABASE_SHARE, Waits
from stetho.durations import duration_text
from stetho.i18n import Translator
from stetho.modules.cron_jobs.incidents import Incident
from stetho.modules.cron_jobs.reader import (
    JOBS_FILE,
    MODULE,
    Adapters,
    Job,
    JobsReading,
    Schedule,
    load_adapter,
    read_jobs,
)
from stetho.modules.cron_jobs.rules import Verdict, evaluate, load_rules
from stetho.modules.gateway.reader import (
    ROOT_PROFILE,
    ProfileReader,
    no_gateway_covers,
    runs_now,
)
from stetho.modules.gateway.reader import load_adapter as load_gateway_adapter
from stetho.modules.gateway.rules import load_rules as load_gateway_rules
from stetho.modules.scheduler.rules import load_rules as load_scheduler_rules
from stetho.patterns import ACTIONABLE_JOB_ID
from stetho.results import Detail, Item, SensorOutcome, SensorResult, Status, worst_status
from stetho.sources import Sleep


def _served_by(reading: JobsReading) -> tuple[str, ...]:
    return reading.gateway.served_profiles if reading.gateway else ()


@dataclass(frozen=True)
class _Card:
    """What the jobs of one profile add to the card."""

    items: tuple[Item, ...]
    assessed: bool = True  # False: its gateway is not running normally
    # A reason, other than its items, why something could not be checked.
    unknown_reason: str | None = None  # key under cron_jobs.summary
    advice: str | None = None  # key under cron_jobs.advice


class CronJobsSensor:
    """Remembers, until STETHO restarts, the profiles seen."""

    id = MODULE

    def __init__(self, config: Config, translator: Translator) -> None:
        self._config = config
        self._translator = translator
        self._adapters = Adapters(load_adapter(), load_gateway_adapter())
        self._rules = load_rules(config.modules.cron_jobs.overrides)  # may raise `RulesError`
        gateway_rules = load_gateway_rules(config.modules.gateway.overrides)
        self._late_after = gateway_rules.threshold("late_after_minutes")
        self._silent_after = load_scheduler_rules(config.modules.scheduler.overrides).silent_after
        self._profiles = ProfileReader(config.hermes, MODULE, _served_by, marker=JOBS_FILE)

    @property
    def title(self) -> str:
        return self._translator.text("cron_jobs.title")

    @property
    def group(self) -> str:
        return self._translator.text("cron_jobs.group")

    def read(self, now: datetime, sleep: Sleep) -> SensorOutcome:
        waits = Waits(sleep, self._config.probe.sensor_timeout_seconds * DATABASE_SHARE)
        found, global_anomalies = self._profiles.read(
            lambda profile: read_jobs(
                self._config.hermes.data_dir,
                profile,
                adapters=self._adapters,
                now=now,
                waits=waits,
            )
        )
        readings = [reading for _, reading in found]
        root = next((r for r in readings if r.profile == ROOT_PROFILE), None)
        several = len(readings) > 1
        cards: list[_Card] = []
        anomalies: list[Anomaly] = list(global_anomalies)
        for reading in readings:
            gateway, file_anomalies = reading.gateway, reading.file_anomalies
            # A profile that the main gateway serves has no state file: that gateway is its own.
            if (
                not reading.has_gateway_file
                and root is not None
                and reading.profile in _served_by(root)
            ):
                gateway, file_anomalies = root.gateway, root.file_anomalies
            if self._config.modules.gateway.enabled and no_gateway_covers(
                self._config.hermes,
                reading.profile,
                has_state_file=reading.has_gateway_file,
                served=() if root is None else _served_by(root),
            ):
                cards.append(self._uncovered(reading, several))
                anomalies.extend(reading.anomalies)
            elif runs_now(gateway, now, self._late_after):
                cards.append(self._card(reading, now, several))
                anomalies.extend(reading.anomalies)
            elif self._config.modules.gateway.enabled:
                cards.append(_Card(self._not_assessed(reading, several), False))
            else:
                # No gateway card says that something is wrong: this one must.
                usable = gateway is not None and gateway.heartbeat is not None
                advice = "check_data"
                if usable:
                    assert gateway is not None  # noqa: S101 - for the type checker
                    stopped = gateway.desired_state == "stopped"
                    advice = "deliberate_stop" if stopped else "check_gateway"
                reason = "gateway_down" if usable else "unusable_card"
                cards.append(_Card(self._not_assessed(reading, several), True, reason, advice))
                anomalies.extend((*file_anomalies, *reading.anomalies))
        distinct = tuple(dict.fromkeys(anomalies))
        return SensorOutcome(self._result(cards, global_anomalies, distinct, now), distinct)

    def _profile_label(self, profile: str) -> str:
        return self._config.hermes.profile_labels.get(profile, profile)

    def _label(self, reading: JobsReading, job: Job, several: bool) -> str:
        label = self._config.modules.cron_jobs.job_labels.get(job.id, job.id)
        return f"{self._profile_label(reading.profile)} · {label}" if several else label

    def _not_assessed(self, reading: JobsReading, several: bool) -> tuple[Item, ...]:
        text = self._translator.text("cron_jobs.summary.not_assessed")
        return tuple(
            Item(
                id=f"{reading.profile}/{job.id}",
                label=self._label(reading, job, several),
                status=Status.UNKNOWN,
                summary=text,
                assessed=False,
            )
            for job in reading.jobs
        )

    def _uncovered(self, reading: JobsReading, several: bool) -> _Card:
        """No card says why nothing may run these jobs: this one must."""
        text = self._translator.text
        items = tuple(
            Item(
                id=f"{reading.profile}/{job.id}",
                label=self._label(reading, job, several),
                status=Status.UNKNOWN,
                summary=text("cron_jobs.summary.no_gateway"),
                advice=text("cron_jobs.advice.check_profile"),
            )
            for job in reading.jobs
        )
        return _Card(items, True, "no_gateway", "check_profile")

    def _card(self, reading: JobsReading, now: datetime, several: bool) -> _Card:
        # Without a scheduler card, a late job is the only sign of a silent scheduler.
        silent = (
            self._config.modules.scheduler.enabled
            and reading.heartbeat is not None
            and now - reading.heartbeat > self._silent_after
        )
        items = tuple(self._item(reading, job, now, several, silent) for job in reading.jobs)
        if not reading.complete:
            return _Card(items, True, "unusable_card", "check_data")
        return _Card(items)

    def _item(
        self, reading: JobsReading, job: Job, now: datetime, several: bool, silent: bool
    ) -> Item:
        text = self._translator.text
        verdict = evaluate(job, self._rules, now, scheduler_silent=silent)
        advice = None if verdict.advice is None else text(f"cron_jobs.advice.{verdict.advice}")
        # An action names no profile: only the main one can be acted on. NURSE refuses a job
        # made outside Hermes as a target.
        usable = (
            reading.profile == ROOT_PROFILE
            and reading.actionable
            and ACTIONABLE_JOB_ID.fullmatch(job.id) is not None
        )
        actions = verdict.actions if usable else ()
        return Item(
            id=f"{reading.profile}/{job.id}",
            label=self._label(reading, job, several),
            status=verdict.status,
            summary=self._summary(job, verdict, now),
            advice=advice,
            details=(
                *self._details(job, now),
                *self._incident_details(reading.incidents.get(job.id), now),
            ),
            actions=actions,
            target=job.id if actions else None,
            quiet=self._hermes_alerted(reading, job, verdict),
            assessed=verdict.assessed,
        )

    def _hermes_alerted(self, reading: JobsReading, job: Job, verdict: Verdict) -> bool:
        """Hermes tells its operator of a failed job itself: STETHO must not say it twice."""
        incident = reading.incidents.get(job.id)
        failed = verdict.summary in ("failing", "failed", "not_delivered")
        return failed and incident is not None and incident.hermes_alerted

    def _summary(self, job: Job, verdict: Verdict, now: datetime) -> str:
        key = f"cron_jobs.summary.{verdict.summary}"
        values: dict[str, str | int] = {}
        if verdict.since is not None:
            values["age"] = duration_text(now - verdict.since, self._translator)
        if verdict.summary == "failing":
            values["count"] = job.failure_streak or 0
        return self._translator.text(key, **values)

    def _schedule_words(self, schedule: Schedule) -> str:
        text = self._translator.text
        if schedule.kind == "interval":
            return text("cron_jobs.value.schedule_interval", minutes=schedule.minutes or 0)
        if schedule.kind == "cron":
            expression = schedule.expression or ""
            return text("cron_jobs.value.schedule_cron", expression=expression)
        return text("cron_jobs.value.schedule_once")

    def _details(self, job: Job, now: datetime) -> tuple[Detail, ...]:
        text = self._translator.text
        values: list[tuple[str, str]] = [("identifier", job.id)]
        if job.schedule is not None:
            values.append(("schedule", self._schedule_words(job.schedule)))
        if job.last_run is not None:
            age = duration_text(now - job.last_run, self._translator)
            values.append(("last_run", text("cron_jobs.value.ago", age=age)))
        if job.enabled and job.next_run is not None and job.next_run > now:
            age = duration_text(job.next_run - now, self._translator)
            values.append(("next_run", text("cron_jobs.value.ahead", age=age)))
        if job.failure_streak:
            values.append(("failures", str(job.failure_streak)))
        if job.has_error_text:
            values.append(("error", text("cron_jobs.value.not_shown")))
        return tuple(
            Detail(label=text(f"cron_jobs.detail.{name}"), value=value) for name, value in values
        )

    def _incident_details(self, incident: Incident | None, now: datetime) -> tuple[Detail, ...]:
        if incident is None:
            return ()
        text = self._translator.text
        kind = text(f"cron_jobs.failure_type.{incident.failure_type or 'unrecognised'}")
        if incident.since is None:
            value = kind
        else:
            age = duration_text(now - incident.since, self._translator)
            value = text("cron_jobs.value.incident", type=kind, age=age)
        return (Detail(label=text("cron_jobs.detail.incident"), value=value),)

    def _result(
        self,
        cards: list[_Card],
        global_anomalies: tuple[Anomaly, ...],
        anomalies: tuple[Anomaly, ...],
        now: datetime,
    ) -> SensorResult:
        text = self._translator.text
        items = tuple(item for card in cards for item in card.items)
        reason = next((card for card in cards if card.unknown_reason), None)
        down = any(not card.assessed for card in cards)
        silent = any(
            not item.assessed
            for card in cards
            if card.assessed and not card.unknown_reason
            for item in card.items
        )
        unchecked = bool(global_anomalies) or reason is not None or not cards
        statuses = [item.status for item in items]
        if unchecked or down:
            statuses.append(Status.UNKNOWN)
        status = worst_status(statuses) or Status.INFO
        # Unknown only because something that it depends on is down: not a problem of its own.
        assessed = not (
            status is Status.UNKNOWN
            and not unchecked
            and not any(item.assessed and item.status is Status.UNKNOWN for item in items)
            and not anomalies
        )
        advice: str | None = None
        worst = next((item for item in items if item.status is status and item.assessed), None)
        if status is Status.INFO:
            summary = text("cron_jobs.summary.none_enabled" if items else "cron_jobs.summary.none")
        elif status is Status.OK:
            count = Counter(item.status for item in items)[Status.OK]
            summary = text("cron_jobs.summary.all_fine", count=count)
        elif worst is not None:
            summary = text("cron_jobs.summary.of_job", name=worst.label, summary=worst.summary)
            advice = worst.advice
        elif reason is not None:
            summary = text(f"cron_jobs.summary.{reason.unknown_reason}")
            # The same words as the gateway card for a stop that was meant.
            module = "gateway" if reason.advice == "deliberate_stop" else "cron_jobs"
            advice = text(f"{module}.advice.{reason.advice}")
        elif (down or silent) and not unchecked and anomalies:
            summary = text("cron_jobs.summary.partly_assessed")
            advice = text("cron_jobs.advice.check_data")
        elif (down or silent) and not unchecked:
            summary = text(f"cron_jobs.summary.{'not_assessed' if down else 'scheduler_silent'}")
        else:
            summary = text("cron_jobs.summary.unusable_card")
            advice = text("cron_jobs.advice.check_data")
        return SensorResult(
            id=MODULE,
            title=self.title,
            group=self.group,
            status=status,
            summary=summary,
            advice=advice if assessed else None,
            checked_at=now,
            items=items,
            anomalies=tuple(dict.fromkeys(item.code for item in anomalies)),
            assessed=assessed,
        )
