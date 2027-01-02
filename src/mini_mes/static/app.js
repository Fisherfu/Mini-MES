"use strict";
// Server text only ever enters the page as text nodes, never as HTML.

const $ = (id) => document.getElementById(id);
const REFRESH_MS = 5000;

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.flat().filter((c) => c !== null && c !== undefined));
  return node;
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  let response;
  try {
    response = await fetch("/api/" + path, options);
  } catch {
    throw new Error("Cannot reach the server.");
  }
  const data = await response.json().catch(() => null);
  if (response.ok) return data;
  const detail = data && data.detail;
  const text = Array.isArray(detail) ? detail.map((d) => d.msg).join("; ") : detail;
  throw Object.assign(new Error(text || `Server error ${response.status}`),
    { status: response.status });
}

const time = (iso) => iso ? iso.slice(0, 16).replace("T", " ") : "";
const lotLink = (id) => el("a", { href: "#lot/" + encodeURIComponent(id) }, id);
const holdTag = (n) => n ? el("span", { className: "tag hold" }, n > 1 ? `${n} holds` : "On hold")
  : null;
const requestId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
  (b) => b.toString(16).padStart(2, "0")).join("");

function table(headings, rows, empty) {
  if (!rows.length) return el("p", { className: "muted" }, empty);
  return el("div", { className: "scroll" }, el("table", {},
    el("thead", {}, el("tr", {}, headings.map((h) => el("th", { scope: "col" }, h)))),
    el("tbody", {}, rows.map((cells) => el("tr", {}, cells.map((c) =>
      c instanceof HTMLTableCellElement ? c : el("td", {}, c ?? "")))))));
}
const detail = (text) => el("td", { className: "detail" }, text);

// Overview --------------------------------------------------------------------

async function overview() {
  const [operations, queued, running, machines, holds] = await Promise.all([
    api("operations"), api("lots?status=QUEUED"), api("lots?status=RUNNING"), api("machines"),
    api("holds")]);
  const at = Object.fromEntries(machines.filter((m) => m.lot_id)
    .map((m) => [m.lot_id, m.machine_id]));
  const lotRow = (lot) => el("li", {}, lotLink(lot.lot_id),
    el("span", { className: "muted" }, `${lot.product_id}, ${lot.qty} units`),
    at[lot.lot_id] ? el("span", { className: "tag" }, at[lot.lot_id]) : null,
    holdTag(lot.open_holds));
  const group = (title, lots) => [
    el("p", { className: "muted" }, `${title}: ${lots.length}`),
    el("ul", {}, lots.slice(0, 20).map(lotRow)),
    lots.length > 20 ? el("p", { className: "muted" }, `and ${lots.length - 20} more`) : null];
  const down = machines.filter((m) => m.status === "DOWN");

  return [
    el("h1", {}, "Work in progress"),
    operations.length ? el("div", { className: "board" }, operations.map((op) =>
      el("section", { className: "card" }, el("h3", {}, op),
        group("Running", running.filter((l) => l.operation === op)),
        group("Waiting", queued.filter((l) => l.operation === op)))))
      : el("p", { className: "muted" }, "No routes yet. Add master data through the API."),
    down.length ? el("h2", {}, `Machines down (${down.length})`) : null,
    down.length ? table(["Machine", "Since (UTC)", "By", "Reason", ""], down.map((m) => [
      m.machine_id, time(m.changed_at), m.changed_by, detail(m.reason || ""),
      el("button", { type: "button", id: "up-" + m.machine_id, onclick: () => upDialog(m) },
        "Return to service")])) : null,
    el("h2", {}, `Open holds (${holds.length})`),
    table(["Lot", "Placed (UTC)", "By", "Source", "Reason", ""], holds.map((h) => [
      lotLink(h.lot_id), time(h.placed_at), h.placed_by, h.source, detail(h.reason),
      el("button", { type: "button", id: "hold-" + h.hold_id, onclick: () => releaseDialog(h) },
        "Review")]),
    "No lots are on hold."),
  ];
}

// One lot -----------------------------------------------------------------------

