import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from nurse.docker import Docker, DockerError, ExecState, Failure, Output
from nurse.execution import _VERDICTS, Execution, Outcome
from nurse.proof import Before, HermesProof
from nurse.settings import VERIFICATIONS, Action, load_catalogue

ROOT = Path(__file__).parents[2]
COMMANDS = ROOT / "tests" / "fixtures" / "hermes-0.21" / "commands"
ACTIONS = load_catalogue(ROOT / "config" / "actions.example.toml")
START = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
EXEC = "a" * 64
JOB = "aaaaaaaaaaaa"
TASK = "t_00000002"
TARGETS = {
    "RESTART_GATEWAY": None,
    "RESTART_CONTAINER": None,
    "RERUN_JOB": JOB,
    "PAUSE_JOB": JOB,
    "UNBLOCK_KANBAN_TASK": TASK,
}
# For each command action, an output that Hermes writes on success.
SUCCESS = {
    "RESTART_GATEWAY": "gateway-restart-passed-on",
    "RERUN_JOB": "cron-run-succeeded",
    "PAUSE_JOB": "cron-pause-succeeded",
    "UNBLOCK_KANBAN_TASK": "kanban-reclaim-succeeded",
}


def output(stdout: str = "", stderr: str = "", complete: bool = True) -> Output:
    return Output(stdout.encode(), stderr.encode(), False, complete)


def fixture(name: str) -> tuple[Output, int]:
    document = json.loads((COMMANDS / f"{name}.json").read_text())
    stdout, stderr = (
        "".join(f"{line}\n" for line in document[key]) for key in ("stdout", "stderr")
    )
    return output(stdout, stderr), document["exit_code"]


class Clock:
    def __init__(self) -> None:
        self.seconds = 0.0
        self.pauses: list[float] = []

    def now(self) -> datetime:
        return START + timedelta(seconds=self.seconds)

    def monotonic(self) -> float:
        return self.seconds

    def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.seconds += seconds


class FakeDocker:
    def __init__(self, written: Output, state: ExecState | Failure) -> None:
        self.written: Output | Failure = written
        self.state = state
        self.failures: dict[str, Failure] = {}
        self.calls: list[tuple[object, ...]] = []
        self.clock: Clock | None = None
        self.lasts: dict[str, float] = {}  # how long a call takes
        self.later: list[ExecState] = []  # what the next readings of the state give

    def _call(self, *call: object) -> None:
        self.calls.append(call)
        if self.clock:
            self.clock.seconds += self.lasts.get(str(call[0]), 0)
        if failure := self.failures.get(str(call[0])):
            raise DockerError(failure)

    def create_exec(self, argv: Sequence[str], user: str, seconds: float) -> str:
        self._call("create", list(argv), user, seconds)
        return EXEC

    def run_exec(self, exec_id: str, seconds: float) -> Output:
        self._call("run", exec_id, seconds)
        assert isinstance(self.written, Output)
        return self.written

    def inspect_exec(self, exec_id: str, seconds: float) -> ExecState:
        self._call("inspect", exec_id, seconds)
        if isinstance(self.state, Failure):
            raise DockerError(self.state)
        state = self.state
        if self.later:
            self.state = self.later.pop(0)
        return state

    def restart_container(self, seconds: float) -> None:
        self._call("restart", seconds)

    def names(self) -> list[object]:
        return [call[0] for call in self.calls]


class FakeProof:
    """Shows the effect from the reading number `after`, never when it is `None`."""

    def __init__(self, after: int | None = 1) -> None:
        self.after = after
        self.readings: list[tuple[object, ...]] = []

    def shows(
        self, action: Action, target: str | None, before: Before, since: datetime, now: datetime
    ) -> bool:
        self.readings.append((action.code, target, before, since, now))
        return self.after is not None and len(self.readings) >= self.after


def execute(
    code: str,
    written: Output | None = None,
    state: ExecState | Failure | None = None,
    proof: FakeProof | None = None,
    failures: dict[str, Failure] | None = None,
) -> tuple[Outcome, FakeDocker, FakeProof, Clock]:
    default, exit_code = fixture(SUCCESS.get(code, "gateway-restart-passed-on"))
    docker = FakeDocker(written or default, state or ExecState(False, exit_code))
    docker.failures = failures or {}
    clock = Clock()
    proof = proof or FakeProof()
    execution = Execution(docker, proof, clock.now, clock.monotonic, clock.sleep)
    return execution.run(ACTIONS[code], TARGETS[code], ("noted",)), docker, proof, clock


def test_the_real_clients_fit() -> None:
    Execution(Docker("http://docker-proxy:2375", "hermes"), HermesProof(Path("/hermes")))


