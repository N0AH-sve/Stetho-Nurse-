# Known weaknesses

> Status: all checks of the specification implemented, with the 7-day history, the "Known
> weaknesses" tab and `GET /api/v1/weaknesses`, from made-up files. **Never tried on a real
> installation.**

## Purpose

Watches the known ways Hermes can degrade silently, such as disk, memory and growing files.
Nothing is written and no action is offered: the card only says what to check.

## Measures

The readers of `stetho/modules/weaknesses/` take the measures. Files are measured with `lstat`,
the disk with `statvfs`, and folders are listed. Only `/proc/meminfo` and `/proc/mounts` (at most
1 MiB each), the end of `logs/gateway-exit-diag.log` (256 KiB, read by the
[gateway](gateway.md) reader) and `cron/deliveries.db` are read. In the database, only `status`
and `created_at` are selected, never `content` nor `job_json`, read-only like every database.

| Check | Item | Measure |
| --- | --- | --- |
| `disk_pressure` | One | Free and total space of the disk holding the data folder |
| `memory_pressure` | One | `MemAvailable` and `MemTotal` of `/proc/meminfo` |
| `network_filesystem` | One | Type of the longest mount point holding the data folder, links followed; the last mount listed on a point wins |
| `state_db_size` | One per profile | Size of `state.db` |
| `wal_size` | One per profile and database | Size of the `-wal` file of `state.db`, `kanban.db`, `cron/executions.db` and `cron/deliveries.db` |
| `jobs_file_owner` | One per profile | Owner and mode of `cron/jobs.json`, and owner of its folder |
| `cron_output_size` | One per profile | Size of `cron/output/`, and the job folder holding the most files |
| `skills_backups_size` | One per profile | Size of `skills/.curator_backups/` plus `skills/.curator_ledger.jsonl` |
| `sessions_dir_size` | One per profile | Size of `sessions/` |
| `logs_size` | One per profile | Size of `logs/`, and its largest file |
| `restart_loop` | One per profile | `gateway.start` events of the exit log in the last hour |
| `delivery_backlog` | One per profile | Deliveries `pending` or `delivering` for more than 30 minutes, and the oldest |
| `other_dirs_size` | One per profile and folder | Size of each folder of `other_dirs` in `rules.yaml`: `browser-profile/` and `plugin-data/` |

- The profiles are those of the [gateway](gateway.md), found by their `state.db`.
- A missing database or job file gives no item: there is nothing to check. A database without a
  journal gives an `ok` item "No journal", so that a journal emptied by Hermes ends its incident
  as resolved.
- **A measure that cannot be taken is `unknown`,** never `ok`. A refused or strange Hermes file
  also gives a `source_unreadable` anomaly. `/proc` is not a file of Hermes: it gives none.
- **Limit:** the memory is that of the server. A memory limit of the Hermes container is not seen.
- **Limit:** the owner is compared to that of the `cron` folder. A folder that has changed owner
  too is not noticed.
- **Folders** are measured in the background, every 30 minutes, with a budget of 20 s (`scan` in
  `rules.yaml`), so that a reading never waits for them. Each folder gets its share of the
  budget, plus what the previous ones left, so that one large folder cannot starve the others.
  A new profile is measured at the next reading; a folder that appears in a known profile waits
  for the next measure. The items appear after the first measure.
- The budget is checked between entries. A call that blocks (a disk that stops answering) holds
  the measure: when no measure has ended for the interval, the budget and one more minute, every
  folder item becomes `unknown`, "Not measured lately". The same happens when no measure can
  start.
- A folder measure adds the sizes of everything below it, as `ls -l` shows them, with `lstat`. It
  never follows a link and never enters another file system mounted inside.
- **A measure cut short** (time out, or a part that cannot be listed) is a lower bound: "At least
  {size}" when it already passes a threshold, else `unknown`, never `ok`. A part below the folder
  that cannot be listed gives no anomaly; the folder itself does.
- The skills journal counts without the snapshot folder: it grows by itself.
- Without an exit log or a delivery queue, there is no item. A start line or a delivery date that
  cannot be read gives an anomaly and makes the count a lower bound, `unknown` under the
  thresholds. The log only grows: a line that cannot be read, followed by a readable line dated
  before the last hour, is older than the period and is ignored. At most 1,000 waiting deliveries
  are read, the oldest first.
- A job folder is named only if it looks like a job identifier, a log file only if its name is
  plain. Otherwise the text says "one job" or names no file.
- **Limit:** on a network disk that stops answering, a measure can block. The time limit of each
  sensor bounds the pass, not the blocked call.

## Thresholds

They are in `stetho/modules/weaknesses/rules.yaml`. Where Hermes has its own threshold, it is the
default. Each can be changed in `stetho.yaml`, under `modules.weaknesses.overrides`; an unknown
name, a value too large or an inconsistent pair stops STETHO at start.

| Check | `warn` | `critical` |
| --- | --- | --- |
| Disk | Less than 512 MiB free, or 85 % used and less than 4 GiB free | Less than 256 MiB free, or 95 % used and less than 1 GiB free |
| Memory | Less than 128 MiB or 15 % available | Less than 64 MiB or 5 % available |
| File system | — | A network type: NFS, CIFS, SMB, SSHFS, 9p, Ceph, GlusterFS |
| `state.db` | More than 1 GiB | More than 4 GiB |
| `-wal` | More than 64 MiB (Hermes) | More than 256 MiB (STETHO) |
| Job file | — | Its owner differs from that of its folder, or cannot read it |
| Job outputs | More than 1 GiB, or more than 60 files for one job (Hermes keeps 50) | More than 5 GiB |
| Skills backups | More than 1 GiB, or journal over 200 MiB | More than 5 GiB, both together |
| `sessions/` | More than 2 GiB | More than 10 GiB |
| `logs/` | More than 500 MiB | More than 2 GiB |
| Other folders | More than 2 GiB | More than 10 GiB |
| Gateway starts in 1 hour | 3 or more | 6 or more |
| Deliveries waiting over 30 min | 5 or more | 20 or more, or the oldest waits over 6 h |

