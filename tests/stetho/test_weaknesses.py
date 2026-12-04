"""The known weaknesses: thresholds, measures and the card. /proc is a folder written here."""

import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from stetho.anomalies import AnomalyCode
from stetho.config import Config, ConfigError, Language, parse_config
from stetho.i18n import load_translator
from stetho.modules.gateway.reader import Starts, read_starts
from stetho.modules.gateway.rules import RulesError
from stetho.modules.weaknesses import sensor as weaknesses_sensor
from stetho.modules.weaknesses.reader import Owner, UnreadableError, read_filesystem, read_memory
from stetho.modules.weaknesses.rules import (
    disk_status,
    load_rules,
    memory_status,
    size_status,
)
from stetho.modules.weaknesses.scan import Folder, FolderScanner, Scan, Target, measure_folder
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
    state = data_dir.parent / "state"
    state.mkdir(exist_ok=True)
    document["paths"]["state_dir"] = str(state)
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
        config(data, **overrides), load_translator(Language.EN), proc=proc(tmp_path), start=now
    )
    return sensor.read(NOW, lambda _: None)


def now(job: Callable[[], None]) -> None:
    """Measure the folders during the reading, instead of in the background."""
    job()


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
        ("other_dirs", ["../outside"]),
        ("other_dirs", ["/absolute"]),
        ("other_dirs", [".hidden"]),
        ("other_dirs", ["plugin-data", "plugin-data"]),
        ("scan.every_minutes", 0),
        ("scan.time_budget_seconds", 301),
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
        (AnomalyCode.SOURCE_UNREADABLE, "cron/deliveries.db"),
        (AnomalyCode.SOURCE_UNREADABLE, "cron/deliveries.db-wal"),
        (AnomalyCode.SOURCE_UNREADABLE, "cron/executions.db-wal"),
        (AnomalyCode.SOURCE_UNREADABLE, "cron/jobs.json"),
        (AnomalyCode.SOURCE_UNREADABLE, "cron/output"),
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


# --- Folder sizes -------------------------------------------------------------------------------


def test_a_folder_is_measured_without_following_links(tmp_path: Path) -> None:
    folder = tmp_path / "data" / "cron" / "output"
    sized(folder / "job123" / "a.md", 100)
    sized(folder / "job123" / "b.md", 100)
    sized(folder / "other1" / "c.md", 50)
    sized(folder / "loose.txt", 30)
    outside = tmp_path / "outside"
    sized(outside / "huge", GIB)
    (folder / "link").symlink_to(outside)

    found = measure_folder(tmp_path / "data", "cron/output", deadline=float("inf"))

    assert isinstance(found, Folder)
    assert found.complete
    assert found.busiest == "job123"
    assert found.busiest_files == 2
    assert found.biggest_file == "loose.txt"
    assert 280 <= found.size < GIB  # files, plus the sizes of the folders themselves


def test_a_missing_folder_has_nothing_to_measure(tmp_path: Path) -> None:
    assert measure_folder(tmp_path, "logs", deadline=float("inf")) is None


def test_a_file_instead_of_a_folder_is_an_anomaly(tmp_path: Path) -> None:
    (tmp_path / "logs").write_text("x")

    found = measure_folder(tmp_path, "logs", deadline=float("inf"))

    assert not isinstance(found, Folder)
    assert found is not None
    assert found.code is AnomalyCode.SOURCE_UNREADABLE


def test_a_measure_out_of_time_is_incomplete(tmp_path: Path) -> None:
    for index in range(5):
        sized(tmp_path / "logs" / f"f{index}.log", 10)

    found = measure_folder(tmp_path, "logs", deadline=0.0, clock=lambda: 1.0)

    assert isinstance(found, Folder)
    assert not found.complete


def test_a_strange_name_is_never_shown(tmp_path: Path) -> None:
    sized(tmp_path / "logs" / "secret name with spaces.log", 10)
    sized(tmp_path / "cron" / "output" / "Not A Job" / "x", 10)

    logs = measure_folder(tmp_path, "logs", deadline=float("inf"))
    outputs = measure_folder(tmp_path, "cron/output", deadline=float("inf"))

    assert isinstance(logs, Folder)
    assert logs.biggest_file is None
    assert isinstance(outputs, Folder)
    assert outputs.busiest is None
    assert outputs.busiest_files == 1