# --- Success ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "excerpt"),
    [
        ("RESTART_GATEWAY", None),
        ("RERUN_JOB", "Ran now: succeeded."),
        ("PAUSE_JOB", f"Paused job: ({JOB})"),
        ("UNBLOCK_KANBAN_TASK", f"Reclaimed {TASK}"),
    ],
)
def test_a_command_with_its_verdict_and_its_proof_is_done(code: str, excerpt: str | None) -> None:
    outcome, docker, proof, _ = execute(code)
    assert outcome == Outcome("done", exit_code=0, output_excerpt=excerpt, verified=True)
    assert docker.names() == ["create", "run", "inspect"]
    assert proof.readings == [(code, TARGETS[code], ("noted",), START, START)]


def test_the_command_of_the_catalogue_is_run_with_the_target_and_the_user() -> None:
    _, docker, _, _ = execute("UNBLOCK_KANBAN_TASK")
    argv = ["hermes", "kanban", "reclaim", TASK, "--reason", "NURSE: no heartbeat"]
    assert docker.calls[0] == ("create", argv, "hermes", 30)
    assert docker.calls[1] == ("run", EXEC, 30)


def test_the_delay_of_the_command_includes_its_preparation() -> None:
    written, _ = fixture("cron-pause-succeeded")
    docker = FakeDocker(written, ExecState(False, 0))
    clock = Clock()
    docker.clock, docker.lasts = clock, {"create": 12}
    execution = Execution(docker, FakeProof(), clock.now, clock.monotonic, clock.sleep)
    execution.run(ACTIONS["PAUSE_JOB"], JOB, ())
    assert docker.calls[1] == ("run", EXEC, 18)


@pytest.mark.parametrize(
    ("code", "lasts", "since"),
    [
        ("PAUSE_JOB", {"create": 12, "run": 7}, 12),
        ("RESTART_CONTAINER", {"restart": 40}, 0),
    ],
)
def test_the_effect_is_looked_for_since_just_before_the_run(
    code: str, lasts: dict[str, float], since: int
) -> None:
    written, _ = fixture(SUCCESS.get(code, "gateway-restart-passed-on"))
    docker = FakeDocker(written, ExecState(False, 0))
    clock, proof = Clock(), FakeProof()
    docker.clock, docker.lasts = clock, lasts
    execution = Execution(docker, proof, clock.now, clock.monotonic, clock.sleep)
    execution.run(ACTIONS[code], TARGETS[code], ())
    assert proof.readings[0][3] == START + timedelta(seconds=since)


def test_a_command_that_docker_ends_a_moment_later_is_done() -> None:
    written, _ = fixture("cron-pause-succeeded")
    docker = FakeDocker(written, ExecState(True, None))
    docker.later = [ExecState(True, None), ExecState(False, 0)]
    clock = Clock()
    execution = Execution(docker, FakeProof(), clock.now, clock.monotonic, clock.sleep)
    assert execution.run(ACTIONS["PAUSE_JOB"], JOB, ()).status == "done"
    assert docker.names() == ["create", "run", "inspect", "inspect", "inspect"]


def test_a_proxy_that_refuses_a_later_reading_of_the_state_is_named() -> None:
    class Refusing(FakeDocker):
        def inspect_exec(self, exec_id: str, seconds: float) -> ExecState:
            state = super().inspect_exec(exec_id, seconds)
            self.state = Failure.DENIED
            return state

    written, _ = fixture("cron-pause-succeeded")
    docker = Refusing(written, ExecState(True, None))
    clock = Clock()
    execution = Execution(docker, FakeProof(), clock.now, clock.monotonic, clock.sleep)
    outcome = execution.run(ACTIONS["PAUSE_JOB"], JOB, ())
    assert outcome == Outcome("unverified", anomaly="proxy_denied", verified=False)
    assert docker.names().count("inspect") == 2  # the refusal ends the wait at once
    assert clock.pauses == [2]


class FailingLater(FakeDocker):
    """Says that the command runs, then fails the next `count` readings of its state."""

    def __init__(self, failure: Failure, count: int) -> None:
        super().__init__(fixture("cron-pause-succeeded")[0], ExecState(True, None))
        self.failure, self.count, self.readings = failure, count, 0

    def inspect_exec(self, exec_id: str, seconds: float) -> ExecState:
        self._call("inspect", exec_id, seconds)
        self.readings += 1
        if self.readings == 1:
            return ExecState(True, None)
        if self.readings <= 1 + self.count:
            raise DockerError(self.failure)
        return ExecState(False, 0)


_PASSING = [item for item in Failure if item is not Failure.DENIED]


