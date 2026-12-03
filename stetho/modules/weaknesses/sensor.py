"""The known weaknesses sensor: one item per check, and per profile or database when needed."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from stetho.anomalies import Anomaly
from stetho.config import Config
from stetho.databases import DATABASE_SHARE, Waits
from stetho.durations import duration_text
from stetho.i18n import Translator
from stetho.modules.gateway.reader import ProfileReader, home_prefix, read_starts
from stetho.modules.weaknesses.deliveries import read_waiting
from stetho.modules.weaknesses.history import FILE_NAME, History
from stetho.modules.weaknesses.reader import (
    DATABASES,
    MODULE,
    UnreadableError,
    file_size,
    read_disk,
    read_filesystem,
    read_memory,
    read_owner,
)
from stetho.modules.weaknesses.rules import (
    Rules,
    disk_status,
    load_rules,
    memory_status,
    size_status,
)
from stetho.modules.weaknesses.scan import Folder, FolderScanner, Measure, Target, in_background
from stetho.results import Item, Point, SensorOutcome, SensorResult, Status, Unit, worst_status
from stetho.results import Measure as Figure
from stetho.sizes import size_text
from stetho.sources import Sleep

_PROC = Path("/proc")
_STATE_DB = "state.db"
_LEDGER = "skills/.curator_ledger.jsonl"
_BACKUPS = "skills/.curator_backups"
_RESTART_PERIOD = timedelta(hours=1)
# The checks whose sizes are kept for 7 days. Disk and memory change too fast to say much.
_HISTORY = frozenset(
    {
        "state_db_size",
        "wal_size",
        "cron_output_size",
        "skills_backups_size",
        "sessions_dir_size",
        "logs_size",
        "other_dirs_size",
    }
)
_GLOBAL = frozenset({"disk_pressure", "memory_pressure", "network_filesystem"})
# Folders with a second rule besides their size.
_COMPOUND = frozenset({"cron_output", "skills_backups"})
# The folders measured in each profile: check, folder, and the start of its thresholds.
_FOLDERS = (
    ("cron_output_size", "cron/output", "cron_output"),
    ("skills_backups_size", _BACKUPS, "skills_backups"),
    ("sessions_dir_size", "sessions", "sessions_dir"),
    ("logs_size", "logs", "logs"),
)


@dataclass(frozen=True)
class _Value:
    """The number behind a check, in its unit, and its single thresholds if it has some."""

    value: int
    unit: Unit
    warn: int | None = None
    critical: int | None = None
    complete: bool = True


# What a measure gives: its status, its sentence, what to do, and maybe its number.
# None: nothing to check.
type _Found = tuple[Status, str, str | None] | tuple[Status, str, str | None, _Value]


@dataclass(frozen=True)
class _Check:
    id: str
    label: str
    status: Status
    summary: str
    advice: str | None
    value: _Value | None = None


class WeaknessesSensor:
    """Measures that Hermes does not report itself. Nothing is written, nothing is offered."""

    id = MODULE

    def __init__(
        self,
        config: Config,
        translator: Translator,
        proc: Path = _PROC,
        start: Callable[[Callable[[], None]], None] = in_background,
    ) -> None:
        self._config = config
        self._translator = translator
        self._proc = proc
        self._rules: Rules = load_rules(config.modules.weaknesses.overrides)  # may raise
        self._profiles: ProfileReader[str] = ProfileReader(
            config.hermes, MODULE, lambda _: (), marker=_STATE_DB
        )
        self._history = History(config.paths.state_dir / FILE_NAME)
        self._scanner = FolderScanner(
            config.hermes.data_dir,
            self._rules.scan_every,
            self._rules.scan_budget_seconds,
            start=start,
        )

    @property
    def title(self) -> str:
        return self._translator.text("weaknesses.title")

    @property
    def group(self) -> str:
        return self._translator.text("weaknesses.group")

    def _text(self, key: str, **values: str | int) -> str:
        return self._translator.text(f"weaknesses.{key}", **values)

    def _size(self, size: int) -> str:
        return size_text(size, self._translator)

    def _profile(self, profile: str) -> str:
        return self._config.hermes.profile_labels.get(profile, profile)

    def read(self, now: datetime, sleep: Sleep) -> SensorOutcome:
        anomalies: list[Anomaly] = []
        checks: list[_Check] = []
        waits = Waits(sleep, self._config.probe.sensor_timeout_seconds * DATABASE_SHARE)

        def measure(name: str, label: str, take: Callable[[], _Found | None]) -> None:
            try:
                found = take()
            except UnreadableError as error:
                if error.anomaly is not None:
                    anomalies.append(error.anomaly)
                found = (
                    Status.UNKNOWN,
                    self._text("summary.unreadable"),
                    self._text("advice.check_access"),
                )
            if found is not None:
                status, summary, advice, *value = found
                checks.append(_Check(name, label, status, summary, advice, *value))

        data_dir = self._config.hermes.data_dir
        measure("disk_pressure", self._text("check.disk_pressure"), self._disk)
        measure("memory_pressure", self._text("check.memory_pressure"), self._memory)
        measure("network_filesystem", self._text("check.network_filesystem"), self._filesystem)
        profiles, global_anomalies = self._profiles.read(lambda profile: profile)
        anomalies.extend(global_anomalies)
        for profile, _ in profiles:
            prefix = home_prefix(profile)
            name = self._profile(profile)
            measure(
                f"state_db_size/{profile}",
                self._text("check.state_db_size", profile=name),
                partial(self._state_db, data_dir, prefix),
            )
            for database in DATABASES:
                measure(
                    f"wal_size/{profile}/{database}",
                    self._text("check.wal_size", profile=name, database=database),
                    partial(self._wal, data_dir, prefix, database),
                )
            measure(
                f"jobs_file_owner/{profile}",
                self._text("check.jobs_file_owner", profile=name),
                partial(self._owner, data_dir, prefix),
            )
        for profile, _ in profiles:
            name = self._profile(profile)
            measure(
                f"restart_loop/{profile}",
                self._text("check.restart_loop", profile=name),
                partial(self._restarts, profile, now, sleep, anomalies),
            )
            measure(
                f"delivery_backlog/{profile}",
                self._text("check.delivery_backlog", profile=name),
                partial(self._deliveries, profile, now, waits, anomalies),
            )
        folders = self._folders([profile for profile, _ in profiles])
        scan = self._scanner.results([target for target, _, _ in folders], now)
        for target, label, threshold in folders:
            if target.key not in scan.measures:
                continue  # not measured yet: it appears after the first measure
            if scan.stale:
                checks.append(
                    _Check(target.key, label, Status.UNKNOWN, self._text("summary.stale"), None)
                )
                continue
            found = scan.measures[target.key]
            if isinstance(found, Anomaly):
                anomalies.append(found)
            measure(target.key, label, partial(self._folder, found, threshold, target))
        sizes = {
            check.id: check.value.value
            for check in checks
            if check.id.split("/")[0] in _HISTORY
            and check.value is not None
            and check.value.complete
        }
        histories = self._history.record(sizes, now, (check.id for check in checks))
        result = self._result(checks, bool(global_anomalies), now, histories)
        return SensorOutcome(result, tuple(anomalies))

    def _folders(self, profiles: list[str]) -> list[tuple[Target, str, str]]:
        """Each folder to measure, its label and the start of its thresholds."""
        folders = []
        for profile in profiles:
            prefix = home_prefix(profile)
            name = self._profile(profile)
            for check, folder, threshold in _FOLDERS:
                folders.append(
                    (
                        Target(f"{check}/{profile}", f"{prefix}{folder}"),
                        self._text(f"check.{check}", profile=name),
                        threshold,
                    )
                )
            for folder in self._rules.other_dirs:
                folders.append(
                    (
                        Target(f"other_dirs_size/{profile}/{folder}", f"{prefix}{folder}"),
                        self._text("check.other_dirs_size", profile=name, folder=folder),
                        "other_dir",
                    )
                )
        return folders

    # --- One function per kind of check -------------------------------------------------------

    def _disk(self) -> _Found:
        disk = read_disk(self._config.hermes.data_dir)
        status = disk_status(disk.free, disk.total, self._rules)
        summary = self._text(
            "summary.disk", free=self._size(disk.free), total=self._size(disk.total)
        )
        advice = None if status is Status.OK else self._text("advice.disk")
        return status, summary, advice, _Value(disk.free, Unit.BYTES)

    def _memory(self) -> _Found:
        memory = read_memory(self._proc)
        status = memory_status(memory.available, memory.total, self._rules)
        summary = self._text(
            "summary.memory",
            available=self._size(memory.available),
            percent=memory.available * 100 // memory.total,
        )
        advice = None if status is Status.OK else self._text("advice.memory")
        return status, summary, advice, _Value(memory.available, Unit.BYTES)

    def _filesystem(self) -> _Found:
        kind = read_filesystem(self._proc, self._config.hermes.data_dir)
        network = kind in self._rules.network_filesystems
        status = Status.CRITICAL if network else Status.OK
        summary = self._text("summary.network" if network else "summary.local", kind=kind)
        advice = self._text("advice.network") if network else None
        return status, summary, advice

    def _state_db(self, data_dir: Path, prefix: str) -> _Found | None:
        size = file_size(data_dir, f"{prefix}{_STATE_DB}")
        if size is None:
            return None
        status = size_status(size, "state_db", self._rules)
        summary = self._text("summary.state_db", size=self._size(size))
        advice = None if status is Status.OK else self._text("advice.state_db")
        return status, summary, advice, self._sized(size, "state_db")

    def _wal(self, data_dir: Path, prefix: str, database: str) -> _Found | None:
        size = file_size(data_dir, f"{prefix}{database}-wal")
        if size is None:
            # No journal: nothing waits to be written back. The item stays while the database
            # exists, so that a journal emptied by Hermes ends its incident as resolved.
            if file_size(data_dir, f"{prefix}{database}") is None:
                return None
            return Status.OK, self._text("summary.no_wal"), None, self._sized(0, "wal")
        status = size_status(size, "wal", self._rules)
        summary = self._text("summary.wal", size=self._size(size))
        advice = None if status is Status.OK else self._text("advice.wal")
        return status, summary, advice, self._sized(size, "wal")

    def _owner(self, data_dir: Path, prefix: str) -> _Found | None:
        owner = read_owner(data_dir, prefix)
        if owner is None:
            return None
        if not owner.owner_can_read:
            status, summary = Status.CRITICAL, self._text("summary.owner_cannot_read")
        elif owner.file_uid != owner.folder_uid:
            status = Status.CRITICAL
            summary = self._text(
                "summary.owner_differs", owner=owner.file_uid, expected=owner.folder_uid
            )
        else:
            status, summary = Status.OK, self._text("summary.owner_same", owner=owner.file_uid)
        advice = None if status is Status.OK else self._text("advice.owner")
        return status, summary, advice

    def _restarts(
        self, profile: str, now: datetime, sleep: Sleep, anomalies: list[Anomaly]
    ) -> _Found | None:
        starts = read_starts(
            self._config.hermes.data_dir,
            profile,
            module=MODULE,
            since=now - _RESTART_PERIOD,
            now=now,
            sleep=sleep,
        )
        if starts is None:
            return None  # no exit log: the gateway never started there
        anomalies.extend(starts.anomalies)
        if starts.count is None:
            raise UnreadableError  # its anomaly is already counted
        count = starts.count
        value = _Value(
            count,
            Unit.COUNT,
            self._rules.thresholds["restart_loop_warn_starts"],
            self._rules.thresholds["restart_loop_critical_starts"],
            starts.complete,
        )
        status = Status.OK
        if count >= self._rules.thresholds["restart_loop_critical_starts"]:
            status = Status.CRITICAL
        elif count >= self._rules.thresholds["restart_loop_warn_starts"]:
            status = Status.WARN
        if not starts.complete:
            if status is Status.OK:
                return (
                    Status.UNKNOWN,
                    self._text("summary.starts_partial", count=count),
                    None,
                    value,
                )
            return (
                status,
                self._text("summary.starts_at_least", count=count),
                self._text("advice.restart_loop"),
                value,
            )
        text = self._text("summary.starts", count=count)
        advice = None if status is Status.OK else self._text("advice.restart_loop")
        return status, text, advice, value

    def _deliveries(
        self, profile: str, now: datetime, waits: Waits, anomalies: list[Anomaly]
    ) -> _Found | None:
        rules = self._rules.thresholds
        minutes = rules["delivery_backlog_age_minutes"]
        found = read_waiting(
            self._config.hermes.data_dir,
            home_prefix(profile),
            before=now - timedelta(minutes=minutes),
            now=now,
            waits=waits,
        )
        if found is None:
            return None  # Hermes creates the queue on first use
        if isinstance(found, Anomaly):
            raise UnreadableError(found)
        if found.anomaly is not None:
            anomalies.append(found.anomaly)
        status = Status.OK
        too_old = found.oldest is not None and now - found.oldest > timedelta(
            hours=rules["delivery_backlog_critical_hours"]
        )
        if found.count >= rules["delivery_backlog_critical_count"] or too_old:
            status = Status.CRITICAL
        elif found.count >= rules["delivery_backlog_warn_count"]:
            status = Status.WARN
        if found.count == 0 or found.oldest is None:
            text = self._text("summary.no_waiting", minutes=minutes)
        else:
            key = "summary.waiting" if found.complete else "summary.waiting_at_least"
            age = duration_text(now - found.oldest, self._translator)
            text = self._text(key, count=found.count, minutes=minutes, age=age)
        # No single pair of thresholds: the age of the oldest is critical too.
        value = _Value(found.count, Unit.COUNT, complete=found.complete)
        if not found.complete and status is Status.OK:
            return Status.UNKNOWN, self._text("summary.waiting_partial", text=text), None, value
        advice = None if status is Status.OK else self._text("advice.delivery_backlog")
        return status, text, advice, value

    def _folder(self, found: Measure, threshold: str, target: Target) -> _Found | None:
        ledger = None
        if threshold == "skills_backups":
            # The journal counts even without snapshots: it grows by itself.
            prefix = target.source.removesuffix(_BACKUPS)
            ledger = file_size(self._config.hermes.data_dir, f"{prefix}{_LEDGER}")
            if found is None and ledger is not None:
                found = Folder(size=0, complete=True)
        if found is None:
            return None  # no folder: nothing has grown
        if not isinstance(found, Folder):
            raise UnreadableError  # its anomaly is already counted
        size = found.size + (ledger or 0)
        status = size_status(size, threshold, self._rules)
        if (
            ledger is not None
            and status is Status.OK
            and ledger > self._rules.mib("skills_ledger_warn_mib")
        ):
            status = Status.WARN
        busy = threshold == "cron_output" and (
            found.busiest_files > self._rules.thresholds["cron_output_warn_files"]
        )
        if busy and status is Status.OK:
            status = Status.WARN
        text = self._size(size)
        if busy:
            key = "summary.busy_job" if found.busiest else "summary.busy_hidden_job"
            text = self._text(key, size=text, job=found.busiest or "", count=found.busiest_files)
        elif ledger is not None:
            text = self._text("summary.with_ledger", size=text, ledger=self._size(ledger))
        elif threshold == "logs" and status is not Status.OK and found.biggest_file:
            text = self._text("summary.biggest_file", size=text, file=found.biggest_file)
        value = self._sized(size, threshold, complete=found.complete)
        if threshold in _COMPOUND:
            # Files per job, or the journal, warn too: no single pair of thresholds.
            value = _Value(size, Unit.BYTES, complete=found.complete)
        if not found.complete:
            if status is Status.OK:
                # A lower bound under the thresholds says nothing.
                return Status.UNKNOWN, self._text("summary.partial", size=text), None, value
            text = self._text("summary.at_least", size=text)
        advice = None if status is Status.OK else self._text(f"advice.{threshold}")
        return status, text, advice, value

    def _sized(self, size: int, threshold: str, *, complete: bool = True) -> _Value:
        return _Value(
            size,
            Unit.BYTES,
            self._rules.mib(f"{threshold}_warn_mib"),
            self._rules.mib(f"{threshold}_critical_mib"),
            complete,
        )

    # --- The card ------------------------------------------------------------------------------

    def _figure(self, check: _Check, history: tuple[Point, ...]) -> Figure:
        kind, *parts = check.id.split("/")
        value = check.value
        return Figure(
            check=kind,
            profile=None if kind in _GLOBAL or not parts else parts[0],
            value=None if value is None else value.value,
            unit=None if value is None else value.unit,
            warn=None if value is None else value.warn,
            critical=None if value is None else value.critical,
            complete=True if value is None else value.complete,
            why=self._text(f"why.{kind}"),
            history=history,
        )

    def _result(
        self,
        checks: list[_Check],
        incomplete: bool,
        now: datetime,
        histories: Mapping[str, tuple[Point, ...]],
    ) -> SensorResult:
        statuses = [check.status for check in checks]
        if incomplete:
            statuses.append(Status.UNKNOWN)
        status = worst_status(statuses) or Status.UNKNOWN
        items = tuple(
            Item(
                id=check.id,
                label=check.label,
                status=check.status,
                summary=check.summary,
                advice=check.advice,
                measure=self._figure(check, histories.get(check.id, ())),
            )
            for check in checks
        )
        worst = next((check for check in checks if check.status is status), None)
        if status is Status.OK:
            summary, advice = self._text("summary.all_fine", count=len(checks)), None
        elif worst is None:
            summary = self._text("summary.incomplete")
            advice = self._text("advice.check_access")
        else:
            summary = self._text("summary.of_check", label=worst.label, summary=worst.summary)
            advice = worst.advice
        return SensorResult(
            id=MODULE,
            title=self.title,
            group=self.group,
            status=status,
            summary=summary,
            advice=advice,
            checked_at=now,
            items=items,
        )
