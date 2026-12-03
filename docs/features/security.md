# Security

> Status: to be written.

## Purpose

Describes the rights of each component, secrets handling and the remaining risks.

## Planned content

- Threat model and trust boundaries
- Container hardening and Docker proxy rules
- Authentication
- Secret masking

## Decisions

- **Accepted risk: Docker request bodies.** The proxy filters method and path, not request
  bodies. A compromised NURSE could ask for a privileged or root `exec` in the Hermes container,
  which may lead to the host. No body filter is added.
- **Outbound traffic.** STETHO's outbound traffic is not restricted.
- **Accepted risk: secret files readable by STETHO.** STETHO mounts the whole Hermes data
  folder read-only, since the files it watches are replaced by renaming and cannot be mounted
  one by one. It can then read every file of that folder that its user may read, Hermes's
  `.env` and `auth.json` and secrets left there by other tools included. Its outbound traffic is
  not restricted, so a compromised STETHO could send them out. Accepted on 2026-12-03, to test on
  the real installation quickly; a separate reader with the Hermes UID would remove it. See
  [deployment](deployment.md#decisions).
- **Data access.** Check on the server that STETHO and NURSE can read the data they need,
  including the job list and the SQLite databases.
- **Two sources of user names.** The name of the person requesting an action comes from the
  reverse proxy. The names shown for conversations come from `state.db`; they are display data
  and never identify who requests an action.
- **Shared proxy account.** Users share one account on the reverse proxy. The requester recorded
  for an action is that account: the log cannot tell people apart. Identifying them through
  Discord is considered too complicated.
- **Source of the requester name.** The header named by `auth.requester_header`, which the
  reverse proxy must always replace; without it, `shared`. See [who asks](api.md#who-asks).
  Decided on 2026-11-30. The HTTP Basic user name stays ignored.
- **Access to STETHO.** It goes through the reverse proxy. When the proxy runs on the same
  machine, the port is bound to `127.0.0.1` only, and a STETHO password (`auth.password`) is set
  if other users or programs on the server are not trusted. When the proxy runs on another
  machine, the port is bound to the internal address and the password is mandatory. See
  [deployment](deployment.md#decisions).
- **Web protections.** Host names, password, methods, headers, errors and log are described with
  the [HTTP API](api.md#security).
- **Secrets in configuration.** Secrets live in the local configuration files. These are never
  committed, are mounted read-only and are readable only by the administrator and the service
  that needs them. Each service gets only its own file.

## Open points

- **Access to owner-only files.** Several monitored files are readable by their owner only,
  which conflicts with keeping secret files out of reach. Settled for now by the accepted risk
  above; `state.db`, needed by the sessions module, belongs to another user and is still open.
  See [file access](../hermes/permissions.md#consequence-1-a-separate-user-cannot-read-the-data).
- **Read-only SQLite access.** `mode=ro` fails on some idle databases. See
  [file access](../hermes/permissions.md#consequence-2-modero-does-not-always-work).
