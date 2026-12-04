# Status page

> Status: implemented for the `gateway`, `platforms`, `scheduler`, `cron_jobs`, `kanban` and
> `weaknesses` modules, with the [buttons of their actions](#actions), the
> [Actions tab](#actions-tab), the [log of the actions](#log-of-the-actions) and the [tabs](#tabs). The Sessions tab comes with its
> step. The script was **never tried behind a real proxy.**

## Purpose

Gives a non-developer the state of Hermes and what to do about it.

## Content

The page is at the root address of STETHO.

| Part | Content |
| --- | --- |
| Banner | Sentence of the overall state, the status in words, and when the last reading was made |
| Tabs | "State" (problems, cards, anomalies), "Actions", "Known weaknesses" when the module is on, "Last actions" |
| Problems | One line per problem, from the most to the least severe: status, source, problem, what to do and its buttons. Shown only when there is a problem |
| Cards | One per sensor: status, title, group, sentence, what to do, one block per item with a problem, then details that fold, with one block per other item |
| Anomalies | "Anomalies (n)", folded: module, source, code, sentence, received and expected values, first and last time seen, count. Shown only when there is one |
| Last actions | In its tab: "Last actions (n)", folded: the [log of the actions](#log-of-the-actions). Always there |

- **Problems.** Failing items are listed instead of the card that sums them up. A card that is
  more severe than its items is listed too. A column title sorts the list; a second click
  reverses it.
- **Not assessed.** What was [not assessed](probe.md#result-format) is not listed among the
  problems. Its pill is grey and says "Not assessed".
- **Colours.** Banner: green for `ok`, orange for `warn` and `unknown`, red for `critical`. A
  card pill is grey for `unknown` and `info`. A status is always written in words too.
- **Times.** The last reading and the anomalies show how long ago, with the exact date in the
  time zone of the installation on hover. The durations inside sentences are plain text.
- **Items with a problem** (`critical`, `warn` or `unknown`, assessed) are shown on their card,
  from the most to the least severe, so that their buttons are in sight. The others, and those
  not assessed, are folded in the details. A card with hundreds of jobs then shows only those
  that fail. Decided on 2026-12-03, after the first use on a real installation.
- **Buttons.** On the cards and their elements, and the same ones again on the matching line of
  the table of problems, under what to do. Each copy has its own key, so that the focus and the
  line of a request follow the copy that was used. Decided on 2026-12-03.
- **Cards.** One generic card serves every module, since all results have the same format.

## Tabs

- **Links.** Each tab is a link to its part of the page (`#tab-state`, `#tab-tools`,
  `#tab-weaknesses`, `#tab-log`). The script shows the chosen one and hides the others; the address keeps the
  choice, and a refresh keeps it too. The tab shown has `aria-current`, and is written in bold,
  not only with a colour.
- **Without the script**, every part stays shown one after the other, and the tabs are links
  within the page. The banner and the lines of the requests stay above the tabs.
- Decided on 2026-12-03, with the [known weaknesses](weaknesses.md#the-tab): real tabs rather
  than parts one after the other.

## Actions tab

The actions that apply to the whole of Hermes, offered whatever the diagnosis, so that a person
can restart the gateway or the container of Hermes when the cards see nothing wrong. Decided on
2026-12-04.

- **Which actions.** Every action of the [summary of NURSE](actions.md#catalogue-summary) that
  needs no target, in its order: today `RESTART_GATEWAY` and `RESTART_CONTAINER`. One added
  later to the catalogue without target shows up by itself.
- **Context.** Above the table, the gateway card: its pill and its sentence. Absent when the
  module is off.
- **Table.** One line per action: its label, its last run in the log of NURSE (how long ago and
  the result in words, "Not in the log of NURSE", or "Unknown" when the log cannot be read) and
  its button. Only a request that started counts: a refused one never ran. **Limits:** the log
  keeps the last 80 actions, so an older run is no longer found, and an action that is running
  is listed only once it ends.
- **Buttons.** The same as on the cards: confirmation, warning for a restart, countdown, line of
  the request. The subject named in the dialog is Hermes, from this tab.
- **No button** without a [sound and recent summary](api.md#when-nurse-cannot-run-actions), on
  outdated data, or before the first reading: a sentence says why instead. After a failed
  refresh the buttons are hidden, and the banner says why.
- **NURSE decides, not the diagnosis.** The buttons stay offered while the gateway records the
  intent `stopped`, unlike on the cards; see [gateway](gateway.md#rules). NURSE refuses a
  restart as `not_relevant` in that case, and as `too_soon` within 120 s of the last one,
  through the `gateway_restarted` check of the catalogue. Decided on 2026-12-04: an action
  without target added to the catalogue with another check would not be refused for a
  deliberate stop.

## Actions

- **Which buttons.** On the cards, an action that the diagnosis offers and that the
  [summary of NURSE](actions.md#catalogue-summary) lists, with its label in the language of the
  installation, or in English. No button without a summary that is [sound and
  recent](api.md#when-nurse-cannot-run-actions), nor on a stale report. An action that needs a
  target has a button only on an element that gives one, such as a [job](cron-jobs.md#actions);
  the request then names it.
- **Countdown.** While a restart would be refused as too soon, its buttons are disabled and show
  the seconds left, counted from the time the page arrived, whatever the clock of the browser.
  NURSE stays the one that decides.
- **Confirmation.** A click opens a dialog of the page: the action, the card or element that
  offers it, for a restart that Hermes will be interrupted a moment, for `RERUN_JOB` that the whole
  job runs again, and that NURSE checks the request again. Cancel has the focus, and Escape cancels. Nothing is sent before the
  confirmation. Screen readers get the warning as the description of the dialog.
- **A confirmation does not outlive its button.** If a refresh, successful or not, leaves the
  button absent, hidden or counting down, the dialog closes and a line says that nothing was
  sent. This is checked again just before the sending. **Limit:** between two readings, up to
  30 s apart, the page cannot know that Hermes changed.
- **No confirmation by accident.** The second click of a double click, and any click during the
  first 0.6 s of the dialog, do not confirm.
- **Focus.** When the dialog closes, or a refresh replaces, disables or hides a button that has
  the focus, the focus stays on that button if it can take it, and else goes to the line of its
  request. **Limit:** without a line, such as for a button that someone else's restart disables,
  it goes to the page.
- **Requests.** At the top of the page, one line for each request of this tab: sent, then the
  result, with the reason of a refusal. It is outside what a refresh replaces. The request is
  sent once, never again; its result is asked every 2 s while it is `queued`. A failed reading
  or an answer that is not a result, is tried again, less and less often, down to every 30 s. The page is read again 3 s after the
  sending, once NURSE had time to start a restart, and at the end of the request; if a reading is
  in progress, another one follows it. While a request is being sent, the buttons are greyed. A
  line is rewritten only when its words change.
- **In sight.** A new line scrolls the page to itself when it is out of sight. Later changes of
  the line do not move the page.
- **Words.** "Not sent" is said only when the token could not be read, or for an error of STETHO
  that proves that nothing was written: its known code with its expected status. Any other answer,
  such as an error of a proxy or `internal_error`, and no answer, say that the request **may have
  been sent** and to check before trying again. Once accepted, a result that cannot be read is
  said to be that of a sent request.
- **Limits.** A reload of the page forgets the lines, although the actions go on. A countdown can lag in a hidden tab until the next refresh.

## Log of the actions

The [public log of NURSE](actions.md#state-results-and-journal), at the bottom of the page: the
last actions and refused requests, 100 at most, in the order of NURSE, the most recent first.

| Column | Content |
| --- | --- |
| Date | When the request ended: how long ago, with the exact date on hover |
| Action | The label in the [summary of NURSE](actions.md#catalogue-summary), or the code when it gives none, for example while actions are disabled. "Unreadable request" when NURSE could not read one |
| Target | Its identifier, or nothing |
| Asked by | The [requester](api.md#who-asks) |
| Result | The result in words, with the reason of a refusal, **told in the past**: these texts are not those of a request being followed, which speak of the present. The output of a command is not shown |

- **Never empty by mistake.** A log that is missing, unreadable or not exactly as in the contract
  is said **unavailable**, and that this does not mean there was no action. One wrong entry hides
  the whole log. A readable empty log says that there is none yet.
- A refresh keeps the section open and its horizontal position. On a narrow screen the table
  scrolls sideways. The keyboard can reach the table to scroll it, and keeps its focus there
  across a refresh.
- **Limits.** The page cannot tell an old log, which may even say that there is no action yet:
  NURSE stopped, its state unusable, or its log file alone impossible to write all leave the
  last one, even once a newer result is written. A running action is not listed before it ends. After a failed refresh, the log
  keeps its words, under the warning. A date that cannot be shown is left blank.

## Rendering and refresh

The server renders the whole page (`stetho/web/page.py` prepares it, `templates/status.html`
presents it), with automatic escaping. The page does not use the API.

Every 30 seconds, and when the tab becomes visible again, `static/page.js` fetches the page,
reads it with `DOMParser` and swaps its content, without `innerHTML`. What the reader opened,
the sort order, the horizontal position of the tables and the keyboard focus on a column title or
a fold are kept, without moving the page. Selected text is not kept. Only a page that carries the
mark of STETHO is accepted.

- **Failed refresh.** After an error, a refusal, an unexpected page or 10 seconds without an
  answer, a warning is shown, the banner turns orange and says that the data is out of date, and
  the pills turn grey and say "Unknown", so that old data does not look healthy. The buttons are
  hidden and an open confirmation is closed. The other sentences stay. The warning stays at the
  top of the screen while scrolling. A later success removes all of this.
- **Stale report.** The server itself shows it as [out of date](api.md#reading-routes).
- **Script not running.** The page shows a notice that only the script hides: it stays without
  JavaScript, or when the script cannot be loaded or read. No button is then shown.
  **Limits:** the notice can flash while a page loads. When the reader comes back to a tab, the
  old state stays unmarked until the new page arrives, for 10 seconds at most. A browser that
  pauses the timer of a hidden tab updates it when the tab is shown again.

## Behind a reverse proxy

All addresses are relative. The proxy is expected to remove its prefix, such as `/stetho/`, and
the address to end with `/`. **To check at deployment.**

## Phone and accessibility

On a narrow screen each problem becomes a block and the cards take one column. Controls work with
the keyboard, with a visible focus.

## Tests

`tests/stetho/test_page.py` covers what the server renders: states, escaping, stale reports,
problems, static files and their protection, and `test_page_actions.py` the buttons, the
countdown and the texts given to the script. `test_page_log.py` covers the log. They only read
the script.

**The script has no automated test.** It was checked by hand in headless Chrome on made-up data:
sorting, refresh keeping the open parts, sort, focus and scroll positions, the warning after a
network error, a 401 or another page, even one with a `content` element, its place while
scrolling, the return to normal, and a 390 pixel wide screen. On 2026-11-30, with the real
reception of NURSE and a made-up execution: the notice with and without the script, the dialog,
cancelling, one request for a double click, the countdown, the following of an action and of a
refusal, the texts and hidden buttons offline, the focus kept on a button, and the 390 pixel
screen, where a new line comes into sight from further down. Then, with real mouse events: a
double click over the confirm button, a button withdrawn while the dialog is open, an error of a
proxy, and the focus after a refresh. The log was checked there too: empty, after an action, kept open and in place by a refresh,
unavailable, and on a 390 pixel screen. The other outcomes of a request were not tried. Repeat this after a change of the
script.

## Decisions

- **No problem.** The banner shows a fixed healthy state.
- **Nothing checked.** With no result, or only `info` ones, the overall status is `unknown` and
  the banner says that nothing could be checked. See [statuses](probe.md#statuses).
- **Problems.** They are listed from the most to the least severe: `critical`, `warn`, then
  `unknown`. The banner shows the most severe one; `unknown` is orange and `info` does not count.
- **Sorting.** The user can sort problems, for example by problem, source or solution.
- **Languages.** French, English and Spanish, chosen at installation. English is the default.
- **One rendering**, on the server, rather than a second one in the script from the API.
- **No Node.js** and no automated test of the script.
- **Buttons,** 2026-11-30. In the cards and elements only, with a confirmation that names the
  action and what offers it, and warns that a restart interrupts Hermes. The result stays on
  the page. After a failed refresh, the banner and the pills change their words. A notice stays
  until the script hides it.
- **Log of the actions,** 2026-11-30. A folded section at the bottom, with the whole public log
  of NURSE, actions and refusals, and the columns above.
- **Countdown between restarts,** with the action buttons: while NURSE would refuse a restart as
  [too soon](actions.md#catalogue-summary), the page shows the time left.
