# Cron jobs

> Status: implemented, from made-up files and databases. **Never tried on a real
> installation.**

## Purpose

Follows each scheduled job: failed runs, lost deliveries, lateness and runs that do not end.

## Source and format

`cron/jobs.json` of every followed [profile](#profiles), [described here](../hermes/cron.md#cronjobsjson).
It is limited to 4 MiB, like in NURSE, and is never modified.
`stetho/modules/cron_jobs/reader.py` reads it, and its
[adapter](../../stetho/modules/cron_jobs/adapters/hermes-0.21.yaml) lists the known states.

**Only identifiers, switches, states, dates, counts and schedules are kept.** The name of a job,
which may come from its prompt, and every free text, error texts included, never leave the reader.
The schedule is rebuilt from the interval or the cron line, never from its `display` text. A cron
line is shown only if it holds numbers, signs, `L`, `W` and the names of months and days.
No link below the data folder leads to the file.

| Field | Used as |
| --- | --- |
| `id` | 6 to 64 lowercase letters, digits, `-` or `_`, starting with a letter or digit. Hermes creates 12 hexadecimal characters. **Limit:** a job whose identifier holds a `-` or a `_`, or more than 32 characters, gets no action, since the catalogue refuses that target |
| `enabled` | Boolean |
| `last_status`, `next_run_at` | Must be there, even empty. **Limit:** an enabled job with no next run is never late |
| `state`, `last_run_at`, `failure_streak`, `run_claim`, `fire_claim`, `schedule` | May be absent |
| `last_error`, `last_delivery_error` | Only whether one of them is there |

Dates need a time zone, from 2020 on. A past date may be 5 minutes ahead at most.

## Incidents of Hermes

The table `cron_incidents` of `cron/executions.db`, [described here](../hermes/cron.md#table-cron_incidents),
is read by `stetho/modules/cron_jobs/incidents.py`. A job with an incident that is still open,
`detected` or `alerted`, shows its **type and since when**, from the oldest one. Resolved and
closed incidents are not shown.

- **Only shown:** an incident changes no status and offers no action.
- **`error` and `error_sig` are never selected.** `alerted_at` is, to know that Hermes already
  told its operator about a failed job: only whether it is there is kept, and the [alerts](alerts.md)
  then say nothing of that job's failure.
- **A missing database or table is normal:** Hermes creates them on first use. Any other failure
  is an anomaly, and the jobs keep their status.
- At most 1000 incidents that are not over are read, the oldest first.

### Reading a database

`stetho/databases.py` is the only way STETHO reads a Hermes database, for the jobs and
[Kanban](kanban.md). Like
[NURSE](actions.md#checks-in-hermes), it never asks to write, follows no link below the data
folder, side files included, refuses a database with a `-journal` file, and opens one without
`-wal` or `-shm` as `immutable`, dropping the reading if the file changes meanwhile. A query
names its columns and is limited in rows and to 2 s. An unreadable or locked database is read
again like a [file](anomalies.md#reading-retries); SQLite waits 0.5 s for a lock at each try.

- **Time shared by one reading.** The retries of the databases of a module, and their longer
  waits for a lock, stop once 40 % of the time limit of its sensor has passed since the reading
  began, other files included. Each database then still gets one short attempt. **This is not a
  hard limit:** each of these attempts adds some time, so very many locked databases, around 60 in
  a test, can still exceed the limit of the sensor and lose its card.
- **Values.** A selected value, and a row being sorted, are limited to 64 KiB: above it, the whole
  query fails, without retry. Large columns that are not selected do not count. A text that is not
  UTF-8 is read with replacement characters, then checked like any value.

**Read-only mount required:** with `mode=ro` on a folder it may write, SQLite can create or change
the side files of Hermes. **Not verified:** that every database can be read through such a mount.
See [deployment](deployment.md#decisions).

## When the jobs are assessed

- Like the [platforms](platforms.md#when-platforms-are-assessed): with a gateway that does not
  run now, the jobs are **not assessed**. Without the `gateway` module, the card is `unknown` and
  says why.
- **A silent scheduler** makes jobs late: while the `scheduler` module is on and the heartbeat is
  older than its [threshold](scheduler.md#rules), a late job is **not assessed**. Its other
  problems are still told. Without that module, or without a usable heartbeat, it is told late.

## Rules

For each job, the first that matches wins.
[`rules.yaml`](../../stetho/modules/cron_jobs/rules.yaml) holds the thresholds and the repairs.

| Case | Status | Actions offered |
| --- | --- | --- |
| `state` is `error`: Hermes cannot compute the next run | `warn` | None |
| A `state` or `last_status` that the adapter does not know | `warn` | None |
| Not enabled: paused, finished or disabled | `info`, or `unknown` if a field cannot be used | None |
| Last run in error, 3 or more in a row | `critical` | `RERUN_JOB`, `PAUSE_JOB` |
| Last run in error | `warn` | `RERUN_JOB` |
| `delivery_failed` | `warn` | `RERUN_JOB` |
| `blocked_config` | `warn` | None |
| Running for more than 2 hours | `warn`: it may be stuck | None |
| Not running, next run passed by more than 15 minutes | `warn`: late | `RERUN_JOB` |
| A field that the rules need cannot be used | `unknown` | None |
| Otherwise, running, `ok`, `delivery_queued` or never run | `ok` | None |

- **Running** means that `run_claim` or `fire_claim` is there. `RERUN_JOB` is then never offered,
  and the job is not told late.
- **A rerun runs the whole job again,** not only its delivery: the advice says so.
- **Main profile only** for actions, since an action names no profile.
- **No action at all** on the jobs of a file whose list holds something else than jobs: NURSE
  refuses such a file as a whole.
- **Thresholds.** `modules.cron_jobs.overrides.late_after_minutes`, `stuck_after_minutes` and
  `failing_streak` in `stetho.yaml`.
- **Limit:** the runs of `cron/executions.db` are not read, only its incidents. NURSE reads them,
  and may refuse a rerun that is offered.

## Actions

The [page](status-page.md#actions) has a button for each action above that the summary of NURSE
lists. Its request names the job by its identifier, given as the `target` of the element in the
[API](api.md#reading-routes). The confirmation of a rerun says that the whole job runs again.

## Names

A job is shown by its identifier, or by the name that `modules.cron_jobs.job_labels` gives it in
`stetho.yaml`. An identifier made of digits only must be in quotes.

## Profiles

With `profiles: auto`, the main profile is always expected, and another one if it has a
`cron/jobs.json`. The rules of the [scheduler](scheduler.md#profiles) apply otherwise, including
for a profile that [no gateway card covers](scheduler.md#profiles).

## Card

One item for each job, with its identifier, schedule, last and next run and number of failed runs
in a row, when they can be used. An error is only said to be in the Hermes logs.

| Case | Card |
| --- | --- |
| No job, or none enabled | `info` |
| No problem | `ok`, with the number of enabled jobs without problem |
| A job has a problem | The worst status; the sentence names the job |
| The file, a job or the list of profiles cannot be used | At least `unknown` |
| Only unknown because of the gateway or of the scheduler | Not assessed |

## Anomalies

One anomaly for each problem of a file, however many jobs share it.

| Problem | Anomaly |
| --- | --- |
| File missing | `source_missing` |
| File that cannot be opened or is too large | `source_unreadable` |
| Not a JSON object | `parse_error` |
| No list of jobs, a missing or wrong `id`, `enabled`, `last_status`, `next_run_at` or claim, a date without a usable format | `schema_changed` |
| Unknown `state` or `last_status` | `unexpected_value` |
| Impossible date or count, identifier used twice | `implausible_value` |

A job without a usable identifier, and jobs that share one, are not listed.

For the incidents: `source_unreadable` (with `locked` for a held lock), `parse_error` for a file
that is not a database, `schema_changed` for a missing column, `unexpected_value` for an unknown
state or type, and `implausible_value` for an unusable date. A type that STETHO does not know is
shown as such; an incident in an unknown state is not shown.

## Planned next

- **Pending deliveries** come with the [known weaknesses](weaknesses.md) (`delivery_backlog`).
- A run longer than twice its usual duration: **postponed,** the usual duration is not defined.
- **Not repeating the alerts of Hermes:** [done](alerts.md#what-is-followed). Only whether Hermes
  alerted is read from the incident, never its date.

## Limits

- **Nothing was tried on a real installation.** The format comes from the source code.
- **A missing file is `unknown`.** Not verified: whether Hermes writes it before the first job.
- The older shapes that Hermes repairs by itself, such as a bare list, are not read.
- A new field of Hermes is not reported.
- Hermes writes this file [readable by its owner only](../hermes/permissions.md). How STETHO can
  read it is to be settled at [deployment](deployment.md).

## Acceptance criteria

- No name, prompt or error text appears in a result or an anomaly.
- A missing, malformed or too large file, and a job that cannot be checked, never give `ok`.
- A running job is never offered a rerun.
- A gateway that does not run gives no problem of the jobs' own.

`tests/stetho/test_cron_jobs.py` and `tests/stetho/test_cron_incidents.py` cover them; the size
limit is that of [source reading](anomalies.md#reading-retries).

## Decisions

Decided on 2026-12-01. They depart from the initial specification where it differs.

- **The name of Hermes is never shown:** identifier, or a label from the settings.
- **Error texts are never shown.**
- **Stuck after 2 hours only** for now.
- **`blocked_config` and `state: error` warn without repair; `delivery_queued` is healthy.**
- **A job that is not enabled** is only shown, whatever its last run.