## The card

- Group "Resources". One item per check, as in the table of measures.
- The card has the worst status of its items. Its sentence names the worst item; when all are
  `ok`, it gives the number of checks.
- Each item that is not `ok` says what to do. The texts are in the translation files, not in
  `rules.yaml` as the specification puts it: all user-facing texts live in one place.

## The tab

"Known weaknesses", a tab of the [page](status-page.md#tabs). One line per item of the card:

| Column | Content |
| --- | --- |
| Status | As on the card |
| Check | Its name, and the sentence of the card |
| Value | The number measured, "At least" for a measure cut short, "None" without a number |
| Thresholds | "Warning above …, critical above …" for a single pair of thresholds, else "None": disk, memory, file system and owner, and the checks with a second rule (files per job of the job outputs, journal of the skills backups, age of the oldest waiting delivery) |
| Last 7 days | A small curve, and "+1.2 GiB in 6 d", "No change in …" or "Not enough history yet" |
| Why it is watched | One sentence per kind of check |
| What to do | As on the card |

- **A failed reading** (time out, error) gives no line: the tab then shows the sentence of the
  card, never "Nothing measured yet". The route gives the status, `assessed` and sentence of the
  module for the same reason.
- **A stale report** keeps the last measures, under the warning of the page that it is out of
  date, as the cards do.

The same data is in `GET /api/v1/weaknesses`: one entry per item, with its kind of check, its
profile, value, unit (`bytes` or `count`), thresholds, whether it is complete, the sentence of
why, what to do and the points of its history.

## History

- **Which.** The sizes of `state.db`, of the journals and of the folders, only when the measure
  is complete. Disk and memory change too fast to say much, and counts are not sizes.
- **When.** At most one point per hour and item, kept 7 days. A measure cut short or that
  cannot be made adds no point but keeps the earlier ones on screen. A folder size is dated at
  the reading that shows it, up to 30 minutes after its measure. The growth is only shown: it gives
  no status and no alert (decided 2026-12-03).
- **Where.** `weaknesses-history.json` in `paths.state_dir`, replaced as a whole like the state
  of the alerts. Only item identifiers, dates and numbers. A file that cannot be read is started
  afresh, with a warning in the logs; one that cannot be written leaves the history in memory.
- An item that is no longer measured is forgotten 7 days after its last point.

## Decisions

- **Database size rule.** It appears both here and in [sessions](sessions.md). Each
  module sends its own alert, with a warning that both concern the same database.
- **Thresholds of Hermes first** (2026-12-03): disk, memory and the `-wal` warning copy the code
  of Hermes, so that STETHO and Hermes agree.
- **Sizes in binary units** (KiB, MiB, GiB), with the decimal mark of the language.
- **One function per check** (2026-12-03). The specification describes generic measure types in
  `rules.yaml`, so that a check could be added in YAML only. Each check is code instead, tested on
  its own; `rules.yaml` holds the thresholds and the network file systems.
- **Scan settings and other folders in `rules.yaml`** (2026-12-03). The specification puts the
  list of other folders in the configuration; it lives next to the thresholds instead, so that
  `stetho.yaml` gains no required setting. Each folder is relative to the home of a profile.
- **Cut-short measures as lower bounds** (2026-12-03). The specification shows "incomplete
  measure" instead of a value. A lower bound that already passes a threshold says enough to warn,
  so it keeps its status, with "At least".
- **One log file named** (2026-12-03). The specification lists the 5 largest files of `logs/`.
  The card and the tab name only the largest direct file, and only when the folder is too large.
- **Starts from the exit log only** (2026-12-03). The specification also names
  `state/gateway.lifecycle.json`, which holds only the current life: it adds no count.
- **Starts, not restarts** (2026-12-03). The specification counts restarts. The log records
  starts: a planned stop then a start counts as one, so 3 starts may be 2 restarts. The
  thresholds stay those of the specification; the text says "starts".
- **20 waiting deliveries** (2026-12-03): counted, like the warning, among those that wait for
  more than 30 minutes, as the text of the specification says.
- **NURSE and `restart_loop`.** The specification has NURSE refuse an automatic restart while this
  check warns. It comes with the automatic actions of STETHO.
- **No Kanban workspace yet** (2026-12-03). The specification lists them with the other folders,
  but where Hermes keeps them is not described in [Hermes data](../hermes/README.md). A line in
  `other_dirs` adds them once known.
- **Value and threshold, "why"** (2026-12-03). The specification shows them on each item; they
  are in the tab, and the card stays short. **No "learn more" link:** the specification points to
  one page per check, which does not exist; this page holds what to know.
- **A route that says when** (2026-12-03). The specification gives `GET /api/v1/weaknesses` as a
  plain list. It is an object, `checked_at`, `stale` and `checks`, like the anomalies, so that an
  old or empty list is never read as current.

## Open points

- **Owner of the job file.** The specification compares `cron/jobs.json` to the owner of the data
  folder, or to a user given in the configuration. The code compares it to the owner of its
  `cron` folder. On the installation checked, the job file of the main profile belongs to the root
  of the container (see [permissions](../hermes/permissions.md)): the rule of the specification
  would likely keep it critical. To decide later (2026-12-03).
- **Used share of the disk.** Used space is the total minus the space free for anyone, so the
  blocks kept for root count as used. Not compared with the formula of Hermes.
