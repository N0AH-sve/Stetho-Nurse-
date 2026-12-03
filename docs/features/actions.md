# Corrective actions (NURSE)

> Status: NURSE receives [requests](#requests), [checks them in Hermes](#checks-in-hermes) and
> [runs the manual ones](#running-an-action) when `manual_actions` is true, which is not the case
> in the example. It publishes the [summary](#catalogue-summary) for the buttons, and accepts
> [automatic requests](#automatic-requests) when `auto_actions` is true, which is not the case in
> the example. STETHO can [ask for an action](api.md#actions), also with the
> [buttons of its page](status-page.md#actions). **Never
> tried against a real Docker, proxy or Hermes.**

## Purpose

Runs only the actions declared in its catalogue, after checking each request. The first
catalogue contains five actions.

## Design

- **Monolith.** NURSE is a single, small program. It has no modules and no plugin system.
- **Easy to extend.** Adding an action that runs a `hermes` command means adding an entry to
  `actions.toml`, with no code change, then restarting NURSE.
- **Code is needed only for a new capability**, such as a new way to check that a target exists
  or to verify the effect of an action.
- **Closed at runtime.** An action that is not in the catalogue is refused. Only the
  administrator edits the catalogue; STETHO can neither read nor change it.
- **Fixed guardrails** that no catalogue entry can lift: only the configured container, only
  the `hermes` command, no shell started by NURSE, never as root.

## Program

NURSE is the `nurse/` folder. It uses the **standard library only** and never imports STETHO,
which needs libraries NURSE must not have. A test checks both, and that the formats they share
stay the same. The initial specification aims at under 300 lines: this is a goal, and no check
is removed to reach it.

## Settings

[`nurse.example.toml`](../../config/nurse.example.toml) lists every setting; all are required.
`nurse/settings.py` checks them and stops NURSE on a missing, unknown or invalid one. No message
quotes a value.

| Setting | Rule |
| --- | --- |
| `auto_actions` | True or false: the switch of all automatic actions |
| `max_actions_per_hour` | 1 to 100, over all actions, whatever their origin. At most 79 while `auto_actions` is true: see [automatic requests](#automatic-requests) |
| `manual_actions` | True or false: the switch of the actions asked by a person. While false, nothing is run |
| `hermes.container` | A Docker name: it becomes part of a path of the Docker API |
| `docker.proxy_url` | `http://host:port` with a port above 0, nothing else: no socket, credentials, path or query |
| Folders and catalogue | Absolute paths without `..` or a leading `//`. The data, prescription, result and log folders are separate, none inside another. The catalogue is neither inside one of them nor above it |

`log_dir` is **private** to NURSE: STETHO must neither read nor write it. **Limit:** the paths
are compared as written; links and the real mounts are checked at deployment.

## Catalogue

[`actions.example.toml`](../../config/actions.example.toml) holds the five actions and describes
each field. It is read at startup only.

| Field | Rule |
| --- | --- |
| Code | Capital letters, digits and `_` |
| `label` | `en` required; `fr` and `es` optional |
| `type` | `command` or `restart_container` |
| `argv` | 1 to 32 arguments. The first is exactly `hermes`. `{target}` is a whole argument, with no other brace, and never the second one |
| `user` | A user name or number, never `root` or 0, without group |
| `target` | `pattern` and `must_exist_in` (`cron_job` or `kanban_task`) |
| `verify` | `gateway_restarted`, `job_ran`, `job_paused` or `task_reclaimed`; it must match the target and the type |
| `auto` | Only `RESTART_GATEWAY` may be automatic, and only with `hermes gateway restart` exactly, verified by `gateway_restarted`, without target |
| `rate_limit` | Optional. If given, both `auto_per_hour` and `manual_per_hour` are required, from 0 to 100; without it, 2 and 5 |
| `timeout_seconds`, `verify_timeout_seconds` | Required, 1 to 3600 |

What must be true before running an action follows from `verify`: the gateway may be restarted,
the job is not running or is enabled, or the task is running.

**Limits.** An action cannot start another program than `hermes` without a change of the code.
The checks of the catalogue prevent mistakes; they do not make a catalogue edited by an attacker
safe, since a `hermes` command can do harm. Protect the file and review it like code.

**Targets.** A target `pattern` comes from the administrator. NURSE also limits every target to
1 to 64 letters, digits or `_`, the form of the API, so that it cannot be an option or a path.
Both must match the whole value. **Limit:** an expression that takes very long to evaluate is
not detected.

**Limit:** a `user` is checked as written: another name for the identifier 0 in the container would not be
seen.

## Decisions

- **Action list for the buttons.** NURSE publishes a summary in the results directory, which
  STETHO can only read: code, label and target type of each action, without the commands.
- **Action codes in the API.** The API accepts any well-formed code. NURSE refuses a code that
  is not in its catalogue.
- **Commands.** Only `hermes` commands, and the restart of the container. The initial
  specification refused shells; a list of shells is too easy to get around.
- **What may run unattended.** One exact command, written in the code. Changing it needs a
  change of the code. The container is never restarted automatically.
- **Rate limits.** Configurable for each action. Defaults per hour: 2 for automatic runs and 5
  for manual runs.
- **Automatic requests.** NURSE accepts a request marked automatic only if the catalogue allows
  it for that action. A total hourly cap applies whatever the origin, because STETHO could lie
  about it.
- **Suspension.** After any result `unverified`, whoever asked and whatever its anomaly, NURSE
  refuses automatic requests for one hour. Decided on 2026-12-01.
- **Two timeouts.** The command and the verification of its effect have separate timeouts.
- **Shared directories.** STETHO and NURSE run as the same account, kept apart by their mounts:
  see [deployment](deployment.md#decisions). Decided on 2026-12-03.

## Requests

`python -m nurse --config <file>` checks the requests and
[runs the accepted ones](#running-an-action).

The prescription folder is written by STETHO, the exposed service: everything in it is hostile.
It is read every second, 20 files at most each time. Only names `<rx_id>.json` are considered;
other names and folders are left alone, so STETHO writes a request under a name starting with a
dot and then renames it. A request is a regular file without link, of 4 KiB at most. It is
deleted once handled: a refusal is traced in the private journal, and a started action in the
state until it ends, then in the journal of the actions.

**STETHO must make its requests readable** by NURSE, whatever its umask: NURSE treats a file it
cannot read as invalid, and deletes it. Both run as the same account, see
[deployment](deployment.md#decisions). The logs of the container need a size limit, since
each request writes a line.

### Checks, in order

The first check that fails gives the `refusal_reason`.

| Check | Code |
| --- | --- |
| The state of NURSE can be read | `state_unreadable` |
| The identifier has no result yet and was not handled in the last 10 minutes | `duplicate` |
| A prescription of the contract, named after its identifier, without other or repeated field | `invalid_request` |
| Created at most 5 minutes ago, and at most 1 minute ahead | `expired` |
| The action is in the catalogue | `unknown_action` |
| An automatic request: `auto_actions` is true, the action allows it, and [nothing suspends it](#automatic-requests) | `auto_disabled` |
| No action is running | `busy` |
| A target only when the action has one, within [both limits](#catalogue) | `invalid_target` |
| [Hermes allows it](#checks-in-hermes) | `state_unreadable`, `target_not_found` or `not_relevant` |
| At least 120 s since the last restart, of either kind and any origin | `too_soon` |
| Under the hourly limits of the action and in total | `rate_limited` |
| `manual_actions` is true | `execution_disabled` |
| What the [proof](#proofs-of-effect) compares with can be noted | `state_unreadable` |

**Limits** count the actions that were started, whatever their result, over the last 60
minutes. A refused request does not count.

### Running an action

- **Recorded first.** What the proof compares with is noted, then the action is saved as started.
  If it cannot be saved, nothing runs and the request is left in place, not tried again until
  NURSE restarts or the file goes away. Once it is saved, the request is deleted without any
  result: STETHO has none until the action ends.
- **One at a time, without queue.** The action runs in a thread of its own, so that requests are
  still read: each one received meanwhile is refused with `busy`. A long rerun therefore blocks
  an urgent restart too. The thread never touches the state: the main loop writes its result.
- **Busy until written.** While the result cannot be written, or the state cannot be read, NURSE
  tries again every second and stays busy. A public log that alone cannot be written does not
  keep it busy: a later refusal, ended action or start of NURSE writes it again.
- **A state restored during an action.** If the restored copy is older than the start, NURSE
  records the action again at its next pass, without waiting for its end, so that it still
  counts and cannot be replayed. Its identifier gets no other answer meanwhile. **Limits:** a
  NURSE stopped before that pass, or unable to write it, forgets the action, which a replay
  could then run again. A copy taken during an earlier action lists it as waiting again: at the
  next start it may be answered a second time, with a second line in the journal of the actions.
- **An unexpected error** during an action gives `unverified`: what was done is unknown. Only its
  type is logged.
- **A stop** of NURSE does not wait for the action. One that just ended keeps its result;
  otherwise it is answered `unverified` at the [next start](#traces-and-interruptions). Once a
  stop is asked, no other request is handled: those left wait for the next start.
- **Refused by Docker.** A [result `refused`](#execution) after the start belongs to an action:
  it counts in the hourly limits and in the 120 s between two restarts, it is kept with the
  actions, and it has a `started_at`, unlike a refused request.
- **While `manual_actions` is false,** NURSE builds nothing that could call Docker.

**Limits.** After a `timeout`, a stop or a lost answer, a command may still run in Hermes while
NURSE accepts the next action. If the disk fails while the start is being saved, the action may
stay listed as waiting without having run: it is answered `unverified` at the next start. Tried
against a fake Docker only.

### Checks in Hermes

`nurse/hermes.py` reads the main profile and the default Kanban board, without selecting any
content. It never asks to write. What cannot be read or understood gives `state_unreadable`.

| Action verified by | Allowed when | Otherwise |
| --- | --- | --- |
| `gateway_restarted` | `desired_state` in `gateway_state.json` is `running` | `not_relevant` if `stopped`; `state_unreadable` if absent or unknown. This is stricter than the buttons of STETHO |
| `job_paused` | The job of `cron/jobs.json` is enabled | `not_relevant`, or `target_not_found` |
| `job_ran` | The job is enabled, has no `run_claim` or `fire_claim`, and no `claimed` or `running` row in `cron/executions.db` | `not_relevant`, or `target_not_found` |
| `task_reclaimed` | The default board is active, the task is running, and its current attempt gave no sign of life for more than 15 minutes or passed its maximum duration | `not_relevant`, or `target_not_found` |

- Only the identifier is compared: the name of a job is never a target.
- Each action reads what it depends on: the gateway state is not read for a job or a task.
- The age and duration of a task are measured on its **current attempt**, so that the start or
  the heartbeat of an earlier one cannot make a new attempt look stuck.
- No link below the data folder is followed, side files of a database included, and a broken link
  is not an absence. A JSON file is limited to 4 MiB and a query to 2 s.
- Without `kanban/current`, the active board is the default one.
- A database with a `-journal` file is refused: it may hold changes that were never committed.
  **Limit:** in a journal mode that keeps this file, the actions that read it are always refused.
- A database without `-wal` or `-shm` is opened as `immutable`, and the reading is dropped if
  the file changes meanwhile; otherwise it is opened with `mode=ro`.

**Read-only mount required:** with `mode=ro` on a folder it may write, SQLite can create or change
the `-shm` and `-wal` files. The [deployment](deployment.md#decisions) must give a verified
read-only mount, which has not been tried.

**Limits.** Nothing was tried on a real installation. The environment variables of Hermes that
move the boards are not seen. Hermes may change
between the check and the action, the active board included. A claim or an execution left
unfinished after a crash blocks a rerun until Hermes clears it.

### State, results and journal

| Where | What |
| --- | --- |
| `log_dir/state.json` | Handled identifiers, started and pending actions, and the last entries. Saved before anything is answered. Created empty at the first start. Unusable, or missing after it, it refuses everything and is never overwritten |
| `log_dir/journal.jsonl` | One line per refused request: 5 files of 1 MiB at most |
| `log_dir/started.json` | The identifiers of the actions, kept 8 days after they end, and longer while the state lists them. Written before the state at each action. Created at the first start. Unusable, or missing after it, it refuses everything |
| `log_dir/initialized` | The marker of a completed first start, written after the two files above. Written again at startup if only it is lost |
| `log_dir/actions.jsonl` | One line per ended action, with the same limit. A refused request never writes here |
| `results_dir/<rx_id>.json` | The result, mode `0640`. The first answer to an identifier is never replaced. Removed after 7 days. Above 1000, the oldest refusals are removed; the results of the actions in the log do not count |
| `results_dir/_log.json` | The last 80 actions and the last 20 refused requests, the most recent first. No identifier can take this name |
| `results_dir/_catalogue.json` | The [summary of the catalogue](#catalogue-summary). No identifier can take this name, and it is neither removed nor counted with the results |

Results and the state are written atomically, and their folder is synced. Only one NURSE can run on
a private folder: it holds a lock there, and removes at startup the files left half written. With
20 000 identifiers to remember, requests are refused with `state_unreadable` until some are
forgotten: these refusals are neither remembered nor added to `_log.json`. With 1000 files that
cannot be handled, nothing more is tried, and NURSE logs it. Old results are removed
even without any request, as long as the prescription folder can be read. With an unusable state, only
the results that say they are refusals are removed. When the state or the journal cannot be written,
or a request cannot be deleted, the file is not tried again until NURSE restarts or the file
goes away. **Limits:** with an unusable state, `_log.json` is not updated. A stopped NURSE
leaves the requests waiting.

### Traces and interruptions

- **A flood of refused requests cannot erase the trace of an action:** actions have their own
  journal, their own place in the log, and their results do not count in the limit of 1000.
  **Limit:** it can still push other refusals out within seconds.
- **An action is recorded before it is run,** and stays pending until its answer is written. When
  NURSE starts, a pending action keeps the answer already written, or is answered `unverified`.
  It is never run again. If this cannot be written, NURSE does not start. The journal of the
  actions is synced to disk.
- **The identifiers of the started actions are kept for 8 days after the action ends,** and as
  long as the state lists the action among the pending ones or the last 80, in a file apart. A
  request that reuses one is a `duplicate` and never replaces its result, which does not count in
  the limit of 1000. A result itself goes after 7 days.
- **NURSE does not start with an unusable state:** it could not tell what was interrupted. It
  says so in its logs, and no request is answered until the state is repaired. A state that
  becomes unusable while NURSE runs refuses everything.
- **A lost state file is not a first start.** NURSE writes `state.json`, `started.json` and then
  the marker. While it runs, or once the marker is there, a missing state file is a loss, even
  when both are missing: it is never recreated empty. Without the marker, `started.json` without
  `state.json`, or a missing `started.json` while the state lists actions, is a loss too;
  otherwise, readable and valid files are an interrupted first start, which is resumed.
- **To start again after a loss,** restore an up-to-date copy of the missing file: an older one
  loses the limits or the protection of the later actions. Removing the three files is a new
  first start: the limits and the protection of the past actions are lost. **Limit:** NURSE
  cannot tell the loss of the three files from a first start.
- **Such a refusal never answers for an action.** The identifiers of the actions are then read
  apart, from `started.json`: their requests are journaled and deleted without any result file.
  If that file cannot be read either, or is missing, no result file is written at all: NURSE
  creates it at its first start. The same protection applies when too many identifiers are
  remembered. **Limit:** such requests get no answer on the page.
- When the start of an action cannot be saved, nothing runs and the request is left in place.
  After a restart, it depends on what was saved. Nothing: it is checked again, and **may run**
  while it has not expired. Its identifier only: it is a `duplicate`, without result file. The
  whole start, when only the last sync failed: it is answered `unverified`.
- A request that was only being refused when NURSE stopped is answered `duplicate`: nothing was
  run.
- Once the interrupted actions are answered, a public log that cannot be written does not stop
  NURSE: a later refusal or ended action writes it again.

## Automatic requests

A request whose origin is `auto` is accepted only when all of this holds, else it is refused with
`auto_disabled`, whose text says "off or suspended":

- `auto_actions` is true in `nurse.toml`: the switch of all automatic actions;
- the catalogue allows it for this action, which only `RESTART_GATEWAY` can, with its exact
  command;
- **no action ended `unverified` in the last hour.** An action of any origin counts, as does one
  that an interruption left unanswered. A date that cannot be read, or in the future after a
  change of the clock, counts too: when in doubt, nothing runs by itself.

An accepted request is then checked like a manual one: the target, [Hermes](#checks-in-hermes)
(for the gateway, `desired_state` must be `running`), one action at a time, 120 s between two
restarts, and the hourly limits, 2 automatic runs for the action and the total cap, whatever the
origin. Their buttons are never concerned. `manual_actions` must be true too, since nothing else
can run a command.

NURSE does not decide **when** to ask: that is [STETHO's part](api.md#actions), which this
page does not describe.

- **The suspension is read from the 80 last ended actions** that the state keeps. An
  `unverified` one stays among them while at most 79 actions end after it. So that it cannot
  leave them within the hour, NURSE **does not start** with `auto_actions` true and
  `max_actions_per_hour` above 79.
- **A doubtful entry lasts long:** an `unverified` result whose date cannot be read, or lies in
  the future, suspends until it leaves those 80 actions, which may take days.
- **Deploying:** STETHO reads the summary strictly, so a STETHO that knows `auto` offers no button
  while NURSE still writes the old summary. Update NURSE first.

## Catalogue summary

NURSE publishes `_catalogue.json` in the results folder, which STETHO can only read. Its format
is `CatalogueSummary` in the [API contract](../../stetho/openapi.yaml). It is written atomically,
mode `0640`.

| Field | Content |
| --- | --- |
| `written_at` | When it was written. **Missing or older than 2 minutes, no button is shown** |
| `actions_allowed` | False while no action can be run |
| `restart_allowed_at` | Until when a restart is [too soon](#checks-in-order), or null. The page shows it as a countdown; NURSE stays the one that decides |
| `actions` | For each action of the catalogue: `code`, `label`, `target` (`cron_job`, `kanban_task` or null), `auto` and `restart`. Never a command, a user, a pattern or a limit |

`auto` is true when `auto_actions` is true, the action allows it, and nothing
[suspends](#automatic-requests) it. **It is not a promise:** each request is still checked, and
refused when busy, too soon or over a limit. It changes nothing for the buttons.

- It is written at the first pass, then every 30 s, also during a long action, and as soon as an
  action starts.
- **No action is listed** while `manual_actions` is false, the state cannot be read, 20 000
  identifiers are remembered or 1000 requests cannot be handled. A request that finds the state
  unusable, or readable again, updates the summary at once; otherwise a change is seen within
  30 s.
- A summary that cannot be written is tried again at every pass, and said once in the logs. It
  stops no request.
- It says neither that an action is running nor that an hourly limit is reached: such a request
  is refused with `busy` or `rate_limited`.

Decided on 2026-11-27 (summary, 30 s and 2 minutes, countdown) and 2026-11-30 (empty list in the
four cases above, `restart_allowed_at`).

**Limits.** A stopped NURSE, or one that cannot start, leaves its last summary: STETHO may offer
actions for up to 2 minutes. While the prescription folder cannot be read, no new summary is
written. Actions stay listed while the state can be read but not written, although none can then
start, and while NURSE stays busy because the end of an action cannot be written. A
`restart_allowed_at` in the past, which can stay up to 30 s, blocks nothing.

## Docker client

`nurse/docker.py` holds the [four calls](../hermes/commands.md#docker-api-calls) that NURSE needs:
prepare a command, run it, read how it ended and restart the container. It reads no container
description.

- **The configured container only,** without API version in the paths. A command is always
  prepared with `Privileged` false, without terminal or input, for the user of the catalogue.
  The identifier that Docker returns must be 64 hexadecimal characters: it becomes part of a path.
- **No redirection and no proxy of the environment** is followed.
- **A time limit for each call.** The connection is cut when it ends, even when the answer
  comes drop by drop, and nothing is sent once it is over. **Limit:** it does not cover the
  resolution of the proxy name, and each address of that name may take as long to connect.
- **Limited answers.** 64 KiB for a JSON answer. For a command, the last 64 KiB of the standard
  output and of the error output, each apart, so that one cannot cut a line of the other. A
  stream that is too long keeps whole lines only, so that the end of a long line cannot pass for
  a line. An output that stops inside a frame is marked incomplete.
- **Cut answers.** An answer shorter than the length or the chunks it announces is `lost`.
  **Limit:** an answer that only ends with its connection can be cut between two frames without
  a trace, and a status line followed by cut headers passes for an empty answer. So an output
  never proves how a command ended: its state and the proof of its effect are needed too.
- **Failures** carry a kind and at most a status, never a text from Docker or the command:
  `unreachable` (nothing was sent), `denied` (403 or 405 from the proxy), `status`, `timeout`,
  `lost` and `answer`. **Only `unreachable` and `denied` say that nothing happened,** `denied`
  taking for granted that the proxy refuses before passing anything on. After any other failure
  of a command or a restart, it may have run and **may go on**: Docker has no call to stop it.

**Limits.** Tried against a fake server only, never against Docker or the proxy. Whether the
proxy passes the output of a command this way is **unverified**.

## Proofs of effect

`nurse/proof.py` tells whether Hermes shows the effect of an action, since an exit code
[proves nothing](../hermes/commands.md#summary). It notes something before the action, then
compares. It reads like the [checks in Hermes](#checks-in-hermes), without selecting any content.

When nothing can be noted, no effect could be proven: the action must not be run. What cannot be
read afterwards proves nothing, and may be read again. Dates are compared with the moment NURSE
started the action, on its own clock, never with the date of the request, which STETHO writes. A
date more than 1 minute ahead proves nothing.

| `verify` | Noted before | The effect is there when |
| --- | --- | --- |
| `gateway_restarted` | `pid` and `start_time` of `gateway_state.json`, both needed | All of the conditions below |
| `job_ran` | The last row of `cron/executions.db` | The job has later rows, all `completed` and without failed delivery, and the last one was claimed since the start |
| `job_paused` | The job of `cron/jobs.json` is enabled | The job is there once, with `enabled` false |
| `task_reclaimed` | The current attempt, not ended, on the active default board | That same attempt ended as `reclaimed` since the start |

A restart is proven when:

- `gateway_state.json` gives a `pid` and a `start_time`, of which at least one changed, since a
  container may give the same `pid` again;
- `gateway_state` is `running`, or `degraded` without any `exit_reason`: a reason may say that
  the process is dead;
- `updated_at` is a text later than the start: a
  [command writes a number](../hermes/commands.md#the-cli-makes-the-state-file-look-alive);
- `state/gateway.lifecycle.json` is `running`, for the same `pid`, with a `started_at` later
  than the start.

A delivery outcome that NURSE does not know proves nothing. The run that NURSE asked for cannot
be told apart: one later run that failed or is not finished leaves the effect unproven. A task may
already be running again after a reclaim: only the noted attempt tells.

**Limits.** Nothing was tried on a real installation, and the proofs rest on formats read in the
source code. A run or a reclaim made by someone else during the action cannot be told from the
one NURSE asked for. A restart is read at one moment, without the heartbeat file: a new gateway
that stops answering right after writing its files, or one pass of a crash loop, can pass. A
restart that leaves a `degraded` gateway with a harmless reason stays unproven. **Unverified:**
whether Hermes writes the delivery outcome after the status `completed`; an empty outcome is
accepted, so a delivery could fail after the proof. The dates of Hermes and the clock of NURSE
are taken to agree, which holds for containers of one server.

## Execution

`nurse/execution.py` runs one action through the [Docker client](#docker-client) and tells how it
ended. It runs it once and never tries again. The checks of the request, the note taken for the
[proof](#proofs-of-effect) and the record of the start come [before it](#running-an-action).

A command is judged in this order. The first line that applies wins.

| Case | Status | Anomaly |
| --- | --- | --- |
| Docker gives no exit code, or still runs the command when its delay ends | `timeout` if it runs, else `unverified` | `action_timeout` or `action_unverified` |
| Exit code other than 0, or a verdict of failure | `failed` | `action_failed` |
| The job was only handed over to the scheduler | `unverified`, without waiting for the proof | `action_unverified` |
| The expected success line is missing, even if the effect is there | `unexpected` | `action_unexpected_output` |
| No proof within `verify_timeout_seconds`, read every 2 s | `unverified` | `action_unverified` |
| The effect is there | `done` | None |

When the output has ended and Docker still says that the command runs, its state is read again
every 2 s until its delay ends. Once the command was seen running, a reading that fails does not
end this wait, except when the proxy refuses it or Docker answers 404: it no longer knows the
command, whose container may be gone, and NURSE must not stay busy. If the last reading still fails when the delay
ends, the result is `unverified`: whether the command runs is unknown. A first reading that
fails ends the wait at once. The proof is read only once the command has ended. A restart of the container has no command: once
Docker has restarted it, only the proof counts.

**Verdicts.** The lines are in the code, by `verify`, and rest on the
[source code of Hermes](../hermes/commands.md). Only the **last** non-empty line of the standard
output counts, since a job name could hold a line that looks like a verdict; colours are ignored.
`gateway restart` writes no verdict: only the exit code and the proof count.

**What is kept.** `output_excerpt` is a known verdict, rebuilt by NURSE, or nothing. The line of a
pause holds the name of the job: the name is left out. No other text of a command is kept, error
lines included.

| What Docker did | Result |
| --- | --- |
| The proxy refused a call before the action ran | `refused`, `proxy_denied`, with the anomaly of the same name |
| Docker could not be reached, so nothing was sent | `refused`, `docker_unreachable` |
| The command could not be prepared, for another reason | `refused`, `docker_failed`, without anomaly: preparing runs nothing. Approved on 2026-11-30 |
| The delay ended after the command or the restart was sent | `timeout`: it may go on |
| The answer was lost or cannot be understood | Never `done`: `timeout` if the command still runs, else `unverified` |
| The proxy refuses to give the state of a command that was sent | `unverified`, with the anomaly `proxy_denied`: it may have run, and the proxy must be checked |

`timeout_seconds` covers the preparation and the run of a command; reading its state has 10 s
apart. When the preparation takes the whole delay, nothing is sent and the result is
`docker_unreachable`.

**Limits.** A `docker_failed` refusal raises no anomaly: a Hermes container that is missing or
stopped may give it, which no alert would tell. Tried against a fake Docker only. The verdicts were not captured from a real command:
an extra line written after a verdict, even a harmless warning, gives `unexpected`.

## Decided, not implemented yet

Decided on 2026-11-27.

### Execution

- **Catalogue.** The five actions, without `gateway start`. A restart without effect is
  `unverified`.
- **Docker proxy.** HAProxy, official image pinned by digest, with the configuration of this
  repository (decided on 2026-12-03, in place of `wollomatic/socket-proxy`): see
  [proxy rules](../hermes/commands.md#proxy-rules). Reading the description of the container is
  not allowed. **Remaining risk:** path rules cannot
  limit the start of an `exec` to the Hermes container.

## Open points

- **Kanban boards.** How to act on another board than the default one.
- **Profiles.** How a job of another profile is targeted, to act beyond the main profile.
- **Coverage.** Which [conditions without a repair or without a rule](../hermes/coverage.md)
  need one.