def test_folders_are_measured_once_per_interval(tmp_path: Path) -> None:
    started: list[Callable[[], None]] = []
    scanner = FolderScanner(tmp_path, timedelta(minutes=30), 20, start=started.append)
    targets = [Target("logs_size/default", "logs")]

    assert scanner.results(targets, NOW).measures == {}
    assert scanner.results(targets, NOW).measures == {}
    assert len(started) == 1  # never two measures at once
    started[0]()
    assert scanner.results(targets, NOW + timedelta(minutes=29)).measures == {
        "logs_size/default": None
    }
    assert len(started) == 1
    scanner.results(targets, NOW + timedelta(minutes=30))
    assert len(started) == 2


def test_new_folders_are_measured_without_waiting(tmp_path: Path) -> None:
    started: list[Callable[[], None]] = []
    scanner = FolderScanner(tmp_path, timedelta(minutes=30), 20, start=started.append)
    scanner.results([Target("a", "a")], NOW)
    started[0]()

    scanner.results([Target("a", "a"), Target("b", "b")], NOW + timedelta(minutes=1))

    assert len(started) == 2


def test_folders_appear_after_their_first_measure(tmp_path: Path) -> None:
    data = home(tmp_path)
    sized(data / "logs" / "agent.log", 10)
    sensor = WeaknessesSensor(
        config(data), load_translator(Language.EN), proc=proc(tmp_path), start=lambda _: None
    )

    assert "logs_size/default" not in items(sensor.read(NOW, lambda _: None))


def test_a_job_that_keeps_too_many_outputs_is_reported(tmp_path: Path) -> None:
    data = home(tmp_path)
    for index in range(61):
        sized(data / "cron" / "output" / "abc123" / f"{index}.md", 10)

    found = items(run(tmp_path, data))

    assert found["cron_output_size/default"][0] is Status.WARN
    assert "job abc123 keeps 61 files" in found["cron_output_size/default"][1]


def test_a_large_session_folder_of_a_profile_is_critical(tmp_path: Path) -> None:
    data = home(tmp_path)
    sized(data / "profiles" / "other" / "state.db", 10)
    sized(data / "profiles" / "other" / "sessions" / "s.jsonl", 11 * GIB)

    found = items(run(tmp_path, data))

    assert found["sessions_dir_size/other"][0] is Status.CRITICAL


def test_a_large_skills_journal_is_a_warning(tmp_path: Path) -> None:
    data = home(tmp_path)
    (data / "skills" / ".curator_backups").mkdir(parents=True)
    sized(data / "skills" / ".curator_ledger.jsonl", 201 * MIB)

    status, summary = items(run(tmp_path, data))["skills_backups_size/default"]

    assert status is Status.WARN
    assert "journal 201 MiB" in summary


def test_large_logs_name_their_largest_file(tmp_path: Path) -> None:
    data = home(tmp_path)
    sized(data / "logs" / "strange.log", 600 * MIB)

    assert items(run(tmp_path, data))["logs_size/default"] == (
        Status.WARN,
        "600 MiB · largest file strange.log",
    )


def test_other_folders_come_from_the_rules(tmp_path: Path) -> None:
    data = home(tmp_path)
    sized(data / "browser-profile" / "cache", 3 * GIB)

    found = items(run(tmp_path, data))

    assert found["other_dirs_size/default/browser-profile"][0] is Status.WARN
    assert "other_dirs_size/default/plugin-data" not in found


@pytest.mark.parametrize(
    ("size", "status", "summary"),
    [
        (10, Status.UNKNOWN, "At least 10 B: measure cut short"),
        (3 * GIB, Status.WARN, "At least 3.0 GiB"),
    ],
)
def test_an_incomplete_measure_is_a_lower_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int, status: Status, summary: str
) -> None:
    data = home(tmp_path)
    (data / "sessions").mkdir()
    monkeypatch.setattr(
        FolderScanner,
        "results",
        lambda *_: Scan({"sessions_dir_size/default": Folder(size=size, complete=False)}, False),
    )

    assert items(run(tmp_path, data))["sessions_dir_size/default"] == (status, summary)


def test_an_unreadable_folder_is_unknown_with_an_anomaly(tmp_path: Path) -> None:
    data = home(tmp_path)
    (data / "logs").mkdir()
    (data / "logs").chmod(0)
    try:
        found = run(tmp_path, data)
    finally:
        (data / "logs").chmod(0o755)

    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    assert items(found)["logs_size/default"][0] is Status.UNKNOWN
    assert (AnomalyCode.SOURCE_UNREADABLE, "logs") in {
        (anomaly.code, anomaly.source) for anomaly in found.anomalies
    }


