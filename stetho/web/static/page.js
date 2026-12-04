// Reloads the page every 30 seconds. The server renders it; this only swaps the content,
// without innerHTML, and keeps what the reader opened or sorted. It also asks for the actions
// and follows them: the dialog and the requests are outside the content that is swapped.
"use strict";

const REFRESH_MS = 30000;
const TIMEOUT_MS = 10000;
const FOLLOW_MS = 2000;
const TAKEN_MS = 3000; // NURSE reads the requests every second
const SLOWEST_MS = 30000; // between two readings of a result that keep failing
// A second click of the gesture that opened the dialog must not confirm it.
const ARM_MS = 600;
const RESULTS = ["queued", "done", "refused", "failed", "timeout", "unexpected", "unverified"];
// The only answers that prove that nothing was written for NURSE: the errors of STETHO.
const NOT_SENT = {
  400: ["invalid_request", "invalid_host"],
  401: ["unauthorized"],
  403: ["cross_site", "csrf_invalid", "requester_unknown"],
  405: ["method_not_allowed"],
  413: ["payload_too_large"],
  415: ["unsupported_media_type"],
  503: ["actions_unavailable"],
};
let asked = null; // the button whose action waits for a confirmation
let openedBy = { key: null, at: 0 }; // the button that opened the dialog, and when
let sending = false;
let sort = { column: "status", descending: false };
let refreshing = false;
let refreshAgain = false;
let tab = null; // the tab shown, kept across refreshes; null: the first one

// Shows one tab and hides the others. Without the script, every part stays shown one after
// the other, and the tabs are plain links to them.
function showTab(name) {
  const links = Array.from(document.querySelectorAll("nav.tabs a[data-tab]"));
  if (!links.some((link) => link.dataset.tab === name)) name = links[0]?.dataset.tab ?? null;
  tab = name;
  links.forEach((link) => {
    if (link.dataset.tab === name) link.setAttribute("aria-current", "true");
    else link.removeAttribute("aria-current");
  });
  document.querySelectorAll("[data-panel]").forEach((panel) => {
    panel.hidden = panel.dataset.panel !== name;
  });
}

function tabOfAddress() {
  const name = location.hash.startsWith("#tab-") ? location.hash.slice(5) : null;
  return name ?? tab;
}

function sortProblems() {
  const table = document.getElementById("problems");
  if (!table) return;
  const headers = Array.from(table.tHead.rows[0].cells);
  const index = headers.findIndex((cell) => cell.querySelector("button").dataset.sort === sort.column);
  const value = (row) => row.cells[index].dataset.sortValue ?? row.cells[index].textContent.trim();
  const rows = Array.from(table.tBodies[0].rows);
  // The order of the server decides between equal rows, whatever was sorted before.
  rows.forEach((row, position) => {
    row.dataset.order ??= String(position);
  });
  rows.sort((a, b) => {
    const order = value(a).localeCompare(value(b), document.documentElement.lang, { numeric: true });
    if (order === 0) return Number(a.dataset.order) - Number(b.dataset.order);
    return sort.descending ? -order : order;
  });
  table.tBodies[0].append(...rows);
  headers.forEach((cell, position) => {
    const direction = sort.descending ? "descending" : "ascending";
    cell.setAttribute("aria-sort", position === index ? direction : "none");
  });
}

// A way to find the focused control again in the new content.
function focusedControl() {
  const element = document.activeElement;
  const action = element?.dataset?.focus;
  if (action) return `button[data-focus="${CSS.escape(action)}"]`;
  if (element?.dataset?.scroll) return `[data-scroll="${CSS.escape(element.dataset.scroll)}"]`;
  if (element?.dataset?.tab) return `nav.tabs a[data-tab="${CSS.escape(element.dataset.tab)}"]`;
  if (element?.dataset?.sort) return `button[data-sort="${element.dataset.sort}"]`;
  const key = element?.tagName === "SUMMARY" ? element.parentElement.dataset.key : undefined;
  return key ? `details[data-key="${CSS.escape(key)}"] > summary` : null;
}

function show(fresh) {
  const current = document.getElementById("content");
  const opened = new Set(
    Array.from(current.querySelectorAll("details[open]"), (element) => element.dataset.key),
  );
  const scrolled = new Map(
    Array.from(current.querySelectorAll("[data-scroll]"), (element) => [
      element.dataset.scroll,
      element.scrollLeft,
    ]),
  );
  const focused = focusedControl();
  const action = document.activeElement?.dataset?.focus;
  const content = document.importNode(fresh, true);
  content.querySelectorAll("details").forEach((element) => {
    element.open = opened.has(element.dataset.key);
  });
  current.replaceWith(content);
  showTab(tab);
  sortProblems();
  startActions();
  content.querySelectorAll("[data-scroll]").forEach((element) => {
    element.scrollLeft = scrolled.get(element.dataset.scroll) ?? 0;
  });
  // Without scrolling: the reader may be far from the focused control.
  if (focused) content.querySelector(focused)?.focus({ preventScroll: true });
  if (action) keepFocus(action);
  checkAsked();
}

