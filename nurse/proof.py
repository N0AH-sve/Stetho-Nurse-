"""Tells whether Hermes shows the effect of an action. The exit code never proves it.

Something is noted before the action, then compared. What cannot be read or understood proves
nothing. No content is selected: no name, prompt, title or error.
"""

from datetime import datetime, timedelta
from pathlib import Path

from nurse.hermes import UnreadableError, check_board, find_job, json_object, select
from nurse.settings import Action

_MAX_ADVANCE = timedelta(minutes=1)
_SERVING = ("running", "degraded")
_EXECUTIONS = "cron/executions.db"
_BOARD = "kanban.db"

# What was noted before an action. Its content depends on the verification.
Before = tuple[object, ...]


def _whole(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _moment(value: object) -> datetime:
    """A date with its time zone, written as text."""
    if not isinstance(value, str):
        raise UnreadableError
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise UnreadableError from None
    if moment.tzinfo is None:
        raise UnreadableError
    return moment


def _process(state: dict[str, object]) -> tuple[int | None, int | None]:
    return _whole(state.get("pid")), _whole(state.get("start_time"))


def _gateway_restarted(data_dir: Path, before: Before, since: datetime, now: datetime) -> bool:
    state = json_object(data_dir, "gateway_state.json")
    pid, start = _process(state)
    if pid is None or start is None or (pid, start) == before:
        return False
    status = state.get("gateway_state")
    if status not in _SERVING:
        return False
    # A reason may say that the process is dead, as the watchdog ones do: none is accepted.
    if status == "degraded" and state.get("exit_reason") is not None:
        return False
    # A command writes this date as a number: only text comes from a gateway.
    if not since < _moment(state.get("updated_at")) <= now + _MAX_ADVANCE:
        return False
    life = json_object(data_dir, "state/gateway.lifecycle.json")
    if life.get("phase") != "running" or _whole(life.get("pid")) != pid:
        return False
    return since < _moment(life.get("started_at")) <= now + _MAX_ADVANCE


def _last_execution(data_dir: Path) -> int:
    rows = select(data_dir, _EXECUTIONS, "SELECT COALESCE(MAX(rowid), 0) FROM executions", ())
    last = _whole(rows[0][0])
    if last is None:
        raise UnreadableError
    return last


def _job_ran(data_dir: Path, target: str, before: Before, since: datetime, now: datetime) -> bool:
    # A failed delivery is a failed run, as for Hermes. An unknown outcome proves nothing.
    # The run NURSE asked for cannot be told apart: one new run that is not a success, which
    # comes first here, proves nothing.
    rows = select(
        data_dir,
        _EXECUTIONS,
        "SELECT claimed_at, status = 'completed' AND (delivery_outcome IS NULL OR "
        "delivery_outcome IN ('delivered', 'queued', 'not_configured', 'suppressed', "
        "'suppressed_acked')) AS succeeded FROM executions WHERE job_id = ? AND rowid > ? "
        "ORDER BY succeeded, rowid DESC LIMIT 1",
        (target, str(before[0])),
    )
    return bool(rows) and rows[0][1] == 1 and since <= _moment(rows[0][0]) <= now + _MAX_ADVANCE


def _current_attempt(data_dir: Path, target: str) -> int:
    rows = select(
        data_dir,
        _BOARD,
        "SELECT r.id FROM tasks AS t JOIN task_runs AS r "
        "ON r.id = t.current_run_id AND r.task_id = t.id "
        "WHERE t.id = ? AND r.outcome IS NULL",
        (target,),
    )
    attempt = _whole(rows[0][0]) if len(rows) == 1 else None
    if attempt is None:
        raise UnreadableError
    return attempt


def _task_reclaimed(
    data_dir: Path, target: str, before: Before, since: datetime, now: datetime
) -> bool:
    # The task may already be running again: only the attempt that was current tells.
    rows = select(
        data_dir,
        _BOARD,
        "SELECT ended_at FROM task_runs WHERE task_id = ? AND id = ? AND outcome = 'reclaimed'",
        (target, str(before[0])),
    )
    ended = _whole(rows[0][0]) if rows else None
    # Hermes keeps whole seconds.
    return ended is not None and int(since.timestamp()) <= ended <= (now + _MAX_ADVANCE).timestamp()


def _note_gateway(data_dir: Path, _target: str) -> Before:
    process = _process(json_object(data_dir, "gateway_state.json"))
    if None in process:
        raise UnreadableError  # a change could not be told from a value that appears
    return process


def _note_run(data_dir: Path, _target: str) -> Before:
    return (_last_execution(data_dir),)


def _note_pause(data_dir: Path, target: str) -> Before:
    job = find_job(data_dir, target)
    if job is None or job["enabled"] is not True:
        raise UnreadableError  # a job already disabled would prove any pause
    return ()


def _note_reclaim(data_dir: Path, target: str) -> Before:
    # The command acts on the active board.
    if check_board(data_dir) is not None:
        raise UnreadableError
    return (_current_attempt(data_dir, target),)


def _shows_restart(
    data_dir: Path, _target: str, before: Before, since: datetime, now: datetime
) -> bool:
    return _gateway_restarted(data_dir, before, since, now)


def _job_paused(
    data_dir: Path, target: str, _before: Before, _since: datetime, _now: datetime
) -> bool:
    job = find_job(data_dir, target)
    return job is not None and job["enabled"] is False


# For each verification: what to note before, and how to see the effect.
_PROOFS = {
    "gateway_restarted": (_note_gateway, _shows_restart),
    "job_ran": (_note_run, _job_ran),
    "job_paused": (_note_pause, _job_paused),
    "task_reclaimed": (_note_reclaim, _task_reclaimed),
}


class HermesProof:
    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir

    def note(self, action: Action, target: str | None) -> Before | None:
        """To call before the action. `None`: no effect could be proven, so nothing must run."""
        if (target is None) != (action.target is None):
            return None
        try:
            return _PROOFS[action.verify][0](self._data_dir, target or "")
        except UnreadableError:
            return None

    def shows(
        self, action: Action, target: str | None, before: Before, since: datetime, now: datetime
    ) -> bool:
        """Whether the effect is there. `since` is when NURSE started the action, on its clock.

        `False` also when Hermes cannot be read now: the caller may ask again.
        """
        if (target is None) != (action.target is None):
            return False
        try:
            return _PROOFS[action.verify][1](self._data_dir, target or "", before, since, now)
        except UnreadableError:
            return False
