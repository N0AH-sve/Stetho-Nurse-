"""Measures of the known weaknesses. Only sizes, numbers, owners and names leave this module.

Nothing is opened for writing. Files are measured with `lstat`, never read, except the two
system files of `/proc`, which are read with a size limit.
"""

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from stetho.anomalies import Anomaly, AnomalyCode, UnreadableReason

MODULE = "weaknesses"
_MAX_PROC_BYTES = 1024 * 1024
_KIB = 1024
_MEMINFO_PARTS = 2  # the number and its unit
_MOUNT_PARTS = 3  # device, mount point and type at least
_OCTAL_DIGITS = 3
_OCTAL = frozenset("01234567")
# The databases of Hermes whose journal is measured, relative to the home of a profile.
DATABASES = ("state.db", "kanban.db", "cron/executions.db", "cron/deliveries.db")
JOBS_FILE = "cron/jobs.json"


@dataclass(frozen=True)
class Disk:
    free: int
    total: int


@dataclass(frozen=True)
class Memory:
    available: int
    total: int


@dataclass(frozen=True)
class Owner:
    file_uid: int
    folder_uid: int
    owner_can_read: bool


class UnreadableError(Exception):
    """A measure that could not be taken: the check reports `unknown`."""

    def __init__(self, anomaly: Anomaly | None = None) -> None:
        super().__init__()
        self.anomaly = anomaly


def _unreadable(source: str, error: OSError) -> UnreadableError:
    reason = (
        UnreadableReason.PERMISSION_DENIED
        if isinstance(error, PermissionError)
        else UnreadableReason.OTHER
    )
    return UnreadableError(
        Anomaly(code=AnomalyCode.SOURCE_UNREADABLE, module=MODULE, source=source, reason=reason)
    )


def read_disk(data_dir: Path) -> Disk:
    try:
        found = os.statvfs(data_dir)
    except OSError as error:
        raise _unreadable(".", error) from None
    return Disk(free=found.f_bavail * found.f_frsize, total=found.f_blocks * found.f_frsize)


def _read_proc(path: Path) -> str:
    """A system file, read with a limit. No anomaly: it is not a file of Hermes."""
    try:
        with path.open("rb") as stream:
            content = stream.read(_MAX_PROC_BYTES + 1)
    except OSError:
        raise UnreadableError from None
    if len(content) > _MAX_PROC_BYTES:
        raise UnreadableError
    try:
        return content.decode("ascii")
    except UnicodeDecodeError:
        raise UnreadableError from None


def read_memory(proc: Path) -> Memory:
    """`MemAvailable` and `MemTotal` of `/proc/meminfo`, in bytes. This is the memory of the
    server: a memory limit of the Hermes container is not seen."""
    values: dict[str, int] = {}
    for line in _read_proc(proc / "meminfo").splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if (
            name in ("MemAvailable", "MemTotal")
            and len(parts) == _MEMINFO_PARTS
            and parts[1] == "kB"
        ):
            if not parts[0].isdigit():
                raise UnreadableError
            values[name] = int(parts[0]) * _KIB
    if values.keys() != {"MemAvailable", "MemTotal"} or values["MemTotal"] <= 0:
        raise UnreadableError
    return Memory(available=values["MemAvailable"], total=values["MemTotal"])


def _unescape(field: str) -> str:
    """Spaces and a few other characters are written in octal in `/proc/mounts`."""
    out = []
    index = 0
    while index < len(field):
        code = field[index + 1 : index + 4]
        if field[index] == "\\" and len(code) == _OCTAL_DIGITS and set(code) <= _OCTAL:
            out.append(chr(int(code, 8)))
            index += 4
        else:
            out.append(field[index])
            index += 1
    return "".join(out)


def read_filesystem(proc: Path, data_dir: Path) -> str:
    """The type of the file system that holds the data folder: the longest mount point that
    contains it, after following links. When several mounts share that point, the last one
    listed is the one in effect. Read once more each time: a mount can change."""
    target = Path(os.path.realpath(data_dir))
    best: tuple[int, str] | None = None
    for line in _read_proc(proc / "mounts").splitlines():
        parts = line.split()
        if len(parts) < _MOUNT_PARTS:
            continue
        point = Path(_unescape(parts[1]))
        if (target == point or point in target.parents) and (
            best is None or len(point.parts) >= best[0]
        ):
            best = (len(point.parts), parts[2])
    if best is None:
        raise UnreadableError
    return best[1]


def file_size(data_dir: Path, source: str) -> int | None:
    """The size of a regular file, or None when it does not exist."""
    try:
        found = (data_dir / source).lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        raise _unreadable(source, error) from None
    if not stat.S_ISREG(found.st_mode):
        raise UnreadableError(
            Anomaly(
                code=AnomalyCode.SOURCE_UNREADABLE,
                module=MODULE,
                source=source,
                reason=UnreadableReason.OTHER,
            )
        )
    return found.st_size


def read_owner(data_dir: Path, prefix: str) -> Owner | None:
    """The owner of `cron/jobs.json` and of its folder, or None without the file."""
    source = f"{prefix}{JOBS_FILE}"
    try:
        found = (data_dir / source).lstat()
        folder = (data_dir / source).parent.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        raise _unreadable(source, error) from None
    if not stat.S_ISREG(found.st_mode):
        raise _unreadable(source, OSError())
    return Owner(
        file_uid=found.st_uid,
        folder_uid=folder.st_uid,
        owner_can_read=bool(found.st_mode & stat.S_IRUSR),
    )
