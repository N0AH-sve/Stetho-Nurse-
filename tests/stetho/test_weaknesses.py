"""The known weaknesses: thresholds, measures and the card. /proc is a folder written here."""

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from stetho.anomalies import AnomalyCode
from stetho.config import Config, ConfigError, Language, parse_config
from stetho.i18n import load_translator
from stetho.modules.gateway.rules import RulesError
from stetho.modules.weaknesses import sensor as weaknesses_sensor
from stetho.modules.weaknesses.reader import Owner, UnreadableError, read_filesystem, read_memory
from stetho.modules.weaknesses.rules import (
    disk_status,
    load_rules,
    memory_status,
    size_status,
)
from stetho.modules.weaknesses.sensor import WeaknessesSensor
from stetho.results import SensorOutcome, Status
from stetho.sizes import size_text

ROOT = Path(__file__).parents[2]
RULES_FILE = ROOT / "stetho" / "modules" / "weaknesses" / "rules.yaml"
NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
MIB = 1024 * 1024
GIB = 1024 * MIB
RULES = load_rules()
# The disk of the machine running the tests must not decide their result.
CALM_DISK = {
    "disk_warn_free_mib": 1,
    "disk_warn_used_percent": 100,
    "disk_warn_used_free_mib": 1,
    "disk_critical_free_mib": 1,
    "disk_critical_used_percent": 100,
    "disk_critical_used_free_mib": 1,
}


def config(data_dir: Path, **overrides: int) -> Config:
    document = yaml.safe_load((ROOT / "config" / "stetho.example.yaml").read_text("utf-8"))
    document["hermes"]["data_dir"] = str(data_dir)
    document["modules"]["weaknesses"]["overrides"] = CALM_DISK | overrides
    return parse_config(document)


def proc(tmp_path: Path, mount: str = "ext4", available_kib: int = 8_000_000) -> Path:
    folder = tmp_path / "proc"
    folder.mkdir(exist_ok=True)
    (folder / "meminfo").write_text(
        f"MemTotal:       16000000 kB\nMemFree:  100 kB\nMemAvailable:   {available_kib} kB\n"
    )
    (folder / "mounts").write_text(
        f"/dev/sda1 / ext4 rw 0 0\nserver:/x {tmp_path / 'hermes'} {mount} rw 0 0\n"
    )
    return folder


def home(tmp_path: Path) -> Path:
    data = tmp_path / "hermes"
    (data / "cron").mkdir(parents=True)
    (data / "state.db").write_bytes(b"x" * 1000)
    (data / "cron" / "jobs.json").write_text('{"jobs": []}')
    return data


