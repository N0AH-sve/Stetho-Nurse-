"""The scheduler sensor: the card of the one scheduler, or one item for each profile."""

from dataclasses import dataclass, replace
from datetime import datetime

from stetho.anomalies import Anomaly
from stetho.config import Config
from stetho.durations import duration_text
from stetho.i18n import Translator
from stetho.modules.gateway.reader import (
    ROOT_PROFILE,
    ProfileReader,
    load_adapter,
    no_gateway_covers,
    runs_now,
)
from stetho.modules.gateway.rules import load_rules as load_gateway_rules
from stetho.modules.scheduler.reader import HEARTBEAT, MODULE, SchedulerReading, read_scheduler
from stetho.modules.scheduler.rules import Verdict, evaluate, load_rules
from stetho.results import Detail, Item, SensorOutcome, SensorResult, Status, worst_status
from stetho.sources import Sleep


def _served_by(reading: SchedulerReading) -> tuple[str, ...]:
    return reading.gateway.served_profiles if reading.gateway else ()


@dataclass(frozen=True)
class _Diagnosis:
    profile: str
    status: Status
    summary: str
    advice: str | None = None
    details: tuple[Detail, ...] = ()
    actions: tuple[str, ...] = ()
    assessed: bool = True
    anomalies: tuple[Anomaly, ...] = ()


