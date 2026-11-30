"""Runs one action through Docker and tells how it ended.

Nothing is a success without the exit code, the expected verdict and the proof of the effect.
Of what a command writes, only a known verdict is kept, rebuilt here: any other text may hold
a job name that comes from a prompt.
"""

import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

from nurse.docker import DockerError, ExecState, Failure, Output
from nurse.proof import Before
from nurse.settings import TARGET_MARK, Action

_INSPECT_SECONDS = 10.0  # apart from the delay of the action, which may be over
_UNKNOWN = 404  # Docker does not know the command: its container may be gone
_POLL_SECONDS = 2.0
_COLOURS = re.compile(r"\x1b\[[0-9;]*m")
# A call that Docker or the proxy refused before passing it on: nothing happened.
_NOTHING_RAN = {Failure.UNREACHABLE: "docker_unreachable", Failure.DENIED: "proxy_denied"}


@dataclass(frozen=True)
class Outcome:
    """The part of a result that says how an action ended."""

    status: str
    refusal_reason: str | None = None
    exit_code: int | None = None
    output_excerpt: str | None = None
    anomaly: str | None = None
    verified: bool | None = None


@dataclass(frozen=True)
class _Run:
    """One run of an action. `since` is when it started, on the clock of NURSE."""

    action: Action
    target: str | None
    before: Before
    since: datetime


@dataclass(frozen=True)
class _Verdict:
    """A last line that Hermes is known to write. `pattern` may hold the target."""

    pattern: str
    kept: str  # what the result shows instead of the line
    meaning: str  # `success`, `failure` or `handed_over`


# For each verification, read from the last line of the standard output.
_VERDICTS = {
    "job_ran": (
        _Verdict(r"Ran now: succeeded\.", "Ran now: succeeded.", "success"),
        _Verdict(r"Ran now: failed\.", "Ran now: failed.", "failure"),
        _Verdict(
            r"Job is paused/disabled; resume it before running\.",
            "Job is paused/disabled; resume it before running.",
            "failure",
        ),
        _Verdict(
            r"Job is already being fired by the scheduler; not run again\.",
            "Job is already being fired by the scheduler; not run again.",
            "failure",
        ),
        _Verdict(
            r"It will run on the next scheduler tick\.",
            "It will run on the next scheduler tick.",
            "handed_over",
        ),
    ),
    # The line holds the name of the job: it is left out.
    "job_paused": (_Verdict(r"Paused job: .*\({target}\)", "Paused job: ({target})", "success"),),
    "task_reclaimed": (_Verdict(r"Reclaimed {target}", "Reclaimed {target}", "success"),),
}


class DockerCalls(Protocol):
    def create_exec(self, argv: Sequence[str], user: str, seconds: float) -> str: ...
    def run_exec(self, exec_id: str, seconds: float) -> Output: ...
    def inspect_exec(self, exec_id: str, seconds: float) -> ExecState: ...
    def restart_container(self, seconds: float) -> None: ...


class Proof(Protocol):
    def shows(
        self, action: Action, target: str | None, before: Before, since: datetime, now: datetime
    ) -> bool: ...


def _read_verdict(action: Action, target: str | None, stdout: bytes) -> _Verdict | None:
    """Only the last line counts: a job name may hold a line that looks like a verdict."""
    lines = _COLOURS.sub("", stdout.decode("utf-8", errors="replace")).split("\n")
    last = next((line.strip() for line in reversed(lines) if line.strip()), "")
    escaped = re.escape(target or "")
    for verdict in _VERDICTS.get(action.verify, ()):
        if re.fullmatch(verdict.pattern.replace("{target}", escaped), last):
            kept = verdict.kept.replace("{target}", target or "")
            return _Verdict(verdict.pattern, kept, verdict.meaning)
    return None


def _refused(reason: str) -> Outcome:
    anomaly = reason if reason == "proxy_denied" else None
    return Outcome("refused", refusal_reason=reason, anomaly=anomaly)


def _timed_out(exit_code: int | None = None) -> Outcome:
    return Outcome("timeout", exit_code=exit_code, anomaly="action_timeout")


def _unverified(exit_code: int | None = None, excerpt: str | None = None) -> Outcome:
    return Outcome(
        "unverified",
        exit_code=exit_code,
        output_excerpt=excerpt,
        anomaly="action_unverified",
        verified=False,
    )


def _without_exit_code(state: ExecState | Failure) -> Outcome:
    """How a command that was sent ended cannot be told from its state, or the lack of it."""
    if state is Failure.DENIED:
        # The command may have run, so not a refusal: but the proxy must be checked.
        return replace(_unverified(), anomaly="proxy_denied")
    if isinstance(state, ExecState) and state.running:
        return _timed_out()  # it goes on
    return _unverified()