// The focus stays on the button while it can take it, else goes to the line of its request.
function keepFocus(key) {
  const button = buttonOf(key);
  if (button && !button.disabled && !button.closest("[data-actions]").hidden) {
    button.focus({ preventScroll: true });
    return;
  }
  document
    .querySelector(`#requests li[data-for="${CSS.escape(key)}"]`)
    ?.focus({ preventScroll: true });
}

function text(name) {
  return document.querySelector(`#texts [data-text="${CSS.escape(name)}"]`)?.textContent ?? "";
}

// Old data must not keep healthy words. The next page that arrives brings the real ones back.
function setOutdated(outdated) {
  document.body.classList.toggle("outdated", outdated);
  document.getElementById("refresh-failed").hidden = !outdated;
  if (!outdated) return;
  const content = document.getElementById("content");
  const title = content.querySelector(".banner h1");
  if (title) title.textContent = text("outdated");
  content.querySelectorAll(".badge, .pill").forEach((element) => {
    element.textContent = text("unknown-status");
  });
  // No action may rest on old data.
  const action = document.activeElement?.dataset?.focus;
  content.querySelectorAll("[data-actions]").forEach((element) => {
    element.hidden = true;
  });
  checkAsked();
  if (action) keepFocus(action);
}

function buttonOf(key) {
  return document.querySelector(`#content button[data-focus="${CSS.escape(key)}"]`);
}

// Whether the page still offers what the dialog asks about, and would let it be asked now.
function stillOffered(request) {
  const button = buttonOf(request.key);
  return (
    button !== null &&
    button.dataset.action === request.action &&
    button.dataset.target === request.target &&
    !button.closest("[data-actions]").hidden &&
    !("until" in button.dataset)
  );
}

function sayWithdrawn(request) {
  newLine(request).textContent = text("outcome-withdrawn");
}

// A confirmation must not outlive its button: Hermes may have recovered meanwhile.
function checkAsked() {
  if (!asked || stillOffered(asked)) return;
  const request = asked;
  asked = null;
  document.getElementById("confirm").close();
  sayWithdrawn(request);
}

// The buttons stay hidden without this script.
function startActions() {
  const now = Date.now();
  document.querySelectorAll("#content [data-actions]").forEach((element) => {
    element.hidden = false;
  });
  document.querySelectorAll("#content button[data-wait]").forEach((button) => {
    button.dataset.until = String(now + Number(button.dataset.wait) * 1000);
  });
  markSending();
}

// While a request is being sent, no other can be asked. `aria-disabled` keeps the focus.
function markSending() {
  document.querySelectorAll("#content button[data-action]").forEach((button) => {
    button.setAttribute("aria-disabled", String(sending));
  });
}

// NURSE stays the one that decides: this only shows when a restart is no longer too soon.
function countDown() {
  const now = Date.now();
  document.querySelectorAll("#content button[data-until]").forEach((button) => {
    const left = Math.ceil((Number(button.dataset.until) - now) / 1000);
    const wait = button.parentElement.querySelector(".wait");
    if (left > 0) {
      wait.querySelector("[data-countdown]").textContent = String(left);
      return;
    }
    button.disabled = false;
    delete button.dataset.until;
    wait?.remove();
  });
}

function confirmAction(button) {
  const dialog = document.getElementById("confirm");
  asked = {
    key: button.dataset.focus,
    action: button.dataset.action,
    target: button.dataset.target, // `undefined` for an action without target
    label: button.dataset.label,
    subject: button.dataset.subject,
  };
  openedBy = { key: asked.key, at: performance.now() };
  dialog.querySelector("#confirm-title").textContent = asked.label;
  dialog.querySelector("[data-confirm-subject]").textContent = asked.subject;
  dialog.querySelector("[data-confirm-restart]").hidden = !button.hasAttribute("data-restart");
  dialog.querySelector("[data-confirm-rerun]").hidden = !button.hasAttribute("data-rerun");
  dialog.showModal();
}

function newLine(request) {
  const section = document.getElementById("requests");
  const line = document.createElement("li");
  line.dataset.for = request.key;
  line.tabIndex = -1;
  const name = document.createElement("strong");
  name.textContent = `${request.label} (${request.subject})`;
  const message = document.createElement("span");
  line.append(name, " ", message);
  section.querySelector("h2").hidden = false;
  section.classList.remove("empty");
  section.querySelector("ul").prepend(line);
  // The button may be far down: only a new line moves the page, and only if it is out of sight.
  line.scrollIntoView({ block: "nearest" });
  return message;
}

function fetchJson(address, options = {}) {
  return fetch(address, { cache: "no-store", signal: AbortSignal.timeout(TIMEOUT_MS), ...options });
}

// The message of an error of STETHO that proves that nothing was written, or `null`. Anything
// else, such as an error of a proxy, leaves a doubt.
async function refusalMessage(response) {
  try {
    const error = await response.json();
    const known = NOT_SENT[response.status]?.includes(error.code);
    return known && typeof error.message === "string" ? error.message : null;
  } catch {
    return null;
  }
}

