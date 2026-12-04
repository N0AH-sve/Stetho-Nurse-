# Deployment and acceptance

> Status: phases 1, 2 and 3 accepted on 2026-12-03. Phase 4: the buttons are on, but **not
> accepted**. Its proof restarts the gateway, which waits for a maintenance window: see
> [phase 4](#phase-4-turn-the-buttons-on).

## Purpose

How to install, check, update and remove the stack next to Hermes. The person who installs runs
every command on the server; nothing here touches Hermes or its Compose project.

## Phases

| Phase | What runs | Condition to go on |
| --- | --- | --- |
| 1 | STETHO, read-only, without alerts | The page shows the real state of Hermes |
| 2 | Discord alerts: the webhook is set in `stetho.yaml` | A test incident sends one alert |
| 3 | NURSE with `manual_actions = false`: it publishes its catalogue summary, runs nothing | STETHO reads the summary and the log of actions; the proxy refuses what it must |
| 4 | The buttons: `manual_actions = true` | A manual restart is proven, during a maintenance window |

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
- **Users of phase 3.** NURSE and the Docker proxy also run as the root of their containers,
  with every capability dropped; with rootless Docker, the same account as STETHO. NURSE then
  reads the files that the root of the Hermes container owns, such as `cron/jobs.json`, and acts
  on the main profile only. STETHO writes requests and NURSE results with mode `0640`: one owner,
  so no shared group is needed. The services are kept apart by their mounts: STETHO sees neither
  the catalogue, nor the private folder of NURSE, nor the proxy, and reads the results without
  write access. The commands in Hermes run as the user that the catalogue gives, never as root.
  The proxy is the owner of the socket. Decided on 2026-12-03.
- **Docker proxy: HAProxy.** The official image, pinned by digest, with a configuration of this
  repository: the four calls of NURSE, as a method and an anchored path, no query string,
  everything else refused with 403. Creating a command and restarting are limited to the Hermes
  container; starting and reading a command name only its identifier, not the container. It shares with NURSE an
  internal network that has no way out; NURSE has no other network and publishes no port.
  Decided on 2026-12-03.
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
   address on which the port is published. Delete the `nurse` and `docker-proxy` services and the
   `networks` section: their files do not exist yet, and phase 3 adds them back.

4. Build and start, then follow the log:

   ```sh
   cd deploy
   docker compose config -q
   docker compose up -d --build
   docker compose ps
   docker compose logs --tail 50 stetho
   ```

5. Run the [acceptance checks of phase 1](#acceptance-of-phase-1).

## Phase 3: install NURSE

NURSE starts with `manual_actions = false`: it checks and refuses every request, publishes its
catalogue summary, and builds nothing that calls Docker. From the copy of the repository:

1. Create the local files from the examples. None is ever committed:

   ```sh
   cp config/nurse.example.toml config/nurse.toml
   cp config/actions.example.toml config/actions.toml
   cp deploy/docker-proxy/haproxy.example.cfg deploy/docker-proxy/haproxy.cfg
   mkdir -p deploy/data/nurse-log
   ```

2. Edit `config/nurse.toml`: `hermes.container`, the name of the Hermes container as
   `docker ps` shows it. Keep `manual_actions = false` and `auto_actions = false`.

3. Edit `deploy/docker-proxy/haproxy.cfg` at the line marked `CHANGE`: the same container name.

4. In `deploy/compose.yaml`, copy the `nurse` and `docker-proxy` services and the `networks`
   section from the example, and change the lines marked `CHANGE`: the Hermes data folder and the
   Docker socket.

5. Check the proxy configuration, then build and start:

   ```sh
   cd deploy
   docker compose config -q
   docker compose run --rm --no-deps docker-proxy haproxy -c -f /usr/local/etc/haproxy/haproxy.cfg
   docker compose up -d --build
   docker compose ps
   docker compose logs --tail 50 nurse docker-proxy
   ```

6. Run the [acceptance checks of phase 3](#acceptance-of-phase-3).

## Phase 4: turn the buttons on

NURSE then runs the actions of its catalogue when a person asks. Automatic actions stay off.

1. **The gateway intent.** `RESTART_GATEWAY` is refused as `not_relevant` while
   `gateway_state.json` records `desired_state: stopped`, which the gateway card shows as
   "running, recorded as stopped". Seen on 2026-12-03. Only the person who installs decides to
   change it, since it changes Hermes; then:

   ```sh
   docker exec -u hermes <container> hermes gateway start
   ```

   On a running gateway this starts nothing: the service is already up. It records the intent
   `running`, so that a restart of the container starts the gateway again. The gateway card
   must then be `ok`.

2. Edit `config/nurse.toml`: `manual_actions = true`. Keep `auto_actions = false`. NURSE reads it
   at startup only:

   ```sh
   cd deploy
   docker compose restart nurse
   docker compose logs --tail 50 nurse
   ```

3. Run the [acceptance checks of phase 4](#acceptance-of-phase-4) that restart nothing.

**No restart outside a maintenance window.** On 2026-12-04 the user decided that the Hermes in
use must not be restarted for a test. The buttons are turned on without proof; the restart is
proven later, during a window that the user chooses. `RESTART_GATEWAY` and `RESTART_CONTAINER`
stay in the catalogue, for a real failure of the gateway.

**Asking from the server, during the window.** A running gateway has no button: the page offers one only for a
problem. The restart is then asked through the API, from the server, with the password of
STETHO kept out of the command line and of the shell history. `A` is the address on which the
port is published; `Host: localhost` must stay in `server.allowed_hosts`:

```sh
A=<internal address>
N=$(mktemp) && chmod 600 "$N"
read -rs P && printf 'machine %s login x password %s\n' "$A" "$P" > "$N"; unset P
S() { curl -sS --netrc-file "$N" -H 'Host: localhost' "$@"; }
T=$(S "http://$A:8090/api/v1/csrf-token" | sed -n 's/.*"token": *"\([^"]*\)".*/\1/p')
S -H "X-CSRF-Token: $T" -H 'Content-Type: application/json' \
  -d '{"action":"RESTART_GATEWAY"}' "http://$A:8090/api/v1/prescriptions"
# {"rx_id":"rx-...","status":"queued"}; then, every 30 s until the status changes:
S "http://$A:8090/api/v1/prescriptions/rx-..."
rm -f "$N"
```

**Risk.** A restart sends `SIGTERM` to the gateway. Whether the image starts it again after a
clean exit is [unverified](../hermes/commands.md#a-stopped-gateway-is-not-started). If the
gateway stays down, `hermes gateway start` as above brings it up.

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

## Acceptance of phase 3

The calls below go through the proxy from the NURSE container. They change nothing: an allowed
call names an `exec` that does not exist, and Docker answers 404.

| Check | Expected |
| --- | --- |
| `docker compose ps` | `nurse` is `healthy`, `docker-proxy` is up |
| The log of NURSE | A warning that `manual_actions` is false, no error |
| `docker inspect stetho-nurse-nurse-1 --format '{{.HostConfig.CapDrop}} {{.HostConfig.CapAdd}} {{.HostConfig.ReadonlyRootfs}}'` | `[ALL] [] true` |
| `docker inspect stetho-nurse-nurse-1 --format '{{range .Mounts}}{{.Destination}} rw={{.RW}} {{end}}'` | `/hermes`, `/config/nurse.toml` and `/config/actions.toml` with `rw=false` |
| `docker compose exec nurse python -c "import urllib.request as u; u.urlopen('http://docker-proxy:2375/exec/' + '0' * 64 + '/json')"` | `HTTP Error 404`: allowed, and refused by Docker |
| The same with `/info`, `/containers/json`, then the first path followed by `?x` | `HTTP Error 403`: refused by the proxy |
| `docker compose exec nurse python -c "import urllib.request as u; u.urlopen(u.Request('http://docker-proxy:2375/containers/<container>/exec', b'{}', {'Content-Type': 'application/json'}))"`, with the name of `nurse.toml` | `HTTP Error 400`: the name of `haproxy.cfg` matches, and Docker refuses a command without content; nothing is created |
| `docker compose exec stetho python -c "import socket; socket.getaddrinfo('docker-proxy', 2375)"` | Fails: STETHO cannot reach the proxy |
| `docker compose exec nurse python -c "import urllib.request as u; u.urlopen('https://example.com', timeout=5)"` | Fails: NURSE has no way out |
| The page of STETHO | The last actions are no longer unavailable; no button |

## Acceptance of phase 4

Without restart:

| Check | Expected |
| --- | --- |
| The gateway card | `ok`: running, intent `running` |
| The log of NURSE | No warning that `manual_actions` is false, no error |
| The page | The cards with a problem show their buttons; the last actions are listed |

During a maintenance window:

| Check | Expected |
| --- | --- |
| A `RESTART_GATEWAY` request | 202 with `queued` |
| Its result, within 5 minutes | `done`: NURSE [proved the restart](actions.md#proofs-of-effect), a new `pid` or `start_time` |
| The gateway card, after | `ok` |
| A second request less than 120 s later | Result `refused` with `too_soon` |
| The last actions on the page | Both requests, asked by `shared` |

A result `unverified`, `failed` or `timeout` fails the phase: check the gateway, start it by hand
if it is down, and keep the result for analysis.

## Update and removal

- **Update:** `git pull`, then `docker compose up -d --build` in `deploy/`.
- **Stop:** `docker compose down` in `deploy/`. Hermes is not affected.
- **Removal:** `docker compose down --rmi all`, which removes only the images of this project,
  then delete `deploy/data/` and the local configuration files. Nothing is left in the Hermes folders.

## To check

- **Read-only SQLite on a real read-only mount.** Not verified yet: see
  [file access](../hermes/permissions.md#consequence-2-modero-does-not-always-work). A failure
  shows on the card concerned only.
- **The proxy on a read-only root file system,** as the root of its container: **not tried**.
  The acceptance checks above show it. The proxy has no health check: `docker compose ps` shows
  it up, not working.
- **What NURSE reads without capability** (phase 4): the owners and modes of the `-wal` and
  `-shm` files of `cron/executions.db`. If they belong to the `hermes` user with mode `0600`,
  NURSE refuses every request on a job as unreadable.
- **The user of the actions** (phase 4). On the installation seen on 2026-12-04 the gateway
  runs as the root of the Hermes container, which writes `config.yaml` and `cron/jobs.json` for
  root only, again at each tick. The `hermes` user of the catalogue can restart the gateway, but
  cannot read the configuration nor write the jobs: the job buttons are expected to fail, not
  to run a job. The buttons are on anyway, decided on 2026-12-04; the user of the actions is
  to be reviewed.
- **The output of a command through the proxy** (phase 4): **unverified**, see
  [actions](actions.md#docker-client).
