"""Sizes of the folders of Hermes, measured in the background within a time budget.

Folders are listed and their entries measured with `lstat`: no file is opened, no link is
followed, and another file system mounted inside a folder is not entered.
"""

import os
import re
import stat
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from stetho.anomalies import Anomaly, AnomalyCode, UnreadableReason
from stetho.modules.weaknesses.reader import MODULE
from stetho.patterns import CRON_JOB_ID

# A file name of the logs that may be shown. Anything else stays hidden.
_SHOWN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# How late a measure may end before its results are stale, beyond the interval and the budget.
_STALE_MARGIN_SECONDS = 60


@dataclass(frozen=True)
class Folder:
    """What one folder holds. `complete` is False when the time budget ran out or a part of the
    folder could not be listed: `size` is then a lower bound."""

    size: int
    complete: bool
    # The direct sub-folder holding the most files, and how many (for the outputs of the jobs).
    busiest: str | None = None
    busiest_files: int = 0
    biggest_file: str | None = None  # the largest direct file (for the logs)


@dataclass(frozen=True)
class Target:
    """One folder to measure. `source` is relative to the data folder."""

    key: str
    source: str


# A measured folder, None when it does not exist, or the anomaly that stopped its measure.
type Measure = Folder | Anomaly | None


def _shown(name: str) -> str | None:
    return name if _SHOWN_NAME.fullmatch(name) else None


def _unreadable(source: str, error: OSError) -> Anomaly:
    reason = (
        UnreadableReason.PERMISSION_DENIED
        if isinstance(error, PermissionError)
        else UnreadableReason.OTHER
    )
    return Anomaly(code=AnomalyCode.SOURCE_UNREADABLE, module=MODULE, source=source, reason=reason)


class _Walk:
    """The entries below one folder, until a deadline."""

    def __init__(self, device: int, deadline: float, clock: Callable[[], float]) -> None:
        self.device = device
        self.deadline = deadline
        self.clock = clock
        self.size = 0
        self.complete = True
        self.counts: dict[str, int] = {}  # files below each direct sub-folder
        self.biggest: tuple[int, str | None] = (-1, None)  # largest direct file

    def folder(self, path: str, branch: str | None) -> list[tuple[str, str | None]]:
        """Measure the entries of one folder; give back its sub-folders to measure."""
        below: list[tuple[str, str | None]] = []
        with os.scandir(path) as entries:
            for entry in entries:
                if self.clock() > self.deadline:
                    self.complete = False
                    return []
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    self.complete = False
                    continue
                self.size += info.st_size
                if stat.S_ISDIR(info.st_mode):
                    if info.st_dev == self.device:
                        below.append((entry.path, branch or entry.name))
                elif branch is not None:
                    self.counts[branch] = self.counts.get(branch, 0) + 1
                elif stat.S_ISREG(info.st_mode) and info.st_size > self.biggest[0]:
                    self.biggest = (info.st_size, entry.name)
        return below


def measure_folder(
    data_dir: Path, source: str, deadline: float, clock: Callable[[], float] = time.monotonic
) -> Measure:
    """The size of a folder and of everything below it, without following links."""
    top = data_dir / source
    try:
        found = top.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        return _unreadable(source, error)
    if not stat.S_ISDIR(found.st_mode):
        return Anomaly(
            code=AnomalyCode.SOURCE_UNREADABLE,
            module=MODULE,
            source=source,
            reason=UnreadableReason.OTHER,
        )
    walk = _Walk(found.st_dev, deadline, clock)
    try:
        pending = walk.folder(str(top), None)
    except OSError as error:
        return _unreadable(source, error)
    while pending and walk.complete:
        path, branch = pending.pop()
        try:
            pending.extend(walk.folder(path, branch))
        except OSError:
            walk.complete = False
    if not walk.complete:
        pending.clear()
    busiest = max(walk.counts.items(), key=lambda item: item[1], default=(None, 0))
    job, files = busiest
    return Folder(
        size=walk.size,
        complete=walk.complete,
        busiest=job if job is not None and CRON_JOB_ID.fullmatch(job) else None,
        busiest_files=files,
        biggest_file=_shown(walk.biggest[1]) if walk.biggest[1] else None,
    )


def in_background(job: Callable[[], None]) -> None:
    threading.Thread(target=job, name="weaknesses-scan", daemon=True).start()


@dataclass(frozen=True)
class Scan:
    """The last measures. `stale` when none has ended for too long: a measure is blocked (a
    disk that stops answering) or could not start. The measures then say nothing current."""

    measures: Mapping[str, Measure]
    stale: bool


class FolderScanner:
    """Measures the folders at most once per interval, away from the readings of the sensor.

    A reading never waits for a measure: it takes the last results and starts a new measure
    when they are too old. Thread-safe.
    """

    def __init__(
        self,
        data_dir: Path,
        every: timedelta,
        budget_seconds: float,
        start: Callable[[Callable[[], None]], None] = in_background,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._data_dir = data_dir
        self._every = every
        self._budget = budget_seconds
        self._start = start
        self._clock = clock
        self._lock = threading.Lock()
        self._results: Mapping[str, Measure] = {}
        self._measured_at: datetime | None = None
        self._ended_at: float | None = None  # on the clock of the scanner
        self._running = False

    def results(self, targets: Sequence[Target], now: datetime) -> Scan:
        """The last measures, and a new measure started in the background when they are due."""
        with self._lock:
            due = (
                self._measured_at is None
                or now - self._measured_at >= self._every
                or now < self._measured_at  # the clock went back
                or {target.key for target in targets} != set(self._results)
            )
            start = due and not self._running
            if start:
                self._running = True
        if start:
            try:
                self._start(lambda: self._measure(tuple(targets)))
            except RuntimeError:  # no new thread: the measures grow stale, shown unknown
                with self._lock:
                    self._running = False
            else:
                with self._lock:
                    self._measured_at = now
        with self._lock:
            stale = self._ended_at is not None and (
                self._clock() - self._ended_at
                > self._every.total_seconds() + self._budget + _STALE_MARGIN_SECONDS
            )
            return Scan(dict(self._results), stale)

    def _measure(self, targets: tuple[Target, ...]) -> None:
        """Each target gets its share of the budget, plus what the previous ones left: a
        large folder cannot leave the others without time on every pass."""
        try:
            begin = self._clock()
            results = {}
            for index, target in enumerate(targets, start=1):
                deadline = begin + self._budget * index / len(targets)
                results[target.key] = measure_folder(
                    self._data_dir, target.source, deadline, self._clock
                )
            with self._lock:
                self._results = results
                self._ended_at = self._clock()
        finally:
            with self._lock:
                self._running = False