class SchedulerSensor:
    """Remembers, until STETHO restarts, the profiles seen."""

    id = MODULE

    def __init__(self, config: Config, translator: Translator) -> None:
        self._config = config
        self._translator = translator
        self._adapter = load_adapter()
        self._rules = load_rules(config.modules.scheduler.overrides)  # may raise `RulesError`
        gateway_rules = load_gateway_rules(config.modules.gateway.overrides)
        self._late_after = gateway_rules.threshold("late_after_minutes")
        self._profiles = ProfileReader(config.hermes, MODULE, _served_by, marker=HEARTBEAT)

    @property
    def title(self) -> str:
        return self._translator.text("scheduler.title")

    @property
    def group(self) -> str:
        return self._translator.text("scheduler.group")

    def read(self, now: datetime, sleep: Sleep) -> SensorOutcome:
        found, global_anomalies = self._profiles.read(
            lambda profile: read_scheduler(
                self._config.hermes.data_dir,
                profile,
                adapter=self._adapter,
                now=now,
                sleep=sleep,
            )
        )
        readings = [reading for _, reading in found]
        root = next((r for r in readings if r.profile == ROOT_PROFILE), None)
        served = () if root is None else _served_by(root)
        diagnoses = tuple(
            self._uncovered(r)
            if self._config.modules.gateway.enabled
            and no_gateway_covers(
                self._config.hermes,
                r.profile,
                has_state_file=r.has_gateway_file,
                served=served,
            )
            else self._diagnose(self._with_gateway(r, root), now)
            for r in readings
        )
        anomalies = (*global_anomalies, *(a for d in diagnoses for a in d.anomalies))
        return SensorOutcome(self._result(diagnoses, global_anomalies, anomalies, now), anomalies)

    def _with_gateway(
        self, reading: SchedulerReading, root: SchedulerReading | None
    ) -> SchedulerReading:
        """A profile that the main gateway serves has no state file: that gateway is its own."""
        if reading.has_gateway_file or root is None or reading.profile not in _served_by(root):
            return reading
        return replace(reading, gateway=root.gateway, file_anomalies=root.file_anomalies)

    def _diagnose(self, reading: SchedulerReading, now: datetime) -> _Diagnosis:
        text = self._translator.text
        gateway = reading.gateway
        if not runs_now(gateway, now, self._late_after):
            if self._config.modules.gateway.enabled:
                # The gateway card says why: the files may say anything.
                return _Diagnosis(
                    reading.profile,
                    Status.UNKNOWN,
                    text("scheduler.summary.not_assessed"),
                    assessed=False,
                )
            return self._unexplained(reading)
        verdict = evaluate(reading.heartbeat, reading.last_success, self._rules, now)
        return _Diagnosis(
            reading.profile,
            verdict.status,
            self._summary(verdict, now),
            None if verdict.advice is None else text(f"scheduler.advice.{verdict.advice}"),
            self._details(reading, now),
            self._actions(reading, verdict.repair),
            anomalies=reading.anomalies,
        )

    def _uncovered(self, reading: SchedulerReading) -> _Diagnosis:
        """No card says why nothing may run this profile: this one must."""
        text = self._translator.text
        return _Diagnosis(
            reading.profile,
            Status.UNKNOWN,
            text("scheduler.summary.no_gateway"),
            text("scheduler.advice.check_profile"),
            anomalies=reading.anomalies,
        )

    def _unexplained(self, reading: SchedulerReading) -> _Diagnosis:
        """Without the gateway card, this one must say that something is wrong."""
        text = self._translator.text
        gateway = reading.gateway
        if gateway is None or gateway.heartbeat is None:
            summary, advice = "unusable", "scheduler.advice.check_data"
        else:
            summary = "gateway_down"
            # The same words as the gateway card for a stop that was meant.
            stopped = gateway.desired_state == "stopped"
            advice = (
                "gateway.advice.deliberate_stop" if stopped else "scheduler.advice.check_gateway"
            )
        return _Diagnosis(
            reading.profile,
            Status.UNKNOWN,
            text(f"scheduler.summary.{summary}"),
            text(advice),
            anomalies=(*reading.file_anomalies, *reading.anomalies),
        )

    def _summary(self, verdict: Verdict, now: datetime) -> str:
        key = f"scheduler.summary.{verdict.summary}"
        if verdict.since is None:
            return self._translator.text(key)
        age = duration_text(now - verdict.since, self._translator)
        return self._translator.text(key, age=age)

    def _details(self, reading: SchedulerReading, now: datetime) -> tuple[Detail, ...]:
        text = self._translator.text
        details = []
        for name, date in (
            ("last_loop", reading.heartbeat),
            ("last_success", reading.last_success),
            ("last_error", reading.last_error),
        ):
            if date is None:
                continue
            age = duration_text(now - date, self._translator)
            value = "error_value" if name == "last_error" else "ago"
            details.append(
                Detail(
                    label=text(f"scheduler.detail.{name}"),
                    value=text(f"scheduler.value.{value}", age=age),
                )
            )
        return tuple(details)

    def _actions(self, reading: SchedulerReading, repair: str | None) -> tuple[str, ...]:
        gateway = reading.gateway
        # An action names no profile, and must not work against the operator.
        if (
            repair is None
            or reading.profile != ROOT_PROFILE
            or gateway is None
            or gateway.desired_state == "stopped"
            or gateway.desired_state_unrecognised
        ):
            return ()
        return (repair,)

    def _label(self, profile: str) -> str:
        return self._config.hermes.profile_labels.get(profile, profile)

    def _result(
        self,
        diagnoses: tuple[_Diagnosis, ...],
        global_anomalies: tuple[Anomaly, ...],
        anomalies: tuple[Anomaly, ...],
        now: datetime,
    ) -> SensorResult:
        text = self._translator.text
        statuses = [diagnosis.status for diagnosis in diagnoses]
        if global_anomalies or not diagnoses:
            statuses.append(Status.UNKNOWN)  # something could not be checked
        status = worst_status(statuses) or Status.UNKNOWN
        # Unknown only because gateways are down: not a problem of its own.
        assessed = not (
            status is Status.UNKNOWN
            and not global_anomalies
            and bool(diagnoses)
            and not anomalies
            and all(not d.assessed for d in diagnoses if d.status is Status.UNKNOWN)
        )
        worst = next((d for d in diagnoses if d.status is status and d.assessed), None)
        single = diagnoses[0] if len(diagnoses) == 1 and not global_anomalies else None
        items: tuple[Item, ...] = ()
        if single is None:
            items = tuple(
                Item(
                    id=d.profile,
                    label=self._label(d.profile),
                    status=d.status,
                    summary=d.summary,
                    advice=d.advice,
                    details=d.details,
                    actions=d.actions,
                    assessed=d.assessed,
                )
                for d in diagnoses
            )
        advice: str | None = None
        if single is not None:
            summary, advice = single.summary, single.advice
        elif status is Status.OK:
            summary = text("scheduler.summary.all_running", count=len(diagnoses))
        elif worst is not None:
            summary = text(
                "scheduler.summary.of_profile",
                name=self._label(worst.profile),
                summary=worst.summary,
            )
            advice = worst.advice
        elif not assessed:
            summary = text("scheduler.summary.not_assessed")
        elif anomalies and not global_anomalies and any(not d.assessed for d in diagnoses):
            # No assessed scheduler is unknown: the anomalies are not what hides the others.
            summary = text("scheduler.summary.partly_assessed")
            advice = text("scheduler.advice.check_data")
        else:
            summary = text("scheduler.summary.unusable")
            advice = text("scheduler.advice.check_data")
        return SensorResult(
            id=MODULE,
            title=self.title,
            group=self.group,
            status=status,
            summary=summary,
            advice=advice if assessed else None,
            checked_at=now,
            details=() if single is None else single.details,
            items=items,
            actions=() if single is None else single.actions,
            anomalies=tuple(dict.fromkeys(item.code for item in anomalies)),
            assessed=assessed,
        )