def test_a_skills_journal_alone_is_measured(tmp_path: Path) -> None:
    data = home(tmp_path)
    sized(data / "skills" / ".curator_ledger.jsonl", 650 * MIB)

    status, summary = items(run(tmp_path, data))["skills_backups_size/default"]

    assert status is Status.WARN
    assert "journal 650 MiB" in summary


def test_measures_that_stop_ending_become_stale(tmp_path: Path) -> None:
    clock = [0.0]
    started: list[Callable[[], None]] = []
    scanner = FolderScanner(
        tmp_path, timedelta(minutes=30), 20, start=started.append, clock=lambda: clock[0]
    )
    targets = [Target("a", "a")]
    scanner.results(targets, NOW)
    started[0]()
    clock[0] = 30 * 60 + 20 + 60
    assert not scanner.results(targets, NOW + timedelta(minutes=30)).stale
    # The second measure never ends: a disk that stops answering.
    clock[0] += 1

    assert scanner.results(targets, NOW + timedelta(minutes=31)).stale


def test_a_measure_that_cannot_start_is_tried_again(tmp_path: Path) -> None:
    calls: list[int] = []

    def refuse(_: Callable[[], None]) -> None:
        calls.append(1)
        raise RuntimeError

    scanner = FolderScanner(tmp_path, timedelta(minutes=30), 20, start=refuse)

    assert scanner.results([Target("a", "a")], NOW).measures == {}
    scanner.results([Target("a", "a")], NOW + timedelta(seconds=10))
    assert len(calls) == 2


def test_stale_folders_are_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = home(tmp_path)
    monkeypatch.setattr(
        FolderScanner, "results", lambda *_: Scan({"logs_size/default": None}, True)
    )

    status, summary = items(run(tmp_path, data))["logs_size/default"]

    assert status is Status.UNKNOWN
    assert summary.startswith("Not measured lately")


def test_each_folder_gets_its_share_of_the_budget(tmp_path: Path) -> None:
    for index in range(10):
        sized(tmp_path / "large" / f"f{index}", 10)
    sized(tmp_path / "small" / "f", 10)
    clock = [0.0]

    def tick() -> float:
        clock[0] += 3.0  # every entry seems to take 3 s
        return clock[0]

    scanner = FolderScanner(tmp_path, timedelta(minutes=30), 20, start=now, clock=tick)
    scanner.results([Target("large", "large"), Target("small", "small")], NOW)
    measures = scanner.results([Target("large", "large"), Target("small", "small")], NOW).measures

    large, small = measures["large"], measures["small"]
    assert isinstance(large, Folder)
    assert not large.complete
    # Without shares, the large folder would use the whole budget.
    assert isinstance(small, Folder)
    assert small.complete


# --- Gateway starts -----------------------------------------------------------------------------


def exit_log(data: Path, *lines: str) -> None:
    path = data / "logs" / "gateway-exit-diag.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines))


def start(minutes_ago: int) -> str:
    date = NOW - timedelta(minutes=minutes_ago)
    return json.dumps({"ts": date.isoformat(), "tag": "gateway.start"})


def test_starts_of_the_last_hour_are_counted(tmp_path: Path) -> None:
    exit_log(tmp_path, start(90), start(50), '{"tag": "gateway.exit_clean", "ts": "x"}', start(5))

    found = read_starts(
        tmp_path,
        "default",
        module="weaknesses",
        since=NOW - timedelta(hours=1),
        now=NOW,
        sleep=lambda _: None,
    )

    assert found == Starts(2, True, ())


def test_a_start_that_cannot_be_read_makes_a_lower_bound(tmp_path: Path) -> None:
    exit_log(tmp_path, start(5), '{"tag": "gateway.start", "ts": "yesterday"}', "{broken")

    found = read_starts(
        tmp_path,
        "default",
        module="weaknesses",
        since=NOW - timedelta(hours=1),
        now=NOW,
        sleep=lambda _: None,
    )

    assert found is not None
    assert (found.count, found.complete) == (1, False)
    assert {anomaly.code for anomaly in found.anomalies} == {
        AnomalyCode.PARSE_ERROR,
        AnomalyCode.SCHEMA_CHANGED,
    }


def test_an_old_broken_line_does_not_spoil_the_count(tmp_path: Path) -> None:
    # A line cut by a full disk, long ago, then older readable lines.
    exit_log(tmp_path, '{"ts": "2026-01-01T11:5{"ts": 1}', start(120), start(5))

    found = read_starts(
        tmp_path,
        "default",
        module="weaknesses",
        since=NOW - timedelta(hours=1),
        now=NOW,
        sleep=lambda _: None,
    )

    assert found == Starts(1, True, ())