function describe(event) {
  const { request: q, result: r } = event.payload;
  const pairs = (o) => Object.entries(o).map(([k, v]) => `${k} ${v}`).join(", ");
  switch (event.type) {
    case "CREATE_LOT": return `${q.qty} units from ${q.work_order_id}`;
    case "TRACK_IN": return `${r.operation} pass ${r.pass_no} on ${q.machine_id}`
      + (q.materials.length ? `, material ${q.materials.join(", ")}` : "");
    case "CANCEL_TRACK_IN": return `${r.operation} on ${r.machine_id}: ${q.reason}`;
    case "TRACK_OUT": return [`${r.operation} pass ${r.pass_no}: ${r.qty_out} good units`,
      pairs(q.values), Object.keys(q.defects).length ? `defects: ${pairs(q.defects)}` : ""]
      .filter(Boolean).join("; ");
    case "PLACE_HOLD": return q.reason || r.reason;
    case "RELEASE_HOLD": return `${q.disposition}`
      + (q.rework_seq ? ` from step ${q.rework_seq}` : "") + `: ${q.note}`;
    case "SCRAP_LOT": return "No good units left";
    default: return JSON.stringify(event.payload);
  }
}

async function lotPage(id) {
  const lot = await api("lots/" + encodeURIComponent(id));
  const open = lot.holds.filter((h) => !h.released_at);
  return [
    el("p", {}, el("a", { href: "#" }, "← Work in progress")),
    el("h1", {}, lot.lot_id, " ", holdTag(open.length)),
    el("p", {}, `${lot.status}, step ${lot.seq}, ${lot.qty} of ${lot.start_qty} units good, `
      + `work order ${lot.work_order_id}`),
    lot.status === "SCRAPPED" ? null
      : el("button", { type: "button", onclick: () => holdDialog(lot.lot_id) }, "Place hold"),
    el("h2", {}, "Holds"),
    table(["Placed (UTC)", "By", "Reason", "Outcome", ""], lot.holds.map((h) => [
      time(h.placed_at), h.placed_by, detail(h.reason),
      h.released_at ? detail(`${h.disposition} by ${h.released_by}: ${h.release_note}`) : "Open",
      h.released_at ? "" : el("button", { type: "button", onclick: () => releaseDialog(h) },
        "Review")]), "This lot has never been on hold."),
    el("h2", {}, "Machines and materials"),
    table(["Step", "Operation", "Pass", "Machine", "Material lot", "Start (UTC)", "End (UTC)"],
      lot.trace.map((t) => [t.seq, t.operation, t.pass_no, t.machine_id, t.material_lot_id,
        time(t.started_at), time(t.ended_at)].map((v) => v === null ? "" : String(v))),
      "Not processed yet."),
    el("h2", {}, "History"),
    table(["Time (UTC)", "Action", "By", "Detail"], lot.history.map((e) => [
      time(e.at), e.type, e.actor, detail(describe(e))]), "No events."),
  ];
}

// Dialogs -------------------------------------------------------------------------

function openDialog(title, fields, submitText, send) {
  const error = el("p", { className: "error" });
  error.setAttribute("role", "alert");
  const submit = el("button", { className: "primary" }, submitText);
  const id = requestId(); // one per dialog, so pressing submit again is a safe retry
  const form = $("dialog-form");
  form.replaceChildren(el("h3", {}, title), ...fields, error, el("div", { className: "buttons" },
    el("button", { type: "button", onclick: () => $("dialog").close() }, "Cancel"), submit));
  form.onsubmit = async (event) => {
    event.preventDefault();
    const actor = $("actor").value.trim();
    if (!actor) {
      error.textContent = "Close this and enter your name at the top of the page first.";
      return;
    }
    submit.disabled = true;
    error.textContent = "";
    try {
      await send({ actor, request_id: id });
      $("dialog").close();
      await render();
    } catch (e) {
      error.textContent = e.message;
    } finally {
      submit.disabled = false;
    }
  };
  $("dialog").showModal();
}

function holdDialog(lotId) {
  const reason = el("textarea", { required: true, rows: 3 });
  openDialog(`Place a hold on ${lotId}`, [
    el("p", { className: "muted" }, "A running lot finishes its step, then stops."),
    el("label", {}, "Reason", reason)], "Place hold",
  (base) => api(`lots/${encodeURIComponent(lotId)}/holds`, { ...base, reason: reason.value }));
}