// Written only on a change: a screen reader would otherwise say it again at each reading.
function say(message, words) {
  if (message.textContent !== words) message.textContent = words;
}

// The request is sent once, never again: after a doubt, only its follow-up goes on.
async function send(request) {
  const message = newLine(request);
  say(message, text("outcome-sending"));
  let token;
  try {
    const response = await fetchJson("api/v1/csrf-token");
    if (!response.ok) throw new Error("refused");
    token = (await response.json()).token;
  } catch {
    say(message, text("outcome-not_sent"));
    return;
  }
  try {
    const response = await fetchJson("api/v1/prescriptions", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": token },
      // `JSON.stringify` leaves out an `undefined` target.
      body: JSON.stringify({ action: request.action, target: request.target }),
    });
    if (response.status !== 202) {
      const reason = await refusalMessage(response);
      say(message, reason === null ? text("outcome-unknown") : `${text("outcome-not_sent")} ${reason}`);
      return;
    }
    const identifier = (await response.json()).rx_id;
    if (typeof identifier !== "string") throw new Error("unexpected answer");
    say(message, text("outcome-queued"));
    follow(identifier, message, FOLLOW_MS);
  } catch {
    say(message, text("outcome-unknown"));
  }
}

function describeResult(result) {
  const outcome = text(`outcome-${result.status}`) || text("outcome-unreadable");
  if (result.status !== "refused") return outcome;
  return `${outcome} ${text(`reason-${result.refusal_reason}`) || text("reason-other")}`;
}

// The request is known to be sent: only its result may be missing.
function follow(identifier, message, delay) {
  setTimeout(async () => {
    let next = FOLLOW_MS;
    try {
      const response = await fetchJson(`api/v1/prescriptions/${encodeURIComponent(identifier)}`);
      if (response.status === 404) {
        say(message, text("outcome-lost"));
        return;
      }
      if (!response.ok) throw new Error("refused");
      const result = await response.json();
      // An answer of something else, such as a sign-in page of a proxy: read again.
      if (!RESULTS.includes(result.status)) throw new Error("not a result");
      say(message, describeResult(result));
      if (result.status !== "queued") {
        refresh();
        return;
      }
    } catch {
      say(message, text("outcome-unreadable"));
      next = Math.min(delay * 2, SLOWEST_MS);
    }
    follow(identifier, message, next);
  }, delay);
}

async function runAsked() {
  const request = asked;
  asked = null;
  document.getElementById("confirm").close();
  if (!request || sending) return;
  if (!stillOffered(request)) {
    sayWithdrawn(request);
    return;
  }
  sending = true;
  markSending();
  try {
    await send(request);
    // A restart that starts changes what may be asked: read once NURSE had time to take it.
    setTimeout(refresh, TAKEN_MS);
  } finally {
    sending = false;
    markSending();
  }
}

async function refresh() {
  if (refreshing) {
    refreshAgain = true; // the reading in progress may be older than what asked for this one
    return;
  }
  refreshing = true;
  try {
    const response = await fetch("./", { cache: "no-store", signal: AbortSignal.timeout(TIMEOUT_MS) });
    if (!response.ok) throw new Error("refused");
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    // Only a page of STETHO: a sign-in or error page may also have a "content" element.
    const fresh = page.querySelector("main#content[data-stetho-page]");
    if (!fresh) throw new Error("unexpected page");
    show(fresh);
    setOutdated(false);
  } catch {
    setOutdated(true);
  } finally {
    refreshing = false;
    if (refreshAgain) {
      refreshAgain = false;
      refresh();
    }
  }
}

document.addEventListener("click", (event) => {
  const action = event.target.closest("button[data-action]");
  if (action && !action.disabled && !sending) confirmAction(action);
  if (event.target.closest("#confirm [data-cancel]")) {
    asked = null;
    document.getElementById("confirm").close();
  }
  // `detail` counts the clicks of one gesture; the delay covers what does not count them.
  const confirmed = event.detail <= 1 && performance.now() - openedBy.at >= ARM_MS;
  if (event.target.closest("#confirm [data-run]") && confirmed) runAsked();
  const button = event.target.closest("button[data-sort]");
  if (!button) return;
  const column = button.dataset.sort;
  sort = { column, descending: sort.column === column && !sort.descending };
  sortProblems();
});
const dialog = document.getElementById("confirm");
// Escape closes without a click: nothing waits for a confirmation any more.
dialog.addEventListener("close", () => {
  if (!dialog.open) asked = null;
  // A refresh may have replaced the button that had the focus.
  if (openedBy.key !== null) keepFocus(openedBy.key);
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
setInterval(refresh, REFRESH_MS);
setInterval(countDown, 1000);
window.addEventListener("hashchange", () => showTab(tabOfAddress()));
document.getElementById("script-missing").hidden = true;
showTab(tabOfAddress());
startActions();