def test_no_exit_log_means_no_start_to_count(tmp_path: Path) -> None:
    assert (
        read_starts(
            tmp_path, "default", module="weaknesses", since=NOW, now=NOW, sleep=lambda _: None
        )
        is None
    )


@pytest.mark.parametrize(
    ("starts", "status", "summary"),
    [
        (2, Status.OK, "2 starts in the last hour"),
        (3, Status.WARN, "3 starts in the last hour"),
        (6, Status.CRITICAL, "6 starts in the last hour"),
    ],
)
def test_a_gateway_that_starts_again_and_again_is_a_problem(
    tmp_path: Path, starts: int, status: Status, summary: str
) -> None:
    data = home(tmp_path)
    exit_log(data, *(start(minute) for minute in range(starts)))

    assert items(run(tmp_path, data))["restart_loop/default"] == (status, summary)


def test_few_starts_with_an_unreadable_line_are_unknown(tmp_path: Path) -> None:
    data = home(tmp_path)
    exit_log(data, start(5), "{broken")

    assert items(run(tmp_path, data))["restart_loop/default"][0] is Status.UNKNOWN


# --- Waiting deliveries -------------------------------------------------------------------------


def deliveries(data: Path, *rows: tuple[str, object]) -> None:
    path = data / "cron" / "deliveries.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "CREATE TABLE deliveries (execution_id TEXT PRIMARY KEY, job_json TEXT NOT NULL, "
            "content TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO deliveries VALUES (?, '{\"prompt\": \"secret\"}', 'secret', ?, ?)",
            [(str(index), status, created) for index, (status, created) in enumerate(rows)],
        )
        connection.commit()


def ago(minutes: int) -> str:
    return (NOW - timedelta(minutes=minutes)).isoformat()


@pytest.mark.parametrize(
    ("rows", "status"),
    [
        ([("pending", ago(40))] * 4 + [("pending", ago(5))] * 10, Status.OK),
        ([("pending", ago(40))] * 3 + [("delivering", ago(40))] * 2, Status.WARN),
        ([("delivered", ago(400))] * 30, Status.OK),
        ([("pending", ago(40))] * 20, Status.CRITICAL),
        ([("pending", ago(7 * 60))], Status.CRITICAL),
    ],
)
def test_deliveries_that_wait_too_long_are_a_problem(
    tmp_path: Path, rows: list[tuple[str, str]], status: Status
) -> None:
    data = home(tmp_path)
    deliveries(data, *rows)

    found, summary = items(run(tmp_path, data))["delivery_backlog/default"]

    assert found is status
    assert "secret" not in summary


def test_the_summary_says_how_long_the_oldest_waits(tmp_path: Path) -> None:
    data = home(tmp_path)
    deliveries(data, *[("pending", ago(90))] * 5)

    assert items(run(tmp_path, data))["delivery_backlog/default"] == (
        Status.WARN,
        "5 wait for more than 30 min, the oldest for 1 h",
    )


def test_a_date_that_cannot_be_read_is_an_anomaly(tmp_path: Path) -> None:
    data = home(tmp_path)
    deliveries(data, ("pending", "soon"))

    found = run(tmp_path, data)

    assert items(found)["delivery_backlog/default"][0] is Status.UNKNOWN
    assert (AnomalyCode.IMPLAUSIBLE_VALUE, "cron/deliveries.db") in {
        (anomaly.code, anomaly.source) for anomaly in found.anomalies
    }


def test_an_unreadable_exit_log_is_unknown(tmp_path: Path) -> None:
    data = home(tmp_path)
    exit_log(data, start(5))
    (data / "logs" / "gateway-exit-diag.log").chmod(0)
    try:
        found = run(tmp_path, data)
    finally:
        (data / "logs" / "gateway-exit-diag.log").chmod(0o644)

    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    assert items(found)["restart_loop/default"][0] is Status.UNKNOWN
    assert (AnomalyCode.SOURCE_UNREADABLE, "logs/gateway-exit-diag.log") in {
        (anomaly.code, anomaly.source) for anomaly in found.anomalies
    }


def test_many_starts_with_an_unreadable_line_are_a_lower_bound(tmp_path: Path) -> None:
    data = home(tmp_path)
    exit_log(data, *(start(minute) for minute in range(3)), "{broken")

    assert items(run(tmp_path, data))["restart_loop/default"] == (
        Status.WARN,
        "At least 3 starts in the last hour",
    )