function upDialog(machine) {
  const reason = el("textarea", { required: true, rows: 3 });
  openDialog(`Return ${machine.machine_id} to service`, [
    el("p", {}, machine.reason || "No reason was given."),
    el("label", {}, "What was done", reason)], "Return to service",
  (base) => api(`machines/${encodeURIComponent(machine.machine_id)}/status`,
    { ...base, status: "UP", reason: reason.value }));
}

async function releaseDialog(hold) {
  let lot;
  try {
    lot = await api("lots/" + encodeURIComponent(hold.lot_id));
  } catch (e) {
    showError(e);
    return;
  }
  const running = lot.status === "RUNNING";
  const lastDone = lot.status === "QUEUED" ? lot.seq - 1 : lot.seq;
  const passed = new Map(lot.trace.filter((t) => t.seq <= lastDone)
    .map((t) => [t.seq, t.operation]));
  const others = lot.holds.filter((h) => !h.released_at).length - 1;

  const choice = el("select", {}, el("option", { value: "CONTINUE" }, "Continue as is"),
    el("option", { value: "REWORK", disabled: running || !passed.size }, "Rework from a step"),
    el("option", { value: "SCRAP", disabled: running }, "Scrap the whole lot"));
  const step = el("select", {}, [...passed].sort((a, b) => a[0] - b[0]).map(([seq, op]) =>
    el("option", { value: seq }, `${seq}. ${op}`)));
  const stepLabel = el("label", { hidden: true }, "Repeat every step from", step);
  const warning = el("p", { className: "error" });
  const note = el("textarea", { required: true, rows: 3 });
  choice.onchange = () => {
    stepLabel.hidden = choice.value !== "REWORK";
    warning.textContent = choice.value === "SCRAP"
      ? `This scraps ${lot.qty} units and cannot be undone.` : "";
  };
  openDialog(`Review hold on ${hold.lot_id}`, [
    el("p", {}, hold.reason),
    running ? el("p", { className: "muted" },
      "The lot is running. Track it out before rework or scrap.") : null,
    others > 0 ? el("p", { className: "muted" },
      `${others} other open hold(s) will still stop this lot unless you scrap it.`) : null,
    el("label", {}, "Decision", choice), stepLabel, warning,
    el("label", {}, "Note (kept in the history)", note)].filter(Boolean), "Release hold",
  (base) => api(`holds/${hold.hold_id}/release`, { ...base, disposition: choice.value,
    note: note.value, rework_seq: choice.value === "REWORK" ? Number(step.value) : null }));
}

// Page ------------------------------------------------------------------------------

function showError(e) {
  $("offline").textContent = e.message + " The page may be out of date.";
  $("offline").hidden = false;
}

let latest = 0;
async function render() {
  const mine = ++latest; // a slow answer must not replace a newer page
  const match = location.hash.match(/^#lot\/(.+)$/);
  let content;
  try {
    content = match ? await lotPage(decodeURIComponent(match[1])) : await overview();
  } catch (e) {
    if (mine !== latest) return;
    if (e.status !== 404) return showError(e);
    content = [el("p", {}, el("a", { href: "#" }, "← Work in progress")), el("p", {}, e.message)];
  }
  if (mine !== latest) return;
  $("offline").hidden = true;
  const key = (node) => node.id || node.getAttribute("href");
  const focused = $("main").contains(document.activeElement) ? key(document.activeElement) : null;
  $("main").replaceChildren(...content.filter(Boolean));
  if (focused) { // put keyboard focus back where it was
    [...$("main").querySelectorAll("a, button")].find((n) => key(n) === focused)
      ?.focus({ preventScroll: true });
  }
}

$("actor").value = localStorage.getItem("actor") || "";
$("actor").onchange = () => localStorage.setItem("actor", $("actor").value.trim());
$("find").onsubmit = (event) => {
  event.preventDefault();
  const id = $("find-id").value.trim();
  if (id) location.hash = "lot/" + encodeURIComponent(id);
};
window.onhashchange = () => { scrollTo(0, 0); render(); };
// Refresh the overview only, and never under an open dialog or selected text.
setInterval(() => {
  const busy = $("dialog").open || String(getSelection());
  if (!document.hidden && !location.hash.startsWith("#lot/") && !busy) render();
}, REFRESH_MS);
render();
