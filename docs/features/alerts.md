# Alerts

> Status: implemented. A first message reached a real Discord webhook on 2026-12-03, at the
> acceptance of phase 2 of the [deployment](deployment.md#phases).

## Purpose

Sends one message per incident, and one when it is resolved.

## Behaviour

`stetho/alerts/` follows each report of the [probe](probe.md) in a thread of its own, so that a
slow channel never slows the readings. Only the latest report counts. **Without a webhook, STETHO
says so in its log and follows nothing.**

### What is followed

Each card, and each element of a card (a platform, a job, a task, a profile). The element says
what the card says: a problem that an element explains is told once, for the element.

| Level | Statuses | Alert |
| --- | --- | --- |
| 3 | `critical` | Yes |
| 2 | `warn` | Yes |
| 1 | `unknown`, assessed | Yes, after 10 minutes in a row |
| 0 | `ok`, `info` | Never |
| None | Not assessed | Says nothing: neither a problem nor an end |

The 10 minutes are fixed in the code: without them STETHO, blind, would stay mute.

### Incidents

- **Opening.** A `warn` or `critical` state must last `alerts.debounce_checks` readings in a row,
  2 by default. One better reading in between restarts the count.
- **Worse.** A state that gets worse, such as `warn` then `critical`, or `unknown` then `warn`, is
  told again after as many readings. A better state is not told, and a level that was told is not
  told again.
- **End.** After as many readings without a problem, `Resolved`, with the duration since the first
  reading. A reading that cannot be checked neither ends an incident nor adds to it.
- **Gone.** An element that is no longer in a card that can list it is told as **no longer
  followed**, not resolved. Nothing is told while the card cannot be checked or is not assessed.
  A card that disappears, because its module was turned off, is told the same way.
- **Grouped.** What one reading gives goes in as few messages as fit in 1900 characters. At most 5
  go out at each reading; the others wait for the next one.
- **A card that an element explains.** When an element takes over the problem of a card, the card
  is dropped silently: it is not "no longer followed".
- **Hermes already alerted.** With `alerts.skip_if_hermes_already_alerted`, a job that failed and
  has an open incident that Hermes [already told](cron-jobs.md#incidents-of-hermes) is followed
  without a message, and its end is not told. Its other problems are told.

### Messages

A message holds the **texts of STETHO** and the **names shown for what is followed**: the title
of the card, then the label of the element, such as a job identifier, a task identifier, the label
of a profile or the one that `job_labels` gives. It holds no detail of a card, no error text and no
address of the server. The advice is the one of the page. The language is that of the
installation.

Nothing in a message can mention anyone: `allowed_mentions` is empty.

### Actions of NURSE

One message for each action that ended, with its result in words, and for a refusal that happened
once the action had started. **Not told:** a request that was refused before it started, and a
request that could not be read. **Never told:** who asked, and what a command printed. The label is
the one of the [summary of NURSE](actions.md#catalogue-summary) when it is recent, else the code.

A refusal of the Docker proxy is told **at once**, whatever else happened.

At the first reading, the log is only noted: nothing that happened before is news. An action that
is only waiting is told once it has ended. At most 100 entries are read each time, so more actions
than that between two readings are missed. A refusal of the proxy is told at the first reading
that sees it in the log.

### What is not told

- **Anomalies, apart from the Docker proxy.** The initial specification also planned a message for
  an anomaly that lasts 2 readings, at most once an hour. The anomalies are on the page, and the
  card of a sensor that cannot read becomes `unknown`, which is told after 10 minutes.
- Any state of a card that is not assessed.

## State

`stetho-alerts.json` in `paths.state_dir`, replaced whole at each reading, with: for each
element, its name, the counts, the worst level told and since when; the messages that could not be
sent; the identifiers of the actions already told. **It holds no text of Hermes.** It is read at
the start, so a restart during an incident tells nothing new.

A file that cannot be read, or cannot be written, is logged by the type of the error. **Limit:**
an unreadable file means that what lasts is told again, and an unwritable one that a restart tells
again what was told.

## Channel

The channel is a separate part (`stetho/alerts/channel.py`). Discord only for now.

- **Webhook.** `alerts.discord.webhook_url` in `stetho.yaml`: empty, or the address that Discord
  gives (`https://discord.com/api/webhooks/<id>/<token>`, or `discordapp.com`). Anything else
  stops STETHO at start, without quoting it: a message must go to nothing else.
- **Sending.** One POST. The limit of 10 s applies to each wait of the connection, **not to the
  call as a whole**: a slow server or name resolution can take longer. No redirection is followed and no proxy of the environment
  is used. The address is a secret: it is never in a log or an error. Only the status code or the
  type of the error is. Whatever else goes wrong in the call, such as an answer that is not HTTP,
  is a failure that may pass.
- **Failures.** A refusal that may pass, such as 429 or 5xx, or no answer, keeps the message in
  the state, and it is sent again at the next reading, in order. Any other refusal drops the
  message, since it would never pass. At most 50 messages wait: the oldest are dropped, and the log says how many.
- **Telegram** can come later; it needs a bot token, used only to send.

## Limits

- **Never tried with Discord.** The format of the request comes from its documentation.
- A message sent just before a crash may be sent again.
- A message can be lost: when the state cannot be saved, when the channel refuses it, or when more
  than 50 wait.
- The 10 minutes of `unknown`, and the grouping, are not settings.
- **No hysteresis beyond the readings:** an element that is bad for 2 readings, good for 2, and so
  on, is told at each change.
- A redirection answer drops the message, as any other refusal.
- A card that stays `unknown` and assessed is told once, not at each reading.

## Acceptance criteria

- A state that lasts is told once; a restart does not tell it again.
- A state that lasts for one reading only is never told.
- The end of an incident is told once.
- No text of Hermes, no requester, no secret and no mention reaches a message.
- A channel that fails neither stops the readings nor loses the order of the messages.

`tests/stetho/test_alerts.py` and `tests/stetho/test_discord.py` cover them.

## Decisions

Decided on 2026-12-01.

- **`unknown` that lasts 10 minutes is told.**
- **A resolved incident needs as many good readings as an opening needs bad ones.**
- **"No longer followed" is not "resolved".**
- **One incident for each element, grouped in a reading.** A card that an element explains is not
  told again.
- **Only STETHO's texts and the names of what is followed.**
- **A job that Hermes already told is not told again.**
- **One message for each ended action, without who asked.** No separate message for anomalies,
  except the Docker proxy, at once.