def test_starts_of_another_profile_are_counted(tmp_path: Path) -> None:
    data = home(tmp_path)
    sized(data / "profiles" / "other" / "state.db", 10)
    exit_log(data / "profiles" / "other", *(start(minute) for minute in range(6)))

    assert items(run(tmp_path, data))["restart_loop/other"][0] is Status.CRITICAL


def test_too_many_waiting_deliveries_are_a_lower_bound(tmp_path: Path) -> None:
    data = home(tmp_path)
    deliveries(data, *[("pending", ago(40))] * 1001)

    status, summary = items(run(tmp_path, data))["delivery_backlog/default"]

    assert status is Status.CRITICAL
    assert summary.startswith("At least 1000 wait")


def test_exactly_the_most_deliveries_read_is_exact(tmp_path: Path) -> None:
    data = home(tmp_path)
    deliveries(data, *[("pending", ago(40))] * 1000)

    assert items(run(tmp_path, data))["delivery_backlog/default"][1].startswith("1000 wait")


def test_a_date_without_time_zone_cannot_be_read(tmp_path: Path) -> None:
    data = home(tmp_path)
    deliveries(data, ("pending", "2026-01-15T10:00:00"))

    assert items(run(tmp_path, data))["delivery_backlog/default"][0] is Status.UNKNOWN


def test_a_changed_delivery_table_is_an_anomaly(tmp_path: Path) -> None:
    data = home(tmp_path)
    with closing(sqlite3.connect(data / "cron" / "deliveries.db")) as connection:
        connection.execute("CREATE TABLE deliveries (execution_id TEXT)")
        connection.commit()

    found = run(tmp_path, data)

    assert items(found)["delivery_backlog/default"][0] is Status.UNKNOWN
    assert (AnomalyCode.SCHEMA_CHANGED, "cron/deliveries.db") in {
        (anomaly.code, anomaly.source) for anomaly in found.anomalies
    }


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"delivery_backlog_age_minutes": 10**12}, "too large"),
        ({"delivery_backlog_age_minutes": 360}, "reaches the critical age"),
    ],
)
def test_wrong_delivery_thresholds_are_refused(overrides: dict[str, int], message: str) -> None:
    with pytest.raises(RulesError, match=message):
        load_rules(overrides)


def test_without_a_delivery_queue_there_is_nothing_to_check(tmp_path: Path) -> None:
    assert "delivery_backlog/default" not in items(run(tmp_path))


# --- Measures and history -----------------------------------------------------------------------


def test_each_item_gives_its_measure_and_keeps_its_history(tmp_path: Path) -> None:
    data = home(tmp_path)
    sensor = WeaknessesSensor(
        config(data), load_translator(Language.EN), proc=proc(tmp_path), start=now
    )
    sensor.read(NOW, lambda _: None)
    sized(data / "state.db", 2000)

    found = sensor.read(NOW + timedelta(hours=1), lambda _: None)

    item = next(item for item in found.result.items if item.id == "state_db_size/default")
    assert item.measure is not None
    assert (item.measure.check, item.measure.profile, item.measure.value) == (
        "state_db_size",
        "default",
        2000,
    )
    assert (item.measure.warn, item.measure.critical) == (GIB, 4 * GIB)
    assert [point.value for point in item.measure.history] == [1000, 2000]
    assert item.measure.why.startswith("The session database grows")


def test_only_complete_sizes_enter_the_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = home(tmp_path)
    monkeypatch.setattr(
        FolderScanner,
        "results",
        lambda *_: Scan({"sessions_dir_size/default": Folder(size=10, complete=False)}, False),
    )

    found = run(tmp_path, data)

    item = next(item for item in found.result.items if item.id == "sessions_dir_size/default")
    assert item.measure is not None
    assert item.measure.complete is False
    assert item.measure.history == ()


def test_checks_without_a_number_still_say_why(tmp_path: Path) -> None:
    found = run(tmp_path)

    item = next(item for item in found.result.items if item.id == "network_filesystem")
    assert item.measure is not None
    assert (item.measure.value, item.measure.unit, item.measure.profile) == (None, None, None)
    assert item.measure.why


def test_checks_with_a_second_rule_give_no_single_threshold(tmp_path: Path) -> None:
    data = home(tmp_path)
    sized(data / "cron" / "output" / "abc123" / "a.md", 10)
    sized(data / "skills" / ".curator_ledger.jsonl", 10)

    found = {item.id: item.measure for item in run(tmp_path, data).result.items}

    for name in ("cron_output_size/default", "skills_backups_size/default"):
        figure = found[name]
        assert figure is not None
        assert (figure.warn, figure.critical) == (None, None)