@pytest.mark.parametrize("failure", _PASSING)
def test_a_failed_reading_does_not_end_the_wait_for_a_running_command(failure: Failure) -> None:
    docker, clock = FailingLater(failure, 2), Clock()
    execution = Execution(docker, FakeProof(), clock.now, clock.monotonic, clock.sleep)
    assert execution.run(ACTIONS["PAUSE_JOB"], JOB, ()).status == "done"
    assert docker.names() == ["create", "run", *["inspect"] * 4]
    assert docker.names().count("run") == 1


@pytest.mark.parametrize("failure", _PASSING)
def test_readings_that_fail_until_the_delay_ends_leave_the_command_unverified(
    failure: Failure,
) -> None:
    docker, clock, proof = FailingLater(failure, 1000), Clock(), FakeProof()
    execution = Execution(docker, proof, clock.now, clock.monotonic, clock.sleep)
    outcome = execution.run(ACTIONS["PAUSE_JOB"], JOB, ())
    assert outcome == Outcome("unverified", anomaly="action_unverified", verified=False)
    assert sum(clock.pauses) == ACTIONS["PAUSE_JOB"].timeout_seconds
    assert not proof.readings


def test_a_command_that_docker_no_longer_knows_ends_the_wait() -> None:
    class Forgetting(FailingLater):
        def inspect_exec(self, exec_id: str, seconds: float) -> ExecState:
            try:
                return super().inspect_exec(exec_id, seconds)
            except DockerError:
                raise DockerError(Failure.STATUS, 404) from None

    docker, clock, proof = Forgetting(Failure.STATUS, 1000), Clock(), FakeProof()
    execution = Execution(docker, proof, clock.now, clock.monotonic, clock.sleep)
    outcome = execution.run(ACTIONS["PAUSE_JOB"], JOB, ())
    assert outcome == Outcome("unverified", anomaly="action_unverified", verified=False)
    assert docker.names().count("inspect") == 2
    assert clock.pauses == [2]
    assert not proof.readings


@pytest.mark.parametrize("failure", list(Failure))
def test_a_first_reading_that_fails_is_not_tried_again(failure: Failure) -> None:
    outcome, docker, _, clock = execute("PAUSE_JOB", state=failure)
    assert outcome.status == "unverified"
    assert docker.names().count("inspect") == 1
    assert not clock.pauses


def test_a_command_still_running_when_the_delay_ends_is_a_timeout() -> None:
    outcome, docker, proof, clock = execute("PAUSE_JOB", state=ExecState(True, None))
    assert outcome == Outcome("timeout", anomaly="action_timeout")
    assert sum(clock.pauses) == ACTIONS["PAUSE_JOB"].timeout_seconds
    assert docker.names().count("run") == 1
    assert not proof.readings


@pytest.mark.parametrize("complete", [True, False])
def test_the_state_is_read_with_its_own_delay(complete: bool) -> None:
    written, _ = fixture("cron-pause-succeeded")
    written = Output(written.stdout, written.stderr, False, complete)
    docker = FakeDocker(written, ExecState(False, 0))
    clock = Clock()
    docker.clock, docker.lasts = clock, {"run": 500}
    execution = Execution(docker, FakeProof(), clock.now, clock.monotonic, clock.sleep)
    execution.run(ACTIONS["PAUSE_JOB"], JOB, ())
    assert docker.calls[-1] == ("inspect", EXEC, 10)


def test_a_preparation_that_takes_the_whole_delay_leaves_none_to_run() -> None:
    docker = FakeDocker(output(), ExecState(False, 0))
    clock = Clock()
    docker.clock, docker.lasts = clock, {"create": 31}
    execution = Execution(docker, FakeProof(), clock.now, clock.monotonic, clock.sleep)
    execution.run(ACTIONS["PAUSE_JOB"], JOB, ())
    # The client sends nothing without time left: it then says that nothing happened.
    assert docker.calls[1] == ("run", EXEC, -1)


@pytest.mark.parametrize(
    ("code", "target"),
    [
        ("RERUN_JOB", None),
        ("RERUN_JOB", "--help"),
        ("UNBLOCK_KANBAN_TASK", JOB),
        ("RESTART_GATEWAY", JOB),
        ("RESTART_CONTAINER", JOB),
    ],
)
def test_nothing_is_sent_with_a_target_that_does_not_fit(code: str, target: str | None) -> None:
    docker = FakeDocker(output(), ExecState(False, 0))
    with pytest.raises(ValueError, match="target"):
        Execution(docker, FakeProof()).run(ACTIONS[code], target, ())
    assert not docker.calls


