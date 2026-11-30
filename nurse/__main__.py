"""Starts NURSE: `python -m nurse --config <file>`."""

import argparse
import logging
import os
import signal
import threading
from collections.abc import Sequence
from pathlib import Path
from types import FrameType

from nurse.docker import Docker
from nurse.execution import Execution
from nurse.hermes import HermesReader
from nurse.proof import HermesProof
from nurse.reception import Reception
from nurse.records import StateError, lock_instance, remove_temporary_files
from nurse.runner import Runner
from nurse.settings import Settings, SettingsError, load_catalogue, load_settings

_LOG = logging.getLogger("nurse")
_CANNOT_START = 2
_INTERVAL_SECONDS = 1.0


def _runner(settings: Settings) -> Runner | None:
    """Nothing that could call Docker is built while no action may run."""
    if not settings.manual_actions:
        _LOG.warning("NURSE checks requests but runs no action: manual_actions is false")
        return None
    _LOG.warning("manual actions are enabled")
    proof = HermesProof(settings.data_dir)
    docker = Docker(settings.proxy_url, settings.container)
    return Runner(proof, Execution(docker, proof))


def watch(reception: Reception, stop: threading.Event) -> None:
    failing = False
    while not stop.is_set():
        try:
            reception.run_once(stop.is_set)
            failing = False
        except Exception as error:  # noqa: BLE001 - Python would print the message
            if not failing:  # said once, not every second
                _LOG.error("the requests cannot be handled: %s", type(error).__name__)
            failing = True
        stop.wait(_INTERVAL_SECONDS)
    try:
        reception.collect()  # an action that just ended keeps its real result
    except Exception as error:  # noqa: BLE001 - Python would print the message
        _LOG.error("the end of an action cannot be written: %s", type(error).__name__)


def main(arguments: Sequence[str] | None = None, stop: threading.Event | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nurse", description="Runs checked actions.")
    parser.add_argument("--config", required=True, type=Path, help="the settings file")
    options = parser.parse_args(arguments)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = load_settings(options.config)
        actions = load_catalogue(settings.actions_file)
    except SettingsError as error:
        _LOG.error("NURSE cannot start: %s", error)
        return _CANNOT_START
    try:
        lock = lock_instance(settings.log_dir)
    except OSError:
        _LOG.error("NURSE cannot start: its private folder cannot be locked (already running?)")
        return _CANNOT_START
    stopping = stop or threading.Event()

    def handle(_signal: int, _frame: FrameType | None) -> None:
        stopping.set()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, handle)
        signal.signal(signal.SIGTERM, handle)
    try:
        try:
            for folder in (settings.log_dir, settings.results_dir):
                remove_temporary_files(folder)
        except OSError as error:
            # The message could hold a path of the installation.
            _LOG.error("NURSE cannot start: %s while cleaning its folders", type(error).__name__)
            return _CANNOT_START
        reader = HermesReader(settings.data_dir)
        reception = Reception(settings, actions, check_hermes=reader, runner=_runner(settings))
        try:
            reception.recover()
        except StateError:
            _LOG.error("NURSE cannot start: its state cannot be read")
            return _CANNOT_START
        except OSError as error:
            # The message could hold a path of the installation.
            _LOG.error("NURSE cannot start: %s while preparing its state", type(error).__name__)
            return _CANNOT_START
        watch(reception, stopping)
    finally:
        os.close(lock)
    _LOG.info("NURSE stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
