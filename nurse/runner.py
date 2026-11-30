"""Runs one action at a time apart, so that requests are still received meanwhile.

The thread never touches the state of NURSE: it only keeps the result, for the one who writes it.
"""

import logging
import threading
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any, Protocol

from nurse.execution import Outcome
from nurse.proof import Before
from nurse.settings import Action

_LOG = logging.getLogger("nurse")

Result = dict[str, Any]  # a result, as in the API
# What was done is unknown.
_UNKNOWN = Outcome("unverified", anomaly="action_unverified", verified=False)


def timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Notes(Protocol):
    def note(self, action: Action, target: str | None) -> Before | None: ...


class Runs(Protocol):
    def run(self, action: Action, target: str | None, before: Before) -> Outcome: ...


def _in_thread(task: Callable[[], None]) -> None:
    # A daemon: NURSE can stop during an action, which is then answered at the next start.
    threading.Thread(target=task, daemon=True).start()


class Runner:
    def __init__(
        self,
        notes: Notes,
        execution: Runs,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        spawn: Callable[[Callable[[], None]], None] = _in_thread,
    ) -> None:
        self._notes = notes
        self._execution = execution
        self._clock = clock
        self._spawn = spawn
        self._running: str | None = None  # until its result is written
        self._result: Result | None = None

    @property
    def busy(self) -> bool:
        return self._running is not None

    def note(self, action: Action, target: str | None) -> Before | None:
        """What must be noted before an action. `None`: it must not run."""
        return self._notes.note(action, target)

    def start(
        self, rx_id: str, action: Action, target: str | None, before: Before, started_at: str
    ) -> None:
        """To call once, after the action is recorded as started."""
        if self.busy:
            raise RuntimeError("an action is already running")
        self._running = rx_id

        def end(outcome: Outcome) -> None:
            self._result = {
                "rx_id": rx_id,
                **asdict(outcome),
                "started_at": started_at,
                "finished_at": timestamp(self._clock()),
            }

        def task() -> None:
            outcome = _UNKNOWN
            try:
                outcome = self._execution.run(action, target, before)
            except Exception as error:  # noqa: BLE001 - NURSE must still answer
                # The message could hold anything.
                _LOG.error("action %s stopped on an error: %s", rx_id, type(error).__name__)
            finally:
                end(outcome)  # whatever happened: without a result, NURSE would stay busy

        try:
            self._spawn(task)
        except Exception as error:  # noqa: BLE001 - the start is recorded: it needs an answer
            # No thread could be started: nothing runs.
            _LOG.error("action %s could not be run: %s", rx_id, type(error).__name__)
            end(_UNKNOWN)

    def ended(self) -> Result | None:
        """The result of an action that ended and is not written yet."""
        return self._result

    def written(self) -> None:
        """To call once the result is written: another action may then start."""
        self._running = self._result = None