class Execution:
    def __init__(
        self,
        docker: DockerCalls,
        proof: Proof,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._docker = docker
        self._proof = proof
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep

    def run(self, action: Action, target: str | None, before: Before) -> Outcome:
        """Runs the action once, never twice.

        The caller has checked the request, noted `before` and recorded the action as started.
        """
        # The target becomes an argument of the command: never one that was not checked.
        allowed = (
            target is None
            if action.target is None
            else (target is not None and action.target.allows(target))
        )
        if not allowed:
            raise ValueError("the target does not fit the action")
        if action.argv is None:
            return self._restart(_Run(action, target, before, self._clock()))
        return self._command(action, target, before)

    def _restart(self, run: _Run) -> Outcome:
        try:
            self._docker.restart_container(run.action.timeout_seconds)
        except DockerError as error:
            if error.failure in _NOTHING_RAN:
                return _refused(_NOTHING_RAN[error.failure])
            # It may have restarted: never `done`.
            return _timed_out() if error.failure is Failure.TIMEOUT else _unverified()
        return self._prove(run, Outcome("done", verified=True))

    def _command(self, action: Action, target: str | None, before: Before) -> Outcome:
        argv = [str(target) if item == TARGET_MARK else item for item in action.argv or ()]
        deadline = self._monotonic() + action.timeout_seconds
        try:
            exec_id = self._docker.create_exec(argv, str(action.user), action.timeout_seconds)
        except DockerError as error:
            # Preparing a command runs nothing, whatever happened.
            return _refused(_NOTHING_RAN.get(error.failure, "docker_failed"))
        # Taken once the command is ready: an effect that came before is not its own.
        run = _Run(action, target, before, self._clock())
        try:
            output = self._docker.run_exec(exec_id, deadline - self._monotonic())
        except DockerError as error:
            if error.failure in _NOTHING_RAN:
                return _refused(_NOTHING_RAN[error.failure])
            if error.failure is Failure.TIMEOUT:
                return _timed_out()
            return self._lost(exec_id)
        if not output.complete:
            return self._lost(exec_id)
        return self._judge(run, exec_id, output, deadline)

    def _state(self, exec_id: str) -> ExecState | DockerError:
        """How Docker says the command is, or why it does not say."""
        try:
            return self._docker.inspect_exec(exec_id, _INSPECT_SECONDS)
        except DockerError as error:
            return error

    def _lost(self, exec_id: str) -> Outcome:
        """The answer was lost: the command may have run. Never `done`."""
        state = self._state(exec_id)
        if isinstance(state, DockerError):
            return _without_exit_code(state.failure)
        if state.running:
            return _without_exit_code(state)
        return _unverified(state.exit_code)

    def _ended_state(self, exec_id: str, deadline: float) -> ExecState | Failure:
        """The output ended: Docker may need a moment to say that the command did too.

        Once the command was seen running, a failed reading does not end the wait, unless
        reading again is useless: the proxy refuses it, or Docker no longer knows the command.
        """
        running = False
        while True:
            state = self._state(exec_id)
            if isinstance(state, ExecState):
                if not state.running:
                    return state
                running = True
            elif state.failure is Failure.DENIED or state.status == _UNKNOWN or not running:
                return state.failure
            left = deadline - self._monotonic()
            if left <= 0:
                return state if isinstance(state, ExecState) else state.failure
            self._sleep(min(_POLL_SECONDS, left))

    def _judge(self, run: _Run, exec_id: str, output: Output, deadline: float) -> Outcome:
        state = self._ended_state(exec_id, deadline)
        if isinstance(state, Failure) or state.running or state.exit_code is None:
            return _without_exit_code(state)
        code = state.exit_code
        verdict = _read_verdict(run.action, run.target, output.stdout)
        excerpt = None if verdict is None else verdict.kept
        if code != 0 or (verdict is not None and verdict.meaning == "failure"):
            return Outcome(
                "failed", exit_code=code, output_excerpt=excerpt, anomaly="action_failed"
            )
        if verdict is not None and verdict.meaning == "handed_over":
            return _unverified(code, excerpt)  # the job has not run yet
        if verdict is None and run.action.verify in _VERDICTS:
            return Outcome("unexpected", exit_code=code, anomaly="action_unexpected_output")
        done = Outcome("done", exit_code=code, output_excerpt=excerpt, verified=True)
        return self._prove(run, done)

    def _prove(self, run: _Run, done: Outcome) -> Outcome:
        """Waits for the effect. It is read only once the command or the restart has ended."""
        deadline = self._monotonic() + run.action.verify_timeout_seconds
        while not self._proof.shows(run.action, run.target, run.before, run.since, self._clock()):
            left = deadline - self._monotonic()
            if left <= 0:
                return _unverified(done.exit_code, done.output_excerpt)
            self._sleep(min(_POLL_SECONDS, left))
        return done
