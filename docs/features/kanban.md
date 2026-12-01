# Kanban

> Status: implemented, from made-up databases. **Never tried on a real installation.**

## Purpose

Tells which Kanban tasks need attention, on every board, and how many tasks there are.

## Sources and format

The boards are shared by all profiles and live in the [main home](../hermes/kanban.md#location).
`stetho/modules/kanban/reader.py` reads them with the
[read-only database reader](cron-jobs.md#reading-a-database), and its
[adapter](../../stetho/modules/kanban/adapters/hermes-0.21.yaml) lists the known values.

| Read | Content |
| --- | --- |
| Count by `status` | All tasks |
| `tasks` | `id`, `status`, `assignee`, `block_kind`, `consecutive_failures`, `max_runtime_seconds`, `last_heartbeat_at`, for running and blocked tasks and for those that fail in a loop |
| `task_runs` | The start of the current attempt, and the outcome of the last ended one |
| `kanban/current` | The active board, read only when a button may be offered |

**The title, body and result of a task, and every error or summary text, are never selected.**
An assignee is shown only if it looks like the name of a profile: letters, digits, `_` and `-`.
**Limit:** a person's name of that form is shown.

At most 500 tasks that may need attention are read on each board, the running ones first. Beyond,
the card is at least `unknown`.

## Boards

- `modules.kanban.boards` is `all`, or a list of boards. The default one is named `default`.
- With `all`, the default board is always expected, and another one if its folder holds a
  `kanban.db`. Once seen, it stays expected until STETHO restarts. **Limit:** after a restart of
  STETHO, a database that disappeared is not noticed.
- **A board that may be missed makes the card at least `unknown`:** a list of boards that cannot
  be read, a board folder that is refused or is a link, or a board with a strange name. No link
  below the data folder is followed, to `kanban/current` either: it then gives no button.

## When the tasks are assessed

Like the [platforms](platforms.md#when-platforms-are-assessed), with the **main** gateway: when it
does not run now, the card is not assessed, and no database is read. Without the `gateway` module,
it is `unknown` and says why. **Not verified:** whether tasks can run without the gateway. If they
can, this card does not show their problems.

## Rules

For each task, the first that matches wins. Silence and duration are those of the **current
attempt,** as in [NURSE](actions.md#checks-in-hermes); without a heartbeat since it started,
silence counts from that start. [`rules.yaml`](../../stetho/modules/kanban/rules.yaml) holds the
thresholds and the repair.

| Case | Status | Action offered |
| --- | --- | --- |
| Running, no sign of life for more than 15 minutes | `critical` | `UNBLOCK_KANBAN_TASK` |
| Running longer than its maximum duration | `warn` | `UNBLOCK_KANBAN_TASK` |
| 2 or more failures in a row, neither done nor archived | `warn` | None |
| A field that the rules need cannot be used | `unknown` | None |
| `blocked` | `info` | None |
| Otherwise | Only counted | None |

- **`UNBLOCK_KANBAN_TASK` reclaims a running task:** it stops its worker and queues it again. It
  does not unblock a blocked task.
- **A button only on the default board while it is active,** since a command without a board acts
  on the active one. An unreadable `kanban/current` gives no button.
- **Thresholds.** `modules.kanban.overrides.silent_after_minutes`, 15 at least since NURSE would
  refuse before, and `failing_streak`.

## Card

The card gives the number of tasks of each status, all boards together, and one item for each
task that matches a rule, with its identifier, its board when there are several, and what is
known of its attempt. Each item with an action [names its task](status-page.md#actions) in the
request.

| Case | Card |
| --- | --- |
| No task | `info` |
| No problem, blocked tasks included | `ok`, with the number of tasks |
| A task has a problem | The worst status; the sentence names the task |
| A status that STETHO does not know | At least `warn` |
| A board, or some of its tasks, cannot be used | At least `unknown` |
| The main gateway does not run | Not assessed |

## Anomalies

One anomaly for each problem of a database.

| Problem | Anomaly |
| --- | --- |
| Database missing, or boards that cannot be listed | `source_missing`, `source_unreadable` |
| Database locked or unreadable | `source_unreadable` |
| Not a database | `parse_error` |
| Missing table or column, wrong task identifier, running task without current attempt, board with a strange name | `schema_changed` |
| Unknown status, block kind or outcome | `unexpected_value` |
| Impossible date or count, too many tasks to list | `implausible_value` |

## Limits

- **Nothing was tried on a real installation.** The formats come from the source code; some
  outcomes may be missing from the adapter.
- **A missing default database is `unknown`.** Not verified: whether Hermes creates it before the
  first task.
- **Not verified:** that every running worker sends heartbeats. One that sends none is told silent
  after 15 minutes.
- Environment variables of Hermes can move the boards: STETHO does not follow them.
- Boards read after the [shared database time](cron-jobs.md#reading-a-database) is spent get one short
  attempt each. **Not measured:** very many boards, or large ones.
- A value that is too long makes its whole board `unknown`.

## Planned next

The failure rate of the attempts over 24 hours, from the initial specification, is **postponed.**

## Acceptance criteria

- No title, body, result or error text appears in a result or an anomaly.
- A missing, malformed or unreadable database, and a task that cannot be checked, never give `ok`.
- A button is offered only when NURSE would accept the task as it is.
- A gateway that does not run gives no problem of the tasks' own.

`tests/stetho/test_kanban.py` covers them.

## Decisions

Decided on 2026-12-01. They depart from the initial specification where it differs.

- **Neither titles nor error texts** are read.
- **Counts for all, lines for the tasks that need attention.**
- **Silence and duration of the current attempt.**
- **Buttons on the active default board only.**
- **No failure rate** for now.
