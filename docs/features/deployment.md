# Deployment and acceptance

> Status: phase 1, STETHO alone and read-only. NURSE, the Docker proxy and the buttons come in
> later phases.

## Purpose

How to install, check, update and remove the stack next to Hermes. The person who installs runs
every command on the server; nothing here touches Hermes or its Compose project.

## Phases

| Phase | What runs | Condition to go on |
| --- | --- | --- |
| 1 | STETHO, read-only, without alerts | The page shows the real state of Hermes |
| 2 | Discord alerts: the webhook is set in `stetho.yaml` | A test incident sends one alert |
| 3 | NURSE with `manual_actions = false`: it publishes its catalogue, runs nothing | STETHO shows the catalogue |
| 4 | The buttons: `manual_actions = true` | A manual restart is proven |

Automatic actions stay off. They need STETHO's decision logic, which is not written yet.

## Decisions

- **Testing on the real installation.** There is no test Hermes. On 2026-12-03 the user decided
  to accept the stack on the Hermes in use, phase by phase, starting read-only. The person who
  installs runs every command; development and automated tests still use made-up data only.
- **Container user.** STETHO runs as the root user **of its container**, with every capability
  dropped but `DAC_READ_SEARCH`. With rootless Docker, that user is the account that owns Docker
  on the server, not the root of the server. On the installation checked on 2026-12-03,
  `cron/jobs.json` and the ticker markers belong to the root of the Hermes container, while the
  cron files of a profile and `state.db` belong to its `hermes` user, all with mode `0600`; see
  [file access](../hermes/permissions.md#owners-seen-on-an-installation). `DAC_READ_SEARCH`
  lets STETHO read files whatever their owner, within the user namespace of rootless Docker:
  only files owned by the account that owns Docker or by its subordinate IDs, which covers
  every Hermes file. It gives no right to write, and the mount stays read-only. Decided on
  2026-12-03, after the profile cron files proved unreadable without it.
  **This needs rootless Docker, the same daemon as Hermes:** only then are the root of the
  Hermes container and the root of the STETHO container the same unprivileged account. With
  Docker run by the root of the server, the root of the container is that root, and the choice
  must be reviewed.
- **Whole data folder, read-only: accepted risk.** Hermes replaces `gateway_state.json` and
  `cron/jobs.json` by renaming a new file over the old one. A Docker mount of one file keeps the
  old one, so the folder itself is mounted, read-only. **STETHO can then read every file of the
  folder**, with the capability above, Hermes's own `.env` and `auth.json` and secrets that
  other tools left there included. Accepted on 2026-12-03. STETHO reads only the fields it
  needs and never shows the content of a file. See [security](security.md#decisions).
- **Read-only mount, proven before use.** The Hermes data is mounted read-only, and an
  acceptance check proves it. Opened with `mode=ro` on a folder it may write, SQLite could
  create or change the `-wal` and `-shm` files of Hermes.
- **Reverse proxy on another machine.** When the reverse proxy runs on another machine of the
  internal network, STETHO must be published on the internal address of the server instead of
  `127.0.0.1`. Every machine of that network can then reach it without the proxy, so
  `auth.password` is **mandatory**, and the proxy does not add its own password in front of it.
  Decided on 2026-12-03. Two risks follow, accepted: see [security](security.md#decisions).
  STETHO only warns at startup when the password is empty; it does not refuse.
- **Under a sub-path.** The page uses relative links only, so it can be served under a path such
  as `/stetho/`, provided the proxy removes that prefix and keeps the trailing slash.

## Prerequisites

- Docker with Compose v2, **rootless**, the same daemon as Hermes. `docker info --format
  '{{.SecurityOptions}}'` must list `name=rootless`.
- For the CPU limit, the `cpu` controller delegated to the account:
  `cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers`
  must list `cpu`. Granting it needs the root of the server; otherwise remove the `cpus` line
  from `deploy/compose.yaml`, and the container runs without a CPU limit.
- The path of the Hermes data folder, as mounted in the Hermes container (`/opt/data` there).
- A copy of this repository on the server, outside the Hermes folders.

## Phase 1: install STETHO

From the copy of the repository on the server:

1. Create the local files from the examples. Neither is ever committed:

   ```sh
   cp config/stetho.example.yaml config/stetho.yaml
   cp deploy/compose.example.yaml deploy/compose.yaml
   chmod 600 config/stetho.yaml
   mkdir -p deploy/data/stetho-state deploy/data/prescriptions deploy/data/results
   ```

2. Edit `config/stetho.yaml`:
   - `language` and `timezone`;
   - `auth.password`: at least 16 characters, mandatory when the proxy runs on another machine;
   - `server.allowed_hosts`: keep `localhost` and `127.0.0.1` for the health check, and add the
     host name that the proxy sends;
   - `alerts.discord.webhook_url`: leave empty in phase 1.

3. Edit `deploy/compose.yaml`, at the lines marked `CHANGE`: the Hermes data folder, and the
   address on which the port is published.

4. Build and start, then follow the log:

   ```sh
   cd deploy
   docker compose config -q
   docker compose up -d --build
   docker compose ps
   docker compose logs --tail 50 stetho
   ```

5. Run the [acceptance checks of phase 1](#acceptance-of-phase-1).

## Reverse proxy

The proxy must pass the `Host` that STETHO allows, keep the path below the prefix, and never
answer for STETHO. An nginx example for a sub-path, with STETHO's own password:

```nginx
location = /stetho { return 301 /stetho/; }
location /stetho/ {
    auth_basic off;                  # STETHO asks for its own password
    proxy_pass http://<internal address>:8090/;
    proxy_set_header Host $host;     # this name must be in server.allowed_hosts
    proxy_http_version 1.1;
}
```

`auth.requester_header` stays empty: every action is then recorded as `shared`. To fill it, the
proxy must always replace that header, see [who asks](api.md#who-asks).

## Acceptance of phase 1

| Check | Expected |
| --- | --- |
| `docker info --format '{{.SecurityOptions}}'` | Lists `name=rootless` |
| `docker compose ps` | `stetho` is `healthy` |
| The log at startup | No error; a notice that no webhook is set |
| `docker compose exec stetho id` | `uid=0(root)` |
| `docker inspect stetho-nurse-stetho-1 --format '{{.HostConfig.CapDrop}} {{.HostConfig.CapAdd}} {{.HostConfig.ReadonlyRootfs}}'` | `[ALL] [CAP_DAC_READ_SEARCH] true` |
| `docker inspect stetho-nurse-stetho-1 --format '{{range .Mounts}}{{.Destination}} rw={{.RW}} {{end}}'` | `/hermes rw=false` |
| From another machine, straight to `<internal address>:8090` with an allowed `Host`, without password | 401 |
| The page through the proxy, without password | 401 |
| The page through the proxy, with the password | The gateway, platforms, scheduler, cron jobs and Kanban cards |
| A card against what Hermes shows | The same state, for example the gateway running |
| Scheduler and cron job cards | No `source_unreadable` anomaly, profiles included: otherwise the capability is missing |
| Cards that read SQLite (Kanban, cron incidents) | Not `unknown` with `source_unreadable`: see [to check](#to-check) |

## Update and removal

- **Update:** `git pull`, then `docker compose up -d --build` in `deploy/`.
- **Stop:** `docker compose down` in `deploy/`. Hermes is not affected.
- **Removal:** `docker compose down --rmi all`, which removes only the image of STETHO, then delete `deploy/data/` and the local
  configuration files. Nothing is left in the Hermes folders.

## To check

- **Read-only SQLite on a real read-only mount.** Not verified yet: see
  [file access](../hermes/permissions.md#consequence-2-modero-does-not-always-work). A failure
  shows on the card concerned only.
- **Shared group of the exchanged files** (phase 3). STETHO writes requests, and NURSE results,
  with mode 0640: each can read the files of the other only if they get the shared group, as its
  primary group or through a `setgid` folder. Otherwise NURSE treats a request as invalid and
  deletes it. **Not tried.**