def test_only_the_restart_of_the_gateway_has_no_verdict() -> None:
    assert set(VERIFICATIONS) - set(_VERDICTS) == {"gateway_restarted"}


def test_a_restart_of_the_container_with_its_proof_is_done() -> None:
    outcome, docker, proof, _ = execute("RESTART_CONTAINER")
    assert outcome == Outcome("done", verified=True)
    assert docker.calls == [("restart", 180)]
    assert len(proof.readings) == 1


def test_colours_do_not_hide_a_verdict() -> None:
    outcome, *_ = execute("RERUN_JOB", output("  \x1b[32mRan now: succeeded.\x1b[0m\r\n\n"))
    assert outcome.status == "done"


# --- Proof ------------------------------------------------------------------------------------


def test_the_proof_is_waited_for() -> None:
    outcome, _, proof, clock = execute("PAUSE_JOB", proof=FakeProof(after=3))
    assert outcome.status == "done"
    assert clock.pauses == [2, 2]
    assert [reading[3] for reading in proof.readings] == [START] * 3
    assert proof.readings[-1][4] == START + timedelta(seconds=4)


@pytest.mark.parametrize("code", ["PAUSE_JOB", "RESTART_CONTAINER"])
def test_without_proof_in_time_the_effect_is_unverified(code: str) -> None:
    outcome, docker, _, clock = execute(code, proof=FakeProof(after=None))
    assert (outcome.status, outcome.anomaly, outcome.verified) == (
        "unverified",
        "action_unverified",
        False,
    )
    assert sum(clock.pauses) == ACTIONS[code].verify_timeout_seconds
    assert docker.names().count("create") + docker.names().count("restart") == 1


# --- Verdicts ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "name", "excerpt"),
    [
        ("RERUN_JOB", "cron-run-failed", "Ran now: failed."),
        ("RERUN_JOB", "cron-run-misleading-name", "Ran now: failed."),
        ("RERUN_JOB", "cron-run-paused", "Job is paused/disabled; resume it before running."),
        (
            "RERUN_JOB",
            "cron-run-already-claimed",
            "Job is already being fired by the scheduler; not run again.",
        ),
        ("RERUN_JOB", "cron-run-unknown-job", None),
        ("UNBLOCK_KANBAN_TASK", "kanban-reclaim-refused", None),
    ],
)
def test_a_failure_is_failed_without_reading_the_proof(
    code: str, name: str, excerpt: str | None
) -> None:
    written, exit_code = fixture(name)
    outcome, _, proof, _ = execute(code, written, ExecState(False, exit_code))
    assert outcome == Outcome(
        "failed", exit_code=exit_code, output_excerpt=excerpt, anomaly="action_failed"
    )
    assert not proof.readings


@pytest.mark.parametrize("code", ["RESTART_GATEWAY", "RERUN_JOB", "PAUSE_JOB"])
def test_an_exit_code_other_than_zero_is_failed_whatever_the_output(code: str) -> None:
    outcome, _, proof, _ = execute(code, state=ExecState(False, 1))
    assert (outcome.status, outcome.exit_code) == ("failed", 1)
    assert not proof.readings


def test_a_job_handed_over_to_the_scheduler_is_unverified_at_once() -> None:
    written = output("It will run on the next scheduler tick.\n")
    outcome, _, proof, _ = execute("RERUN_JOB", written)
    assert outcome == Outcome(
        "unverified",
        exit_code=0,
        output_excerpt="It will run on the next scheduler tick.",
        anomaly="action_unverified",
        verified=False,
    )
    assert not proof.readings
    outcome, *_ = execute("RERUN_JOB", written, ExecState(False, 1))
    assert outcome.status == "failed"


@pytest.mark.parametrize(
    ("code", "written"),
    [
        ("RERUN_JOB", output("")),
        ("RERUN_JOB", output(stderr="Ran now: succeeded.\n")),
        ("RERUN_JOB", output("Ran now: succeeded.\nMade-up later line\n")),
        ("RERUN_JOB", output("Triggered job: Ran now: succeeded.\n")),
        ("PAUSE_JOB", output("Paused job: Sample (bbbbbbbbbbbb)\n")),
        ("PAUSE_JOB", output(f"Resumed job: Sample ({JOB})\n")),
        ("UNBLOCK_KANBAN_TASK", output("Reclaimed t_00000003\n")),
        ("UNBLOCK_KANBAN_TASK", output(f"Reclaimed {TASK} partly\n")),
    ],
)
def test_without_the_expected_verdict_the_result_is_unexpected(code: str, written: Output) -> None:
    outcome, _, proof, _ = execute(code, written)
    assert outcome == Outcome("unexpected", exit_code=0, anomaly="action_unexpected_output")
    assert not proof.readings


