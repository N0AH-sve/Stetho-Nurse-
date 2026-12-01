# Scheduler

> Status: implemented, from made-up files only. **Never tried on a real installation.**

## Purpose

Tells whether the cron scheduler still runs and succeeds.

## Sources and format

The [ticker markers](../hermes/cron.md#ticker-markers) of every followed [profile](#profiles).
`stetho/modules/scheduler/reader.py` reads them and keeps **dates only**.

| File | Read as |
| --- | --- |
| `cron/ticker_heartbeat` | Seconds since 1970, with or without decimals, alone in a file of 256 bytes at most |
| `cron/ticker_last_success` | The same |
| `cron/ticker_last_error` | Optional. Its first line only, as a date; the file is limited to 256 KiB |

**The error text that Hermes writes after its date is never kept or shown:** it could hold a
secret. The page gives the date of the failed pass and points to the Hermes logs. The files are
never modified, and a link is not followed in place of a file.

A date is usable between 2020 and 5 minutes ahead.

## When the scheduler is assessed

Like the [platforms](platforms.md#when-platforms-are-assessed), with the same rule in the code:
a gateway that does not run now leaves its scheduler **not assessed**, `unknown` without advice,
action, detail or anomaly. Without the `gateway` module, it is `unknown` and assessed, since no
other card would say that something is wrong, with the anomalies of the gateway state file.

## Rules

Read in order: the first that matches wins.
[`rules.yaml`](../../stetho/modules/scheduler/rules.yaml) holds the thresholds and the repair.

| Case | Status | Action offered |
| --- | --- | --- |
| Heartbeat that cannot be used | `unknown` | None |
| Heartbeat older than 3 minutes: the scheduler is silent | `critical` | `RESTART_GATEWAY` |
| Last success that cannot be used | `unknown` | None |
| Last success older than 10 minutes: every pass fails | `warn` | None |
| Otherwise | `ok` | None |

- **A failed pass** that a success followed within 10 minutes changes nothing: it only shows
  its date.
- **The repair is offered while the scheduler is silent only.** A restart does not repair
  [rights, a disk or a file](../hermes/coverage.md), which are what may make every pass fail.
  The advice of a silent scheduler says so too. **Limit:** since the error text is not read,
  STETHO cannot tell whether the cause of a silence will survive a restart.
- **Main profile only,** since an action names no profile, and never when the `desired_state` of
  its gateway is `stopped` or unknown. When it is absent, the repair is offered.
- **Thresholds.** `modules.scheduler.overrides.silent_after_minutes` and
  `failing_after_minutes` in `stetho.yaml`.

## Profiles

- With `profiles: auto`, the main profile is always expected. Another one is followed only if it
  has a `cron/ticker_heartbeat`; once seen, it stays expected until STETHO restarts.
- A listed profile is always expected, unless the main gateway serves it and it has no
  heartbeat of its own.
- A profile without a gateway state file that the main gateway serves is assessed with that
  gateway.
- **With `profiles: auto`, another named profile without a state file is covered by no gateway
  card:** while the `gateway` module is on, it is `unknown` and **assessed**, and says that it has
  no gateway state, without action. A listed one is expected by the gateway card, and is not
  assessed. Without the `gateway` module, the rule above applies. Decided on 2026-12-01.

## Card

With one scheduler, the card holds its state, details and action. With several, or when the
profiles cannot be listed, there is one item for each.

| Detail | Content |
| --- | --- |
| Last loop, Last successful pass | How long ago, when the date can be used |
| Last failed pass | How long ago, with where to read the error. Hermes removes the file after a successful pass |

| Case | Card |
| --- | --- |
| All running | `ok`, with their number when there are several |
| A scheduler has a problem | The worst status; the sentence names the profile |
| Profiles that cannot be listed | At least `unknown` |
| Only unknown because some gateway does not run | Not assessed |
| Some not assessed, and an anomaly in an assessed one that is not `unknown` | `unknown`; the sentence says that some are not assessed and that data is unexpected |

## Anomalies

| Problem | Anomaly |
| --- | --- |
| Heartbeat or last success missing | `source_missing` |
| A marker that cannot be opened or is too large | `source_unreadable` |
| A content that is not a date | `parse_error` |
| A date before 2020 or more than 5 minutes ahead | `implausible_value` |

A missing last error is normal. A wrong one raises its anomaly without changing the status.

## Limits

- **Nothing was tried on a real installation.** The formats come from the source code.
- Hermes writes these files [readable by their owner only](../hermes/permissions.md). How STETHO
  can read them is to be settled at [deployment](deployment.md); until then the card may be
  `unknown` with `source_unreadable`.
- **Not verified:** how soon a restarted gateway writes its heartbeat. A fresh gateway state with
  the markers of the previous process could show a silent scheduler, with its repair, for a
  moment.
- While STETHO does not see a profile after its own restart, the removal of the whole
  heartbeat of a secondary profile cannot be noticed.

## Acceptance criteria

- A heartbeat older than the threshold, with a running gateway, gives `critical` with the repair
  for the main profile only.
- A missing, empty, malformed, too large or implausible marker never gives `ok`.
- No part of the error text appears in a result, an anomaly or a log.
- A gateway that does not run gives no problem of the scheduler's own.

`tests/stetho/test_scheduler.py` covers them.

## Decisions

Decided on 2026-11-30.

- **The text of the last error is not shown.**
- **Repair on silence only.** The initial specification also offered it when every pass fails.
- **One line for each profile,** with the button for the main one only.
- **Not assessed in the same cases as the platforms.** The initial specification hid these rules
  only when the gateway was `critical`.