def sized(path: Path, size: int) -> None:
    """A sparse file: it takes no room on the disk of the tests."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        stream.truncate(size)


def run(tmp_path: Path, data: Path | None = None, **overrides: int) -> SensorOutcome:
    data = data or home(tmp_path)
    sensor = WeaknessesSensor(
        config(data, **overrides), load_translator(Language.EN), proc=proc(tmp_path)
    )
    return sensor.read(NOW, lambda _: None)


def items(found: SensorOutcome) -> dict[str, tuple[Status, str]]:
    return {item.id: (item.status, item.summary) for item in found.result.items}


# --- Thresholds ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("free", "total", "status"),
    [
        (100 * GIB, 200 * GIB, Status.OK),
        (511 * MIB, GIB, Status.WARN),
        (255 * MIB, 200 * GIB, Status.CRITICAL),
        (3 * GIB, 20 * GIB, Status.WARN),  # 85 % used and less than 4 GiB left
        (900 * MIB, 20 * GIB, Status.CRITICAL),  # 95 % used and less than 1 GiB left
        (5 * GIB, 100 * GIB, Status.OK),  # 95 % used, but much left
        (0, 0, Status.CRITICAL),
    ],
)
def test_disk_thresholds_are_those_of_hermes(free: int, total: int, status: Status) -> None:
    assert disk_status(free, total, RULES) is status


@pytest.mark.parametrize(
    ("available", "total", "status"),
    [
        (8 * GIB, 16 * GIB, Status.OK),
        (127 * MIB, 200 * MIB, Status.WARN),
        (63 * MIB, 16 * GIB, Status.CRITICAL),
        (2 * GIB, 16 * GIB, Status.WARN),  # 12.5 %
        (700 * MIB, 16 * GIB, Status.CRITICAL),  # under 5 %
    ],
)
def test_memory_thresholds_are_those_of_hermes(available: int, total: int, status: Status) -> None:
    assert memory_status(available, total, RULES) is status


@pytest.mark.parametrize(
    ("name", "size", "status"),
    [
        ("state_db", GIB, Status.OK),
        ("state_db", GIB + 1, Status.WARN),
        ("state_db", 4 * GIB + 1, Status.CRITICAL),
        ("wal", 64 * MIB, Status.OK),
        ("wal", 64 * MIB + 1, Status.WARN),
        ("wal", 256 * MIB + 1, Status.CRITICAL),
    ],
)
def test_sizes_above_their_threshold_are_problems(name: str, size: int, status: Status) -> None:
    assert size_status(size, name, RULES) is status


def test_a_threshold_can_be_changed() -> None:
    assert load_rules({"state_db_warn_mib": 2048}).thresholds["state_db_warn_mib"] == 2048


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"made_up": 1}, "unknown threshold"),
        ({"memory_warn_percent": 101}, "at most 100"),
        ({"state_db_warn_mib": 5000}, "is above"),
        ({"memory_warn_mib": 10}, "is below"),
        ({"disk_warn_used_percent": 99}, "disk_warn_used_percent is above"),
        ({"disk_warn_used_free_mib": 512}, "disk_warn_used_free_mib is below"),
    ],
)
def test_wrong_thresholds_are_refused(overrides: dict[str, int], message: str) -> None:
    with pytest.raises(RulesError, match=message):
        load_rules(overrides)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("thresholds.wal_warn_mib", 0),
        ("thresholds.wal_warn_mib", True),
        ("network_filesystems", []),
        ("network_filesystems", ["NFS with spaces"]),
    ],
)
def test_invalid_rules_are_refused(tmp_path: Path, path: str, value: object) -> None:
    document: Any = yaml.safe_load(RULES_FILE.read_text("utf-8"))
    *parents, last = path.split(".")
    target = document
    for name in parents:
        target = target[name]
    target[last] = value
    (tmp_path / "rules.yaml").write_text(yaml.safe_dump(document))

    with pytest.raises(RulesError):
        load_rules(path=tmp_path / "rules.yaml")


def test_an_unknown_override_stops_stetho(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="overrides"):
        config(tmp_path, made_up=1)


# --- Measures -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "readable"),
    [
        ("MemTotal: 100 kB\nMemAvailable: 50 kB\n", True),
        ("MemTotal: 100 kB\n", False),
        ("MemTotal: 0 kB\nMemAvailable: 0 kB\n", False),
        ("MemTotal: x kB\nMemAvailable: 1 kB\n", False),
        ("", False),
    ],
)
def test_memory_is_read_from_meminfo(tmp_path: Path, content: str, readable: bool) -> None:
    (tmp_path / "meminfo").write_text(content)

    if readable:
        assert read_memory(tmp_path).available == 50 * 1024
    else:
        with pytest.raises(UnreadableError):
            read_memory(tmp_path)


def test_the_longest_mount_point_gives_the_file_system(tmp_path: Path) -> None:
    (tmp_path / "mounts").write_text(
        "a / ext4 rw 0 0\nb /srv nfs rw 0 0\nc /srv/my\\040data xfs rw 0 0\n"
    )

    assert read_filesystem(tmp_path, Path("/srv/my data/hermes")) == "xfs"
    assert read_filesystem(tmp_path, Path("/srv/other")) == "nfs"


def test_the_last_mount_on_a_point_is_the_one_in_effect(tmp_path: Path) -> None:
    (tmp_path / "mounts").write_text(
        "a / ext4 rw 0 0\nsystemd-1 /mnt/data autofs rw 0 0\nsrv:/x /mnt/data nfs4 rw 0 0\n"
    )

    assert read_filesystem(tmp_path, Path("/mnt/data/hermes")) == "nfs4"


def test_a_linked_data_folder_is_followed(tmp_path: Path) -> None:
    target = tmp_path / "remote"
    target.mkdir()
    (tmp_path / "link").symlink_to(target)
    (tmp_path / "mounts").write_text(f"a / ext4 rw 0 0\nsrv:/x {target.resolve()} nfs rw 0 0\n")

    assert read_filesystem(tmp_path, tmp_path / "link") == "nfs"


def test_a_strange_escape_in_the_mounts_is_kept_as_written(tmp_path: Path) -> None:
    (tmp_path / "mounts").write_text("a / ext4 rw 0 0\nb /srv\\989 nfs rw 0 0\n")

    assert read_filesystem(tmp_path, Path("/srv\\989/hermes")) == "nfs"


@pytest.mark.parametrize(
    ("size", "text"),
    [
        (0, "0 B"),
        (1023, "1023 B"),
        (1536, "1.5 KiB"),
        (10 * MIB, "10 MiB"),
        (6_656_000_000, "6.1 GiB"),
    ],
)
def test_sizes_are_short_texts(size: int, text: str) -> None:
    assert size_text(size, load_translator(Language.EN)) == text


def test_sizes_use_the_decimal_mark_of_the_language() -> None:
    assert size_text(1536, load_translator(Language.FR)) == "1,5 Kio"


# --- The card -----------------------------------------------------------------------------------


def test_a_healthy_installation_has_no_weakness(tmp_path: Path) -> None:
    found = run(tmp_path)

    assert found.result.status is Status.OK
    assert found.result.summary.startswith("No known weakness found")
    assert set(items(found)) == {
        "disk_pressure",
        "memory_pressure",
        "network_filesystem",
        "state_db_size/default",
        "wal_size/default/state.db",
        "jobs_file_owner/default",
    }
    assert found.anomalies == ()


def test_a_large_session_database_is_critical_for_its_profile(tmp_path: Path) -> None:
    data = home(tmp_path)
    sized(data / "profiles" / "other" / "state.db", 5 * GIB)

    found = run(tmp_path, data)

    assert items(found)["state_db_size/other"] == (Status.CRITICAL, "5.0 GiB")
    assert found.result.status is Status.CRITICAL
    assert found.result.summary == "Session database · other: 5.0 GiB"


def test_a_growing_journal_is_reported(tmp_path: Path) -> None:
    data = home(tmp_path)
    sized(data / "cron" / "executions.db-wal", 100 * MIB)

    assert items(run(tmp_path, data))["wal_size/default/cron/executions.db"][0] is Status.WARN


def test_a_database_without_journal_stays_followed(tmp_path: Path) -> None:
    data = home(tmp_path)
    sized(data / "kanban.db", MIB)

    found = items(run(tmp_path, data))

    assert found["wal_size/default/kanban.db"] == (Status.OK, "No journal")
    assert "wal_size/default/cron/executions.db" not in found


def test_a_network_file_system_is_critical(tmp_path: Path) -> None:
    data = home(tmp_path)
    sensor = WeaknessesSensor(
        config(data), load_translator(Language.EN), proc=proc(tmp_path, mount="nfs4")
    )

    found = sensor.read(NOW, lambda _: None)

    assert items(found)["network_filesystem"][0] is Status.CRITICAL


def test_low_memory_is_a_problem(tmp_path: Path) -> None:
    data = home(tmp_path)
    sensor = WeaknessesSensor(
        config(data), load_translator(Language.EN), proc=proc(tmp_path, available_kib=50_000)
    )

    assert items(sensor.read(NOW, lambda _: None))["memory_pressure"][0] is Status.CRITICAL


def test_memory_that_cannot_be_read_is_unknown(tmp_path: Path) -> None:
    data = home(tmp_path)
    folder = proc(tmp_path)
    (folder / "meminfo").unlink()
    sensor = WeaknessesSensor(config(data), load_translator(Language.EN), proc=folder)

    found = sensor.read(NOW, lambda _: None)

    assert items(found)["memory_pressure"] == (Status.UNKNOWN, "Cannot be measured")
    assert found.result.status is Status.UNKNOWN
    assert found.anomalies == ()  # not a file of Hermes


@pytest.mark.parametrize(
    ("owner", "status"),
    [
        (Owner(file_uid=0, folder_uid=1001, owner_can_read=True), Status.CRITICAL),
        (Owner(file_uid=1001, folder_uid=1001, owner_can_read=False), Status.CRITICAL),
        (Owner(file_uid=1001, folder_uid=1001, owner_can_read=True), Status.OK),
    ],
)
def test_the_owner_of_the_job_file_is_compared_to_its_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: Owner, status: Status
) -> None:
    monkeypatch.setattr(weaknesses_sensor, "read_owner", lambda *_: owner)

    assert items(run(tmp_path))["jobs_file_owner/default"][0] is status


def test_a_job_file_its_owner_cannot_read_is_critical(tmp_path: Path) -> None:
    data = home(tmp_path)
    (data / "cron" / "jobs.json").chmod(0o200)

    assert items(run(tmp_path, data))["jobs_file_owner/default"][0] is Status.CRITICAL


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_a_file_that_cannot_be_measured_is_unknown_with_an_anomaly(tmp_path: Path) -> None:
    data = home(tmp_path)
    (data / "cron").chmod(0o600)
    try:
        found = run(tmp_path, data)
    finally:
        (data / "cron").chmod(0o700)

    assert items(found)["jobs_file_owner/default"][0] is Status.UNKNOWN
    # Everything below the folder is reported, never read as missing.
    assert sorted((a.code, a.source) for a in found.anomalies) == [
        (AnomalyCode.SOURCE_UNREADABLE, "cron/deliveries.db-wal"),
        (AnomalyCode.SOURCE_UNREADABLE, "cron/executions.db-wal"),
        (AnomalyCode.SOURCE_UNREADABLE, "cron/jobs.json"),
    ]


def test_a_missing_data_folder_is_unknown(tmp_path: Path) -> None:
    found = run(tmp_path, tmp_path / "missing")

    assert items(found)["disk_pressure"][0] is Status.UNKNOWN
    assert found.result.status is Status.UNKNOWN


def test_nothing_is_offered(tmp_path: Path) -> None:
    data = home(tmp_path)
    sized(data / "state.db", 5 * GIB)

    found = run(tmp_path, data)

    assert found.result.actions == ()
    assert all(item.actions == () for item in found.result.items)