@pytest.mark.parametrize("exit_code", [0, 1])
def test_no_free_text_of_a_command_is_kept(exit_code: int) -> None:
    content = "MADE-UP prompt"
    written = output(f"Paused job: {content} ({JOB})\n", f"{content}\n")
    outcome, *_ = execute("PAUSE_JOB", written, ExecState(False, exit_code))
    assert content not in repr(outcome)
    outcome, *_ = execute("RESTART_GATEWAY", output(f"{content}\n"), ExecState(False, exit_code))
    assert content not in repr(outcome)


# --- Docker -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "reason", "anomaly"),
    [
        (Failure.UNREACHABLE, "docker_unreachable", None),
        (Failure.DENIED, "proxy_denied", "proxy_denied"),
    ],
)
@pytest.mark.parametrize(
    ("code", "call"),
    [("PAUSE_JOB", "create"), ("PAUSE_JOB", "run"), ("RESTART_CONTAINER", "restart")],
)
def test_a_call_that_did_nothing_is_refused(
    code: str, call: str, failure: Failure, reason: str, anomaly: str | None
) -> None:
    outcome, docker, proof, _ = execute(code, failures={call: failure})
    assert outcome == Outcome("refused", refusal_reason=reason, anomaly=anomaly)
    assert docker.names()[-1] == call
    assert not proof.readings


@pytest.mark.parametrize("failure", [Failure.STATUS, Failure.TIMEOUT, Failure.LOST, Failure.ANSWER])
def test_a_command_that_could_not_be_prepared_is_refused(failure: Failure) -> None:
    outcome, docker, _, _ = execute("PAUSE_JOB", failures={"create": failure})
    assert outcome == Outcome("refused", refusal_reason="docker_failed")
    assert docker.names() == ["create"]


@pytest.mark.parametrize(("code", "call"), [("PAUSE_JOB", "run"), ("RESTART_CONTAINER", "restart")])
def test_a_delay_that_ends_is_a_timeout(code: str, call: str) -> None:
    outcome, docker, proof, _ = execute(code, failures={call: Failure.TIMEOUT})
    assert outcome == Outcome("timeout", anomaly="action_timeout")
    assert docker.names()[-1] == call  # never tried again
    assert not proof.readings


@pytest.mark.parametrize("failure", [Failure.STATUS, Failure.LOST, Failure.ANSWER])
def test_a_lost_restart_is_never_done(failure: Failure) -> None:
    outcome, docker, proof, _ = execute("RESTART_CONTAINER", failures={"restart": failure})
    assert (outcome.status, outcome.verified) == ("unverified", False)
    assert docker.names() == ["restart"]
    assert not proof.readings


@pytest.mark.parametrize(
    ("state", "status", "exit_code"),
    [
        (ExecState(True, None), "timeout", None),
        (ExecState(False, 0), "unverified", 0),
        (ExecState(False, 1), "unverified", 1),
        (ExecState(False, None), "unverified", None),
        (Failure.LOST, "unverified", None),
        (Failure.DENIED, "unverified", None),
        (Failure.UNREACHABLE, "unverified", None),
    ],
)
@pytest.mark.parametrize("how", ["failure", "cut output"])
def test_a_lost_command_is_never_done(
    state: ExecState | Failure, status: str, exit_code: int | None, how: str
) -> None:
    written, _ = fixture("cron-pause-succeeded")
    failures: dict[str, Failure] = {}
    if how == "failure":
        failures = {"run": Failure.LOST}
    else:
        written = Output(written.stdout, written.stderr, False, False)
    outcome, _, proof, _ = execute("PAUSE_JOB", written, state, failures=failures)
    assert (outcome.status, outcome.exit_code) == (status, exit_code)
    assert (outcome.anomaly == "proxy_denied") == (state is Failure.DENIED)
    assert not proof.readings


@pytest.mark.parametrize(
    ("state", "status"),
    [
        (ExecState(False, None), "unverified"),
        (Failure.TIMEOUT, "unverified"),
        (Failure.DENIED, "unverified"),
        (Failure.UNREACHABLE, "unverified"),
    ],
)
def test_without_the_exit_code_a_complete_output_proves_nothing(
    state: ExecState | Failure, status: str
) -> None:
    outcome, _, proof, _ = execute("PAUSE_JOB", state=state)
    assert outcome.status == status
    anomaly = "proxy_denied" if state is Failure.DENIED else "action_unverified"
    assert outcome == Outcome("unverified", anomaly=anomaly, verified=False)
    assert not proof.readings
