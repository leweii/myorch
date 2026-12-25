// myorch console: a workbench. The side bar lists the runs (project › run › its steps), what waits for
// you, and the flow definitions. Each thing opens as a tab in the editor area: a run's conversation, a
// step, the changes, the docs, a file, a new run, a flow. The panel at the bottom shows live output.
// What you write in a run's tab goes verbatim to the run (the first message is the request; later ones
// answer the step that asked).
// Untrusted text (run content) is always inserted as textContent; only server-rendered, sanitised
// markdown (field `html`) and highlight.js output (escaped by the library) go through innerHTML.
"use strict";

const ICON = { pending: "·", running: "▶", waiting_approval: "⏸", waiting_input: "?", succeeded: "✓", failed: "✗",
  rejected: "✗", blocked: "-", skipped: "↷", cancelled: "⊘", RUNNING: "▶", COMPLETED: "✓", FAILED: "✗",
  CANCELED: "⊘", TERMINATED: "✗", TIMED_OUT: "✗" };
// run / step: of the active tab. detail: that run's detail. newMode: the active tab is the new-run form.
// scope: "running" lists only the runs still going (like Unread in a mail box), "all" every run.
const S = { run: null, step: null, detail: null, project: "", q: "", newMode: false, loopRound: {}, lastRuns: null, view: "runs",
  scope: "running" };
const DETAIL = new Map();  // run id -> its detail, for every run that has a tab or an open tree node

const $ = (sel) => document.querySelector(sel);
function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) e.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid !== null && kid !== undefined) e.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  return e;
}
const st = (s) => el("span", { class: `st ${s}`, title: s, text: ICON[s] || "·" });
const store = { get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* storage off */ } } };

async function api(path, opts = {}) {
  const init = { ...opts, headers: { ...(opts.headers || {}) } };
  if (init.method && init.method !== "GET") init.headers["X-Myorch-UI"] = "1";
  if (init.body && typeof init.body !== "string") { init.body = JSON.stringify(init.body); init.headers["Content-Type"] = "application/json"; }
  const r = await fetch(path, init);
  const data = r.headers.get("content-type")?.includes("json") ? await r.json() : await r.text();
  if (r.status === 401) { location.href = (data && data.login) || "/auth/login"; throw new Error("Sign in first."); }  // session ended
  if (!r.ok && !(data && data.status)) throw Object.assign(new Error((data && data.error) || `HTTP ${r.status}`), { status: r.status });
  return data;
}
const fmtTime = (iso) => { if (!iso) return ""; try { const d = new Date(iso); if (isNaN(d)) return ""; return `${d.getMonth() + 1}-${d.getDate()} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`; } catch { return ""; } };
const enc = encodeURIComponent;

const EXEC = { agent: ["AI", "agent"], script: ["SH", "script"], approval: ["USR", "human approval"], host: ["HOST", "host action"] };
const ACTIVE = new Set(["running", "waiting_input", "waiting_approval"]);
// A run stopped at a question or an approval reports "running" as a whole; show what it is waiting for instead.
const shownStatus = (d) => (d && ACTIVE.has(d.status) && (d.waiting || []).length
  ? (d.waiting.some((w) => w.kind === "approval") ? "waiting_approval" : "waiting_input") : d?.status);

function toggle(panel, show) { panel.hidden = show === undefined ? !panel.hidden : !show; }
document.addEventListener("click", (e) => {
  if (!e.target.closest("#userBtn") && !e.target.closest("#userPanel")) $("#userPanel").hidden = true;
});

// ---- side bar: four views; clicking the shown view's icon folds the side bar ---------------------

const VIEWS = { runs: "Runs", inbox: "Waiting on you", flows: "Flow definitions", resources: "Resources" };
function showView(name, fold = false) {
  const off = document.body.classList.contains("side-off");
  if (fold && S.view === name && !off) { document.body.classList.add("side-off"); store.set("myorch.side", "off"); return; }
  document.body.classList.remove("side-off");
  store.set("myorch.side", "on");
  S.view = name;
  for (const v of Object.keys(VIEWS)) $(`#view-${v}`).hidden = v !== name;
  document.querySelectorAll(".activity [data-view]").forEach((b) => b.classList.toggle("on", b.dataset.view === name));
  $("#sideTitle").textContent = VIEWS[name];
  store.set("myorch.view", name);
  if (name === "flows" && typeof flOpenView === "function") flOpenView();  // flows.js
  if (name === "resources" && typeof resOpenView === "function") resOpenView();  // resources.js
}

// ---- runs: the list, the inbox, the tree ------------------------------------------------------------

const runOf = (id) => S.lastRuns?.runs.find((r) => r.run_id === id) || null;
// What a run is called in tabs and the tree: its first label (a Jira ticket …), else its id.
function runLabel(id) {
  const d = DETAIL.get(id), r = runOf(id);
  return d?.labels?.[0] || r?.labels?.[0] || id;
}

const pages = new RunPages();
function renderPager() {
  $("#runPrev").disabled = !!pages.request || pages.starts.length === 1;
  $("#runNext").disabled = !!pages.request || !pages.next;
  $("#runPage").textContent = `Page ${pages.starts.length}`;
  $("#runs").setAttribute("aria-busy", String(!!pages.request));
}

async function loadRuns(move = 0) {
  const filters = new URLSearchParams({ scope: S.scope, project: S.project, label: S.q, mine: S.mine ? "1" : "0" }).toString();
  if (filters !== pages.filters) {
    S.lastRuns = null;
    $("#runs").replaceChildren();
    document.querySelectorAll("#runScope [data-scope]").forEach((b) => {
      b.classList.toggle("on", b.dataset.scope === S.scope);
      b.setAttribute("aria-pressed", String(b.dataset.scope === S.scope));
    });
  }
  let result;
  try {
    const reading = pages.read(filters, move, (cursor, signal) =>
      api(`/api/runs?${filters}&cursor=${enc(cursor)}`, { signal }));
    renderPager();
    result = await reading;
  } catch (e) {
    $("#runError").textContent = `Could not read the run list: ${e.message}`;
    return;
  } finally { renderPager(); }
  if (!result) return;
  const { data, reset } = result;
  $("#runError").textContent = "";
  if (reset) $("#runs").scrollTop = 0;
  const warn = $("#volumeWarn");
  warn.textContent = data.volume_error ? "Cannot read the run data volume: docs, logs, initiators and start times are not shown for now" : "";
  warn.title = data.volume_error ? `Docker may not be running. Only the runs in Temporal are shown now.\n${data.volume_error}` : "";
  renderInbox(data);
  S.lastRuns = data;
  renderRunTree();
  renderTabbar();
  renderStatus();
  if (!TABS.list.length && !BOOT.picked && data.runs.length && pages.starts.length === 1) {
    const pick = data.inbox[0]?.run_id || data.runs.find((r) => r.status === "RUNNING")?.run_id || data.runs[0].run_id;
    openTab({ kind: "run", run: pick });
  }
  BOOT.picked = true;
}

const INBOX_KIND = { approval: ["approval", "wait"], loop: ["loop full", "wait"], watchdog: ["watchdog", "bad"] };
function renderInbox(data) {
  const items = data.inbox;
  const title = (id) => data.runs.find((r) => r.run_id === id)?.labels?.[0] || id;
  $("#inbox").replaceChildren(...(items.length ? items.map((w) => {
    const [kind, cls] = INBOX_KIND[w.kind] || ["reply", "wait"];
    return el("div", { class: "ibx", title: w.run_id, onclick: () => openTab({ kind: "run", run: w.run_id }) },
      el("div", { class: "ibx1" }, el("span", { class: `tag ${cls}`, text: kind }), el("span", { class: "id", text: title(w.run_id) }),
        el("span", { class: "spacer" }), el("span", { class: "muted small", text: w.project || "" })),
      el("div", { class: "ibx2" }, el("b", { text: w.step }), el("span", { class: "muted", text: { approval: " waits for approval", loop: " ran all its rounds, waits for your decision", watchdog: " watchdog alert" }[w.kind] || " asks" })),
      w.text ? el("div", { class: "ibxq", text: w.text.slice(0, 280) }) : null);
  }) : [el("div", { class: "muted small pad", text: "Nothing is waiting on you." })]));
  $("#inboxCount").textContent = items.length || "";
  $("#stInbox").textContent = items.length ? `${items.length} waiting on you` : "Nothing waiting on you";
  $("#stInbox").classList.toggle("hot", items.length > 0);
  S.inboxRuns = new Set(items.map((w) => w.run_id));
  window.onInbox?.(items);  // me.js: browser notifications for what is new
}

function renderStatus() {
  const n = (S.lastRuns?.runs || []).filter((r) => r.status === "RUNNING").length;
  $("#stRuns").textContent = n ? `${n} running on this page` : "";
}

function setScope(scope) {
  S.scope = scope === "all" ? "all" : "running";
  store.set("myorch.runs.scope", S.scope);
  loadRuns();
}
// Mine: only the runs you started (the server filters, so older ones count too). It goes with Running,
// All and a search.
function setMine(on) {
  S.mine = !!on;
  store.set("myorch.runs.mine", S.mine);
  $("#runMine").classList.toggle("on", S.mine);
  $("#runMine").setAttribute("aria-pressed", String(S.mine));
  loadRuns();
}

// The tree: project › run › the run's steps. A project opens by default when it holds the shown run or
// a running one; a run opens when it has a tab; the user's toggles are kept.
const NO_PROJECT = "(no project)";
const EXP = new Set(store.get("myorch.tree.runs", []));  // runs whose steps are shown
function saveExp() { store.set("myorch.tree.runs", [...EXP].slice(-30)); }
function toggleExpand(id) { if (EXP.has(id)) EXP.delete(id); else EXP.add(id); saveExp(); renderRunTree(); }

function renderRunTree() {
  const data = S.lastRuns;
  if (!data) return;
  const groups = new Map();
  for (const r of data.runs) {
    const k = r.project || NO_PROJECT;
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(r);
  }
  const saved = store.get("myorch.runs.open", {});
  const nodes = [];
  for (const [project, runs] of groups) {
    const running = runs.filter((r) => r.status === "RUNNING").length;
    const waiting = runs.filter((r) => S.inboxRuns?.has(r.run_id)).length;
    const open = S.q ? true : saved[project] ?? (runs.some((r) => r.run_id === S.run) || running > 0 || groups.size === 1);
    nodes.push(el("div", { class: "tr tp", role: "treeitem", "aria-expanded": String(open), style: "--d:0",
      onclick: () => { const s = store.get("myorch.runs.open", {}); s[project] = !open; store.set("myorch.runs.open", s); renderRunTree(); } },
      el("span", { class: `caret${open ? " open" : ""}` }), el("span", { class: "nm", text: project }),
      waiting ? el("span", { class: "tag wait", text: `${waiting} waiting` }) : null,
      running ? el("span", { class: "tag", text: `${running} running` }) : null,
      el("span", { class: "meta", text: String(runs.length) })));
    if (!open) continue;
    for (const r of runs) {
      nodes.push(runRow(r));
      if (EXP.has(r.run_id)) nodes.push(...stepRows(r.run_id));
    }
  }
  if (!nodes.length) {
    nodes.push(el("div", { class: "muted small pad" }, "No matching runs. ",
      S.scope === "running" ? el("a", { href: "#", text: "Show all statuses", onclick: (e) => { e.preventDefault(); setScope("all"); } })
        : S.mine ? el("a", { href: "#", text: "Show everyone's runs", onclick: (e) => { e.preventDefault(); setMine(false); } }) : null));
  }
  const box = $("#runs"), top = box.scrollTop;
  box.replaceChildren(...nodes);
  box.scrollTop = top;
}

function runRow(r) {
  const at = activeTab(), open = EXP.has(r.run_id);
  const sel = at?.run === r.run_id && at.kind !== "step";
  const status = S.inboxRuns?.has(r.run_id) ? "waiting_input" : r.status;
  return el("div", { class: `tr trun${sel ? " sel" : ""}`, role: "treeitem", style: "--d:1",
    title: [r.run_id, r.labels?.join(" "), r.initiator && `started by ${r.initiator}${isMe(r.initiator) ? " (you)" : ""}`, fmtTime(r.requested_at)].filter(Boolean).join("\n"),
    onclick: () => openTab({ kind: "run", run: r.run_id }), ondblclick: () => openTab({ kind: "run", run: r.run_id }, { pin: true }) },
    el("span", { class: `caret${open ? " open" : ""}`, title: open ? "Collapse steps" : "Expand steps",
      onclick: (e) => { e.stopPropagation(); toggleExpand(r.run_id); } }),
    st(status), el("span", { class: "nm", text: r.labels?.[0] || r.run_id }),
    el("span", { class: "sub", text: r.ra_phase ? `RA · ${raShort[r.ra_phase]}` : r.labels?.[0] ? r.flow : "" }),
    r.initiator && !S.mine ? el("span", { class: `by${isMe(r.initiator) ? " me" : ""}`, text: isMe(r.initiator) ? "you" : r.initiator }) : null,
    el("span", { class: "meta", text: r.progress && r.status === "RUNNING" ? `${r.progress.done}/${r.progress.total}` : fmtTime(r.requested_at) }));
}

// A run's steps as tree rows: stage order, ∥ marks steps that run in parallel, a loop shows the steps
// of its shown round, a step with replicas has one row per replica.
function stepRows(run) {
  const d = DETAIL.get(run);
  if (!d) { loadDetail(run); return [el("div", { class: "tr ghost", style: "--d:2", text: "Loading…" })]; }
  const at = activeTab();
  const selId = at?.kind === "step" && at.run === run ? at.step : null;
  const rows = [];
  const row = (depth, o) => el("div", { class: `tr tstep${o.sel ? " sel" : ""}${o.idle ? " idle" : ""}`, role: "treeitem", style: `--d:${depth}`,
    title: o.title || "", onclick: o.click, ondblclick: () => { const t = activeTab(); if (o.click && t && !t.pinned) togglePin(t.key); } },
    el("span", { class: "par", text: o.par ? "∥" : "" }), st(o.status),
    o.exec ? el("span", { class: `ic k-${o.exec}`, text: (EXEC[o.exec] || ["·"])[0] }) : null,
    el("span", { class: "nm", text: o.name }), o.meta ? el("span", { class: "meta", text: o.meta }) : null);
  const open = (step) => () => openTab({ kind: "step", run, step });
  const instRows = (depth, meta, insts, par) => {
    const status = aggStatus(insts), one = insts.length === 1 ? insts[0] : null;
    const id = one ? one.id : insts[0]?.id || meta.id;
    const model = (one?.model || meta.model || "").replace("claude-", "");
    const out = [row(depth, { status, exec: meta.exec, name: meta.id, par, idle: !insts.length, click: open(id),
      sel: selId === id || selId === meta.id, title: meta.when ? `Condition: ${meta.when}` : "",
      meta: one?.attempts > 1 ? `attempt ${one.attempts}` : insts.length > 1 ? `×${insts.length}` : model })];
    if (insts.length > 1) {
      for (const i of insts) out.push(row(depth + 1, { status: i.status, name: `x${i.replica || "?"}`, sel: selId === i.id, click: open(i.id), title: i.summary || "" }));
    }
    return out;
  };
  const parallel = (items, stageOf) => { const n = new Map(); for (const it of items) n.set(stageOf(it), (n.get(stageOf(it)) || 0) + 1); return (it) => n.get(stageOf(it)) > 1; };
  const isPar = parallel(d.tree, (t) => t.stage);
  const byStage = (items, stageOf) => items.map((it, n) => [it, n]).sort((a, b) => stageOf(a[0]) - stageOf(b[0]) || a[1] - b[1]).map(([it]) => it);
  for (const t of byStage(d.tree, (x) => x.stage)) {
    if (t.kind !== "loop") { rows.push(...instRows(2, t, t.instances, isPar(t))); continue; }
    const insts = loopRoundInstances(run, t);
    rows.push(row(2, { status: t.status, name: `↻ ${t.id}`, meta: `round ${t.round}/${t.max_rounds}`, par: isPar(t), sel: selId === t.id,
      click: open(t.id), title: `Loop until ${t.until}` }));
    const lp = parallel(t.steps, (s) => t.stages[s.id]);
    for (const s of byStage(t.steps, (x) => t.stages[x.id])) rows.push(...instRows(3, s, insts.filter((i) => i.step === s.id), lp(s)));
  }
  return rows;
}

function loopShownRound(run, t) {
  return S.loopRound[`${run}/${t.id}`] ?? (t.rounds.length ? t.rounds[t.rounds.length - 1].round : null);
}
function loopRoundInstances(run, t) {
  const r = loopShownRound(run, t);
  return (t.rounds.find((x) => x.round === r) || { instances: [] }).instances;
}

// Labels (Jira tickets …) as small chips; a click searches for that label.
function labelChips(labels) {
  return (labels || []).map((l) => el("span", { class: "tag label", title: `Search "${l}"`, text: l,
    onclick: (e) => { e.stopPropagation(); showView("runs"); setSearch(l); } }));
}
function setSearch(q) { S.q = q.trim(); $("#runSearch").value = S.q; loadRuns(); }

async function loadProjects() {
  try {
    const ps = await api("/api/projects");
    const sel = $("#projectFilter");
    for (const p of ps) sel.append(el("option", { value: p.name, text: p.name }));
  } catch { /* ignore */ }
}

// Kept for the other scripts: open a run, or one of its steps.
function selectRun(runId, step = null) {
  openTab(step ? { kind: "step", run: runId, step } : { kind: "run", run: runId });
}

// ---- tabs ------------------------------------------------------------------------------------------
// A tab is {kind, run?, step?, path?, log?, ref?, pinned?}. There is at most one unpinned tab (italic):
// opening anything that has no tab yet replaces it. Pin a tab (its ◇, a double click, Alt+P) to keep it.
// Tabs survive a reload.

const TABS = { list: [], active: null };
const BOOT = { picked: false };
const DRAFT = {}, SCROLL = {};  // per run: the composer's text, the conversation's scroll position

function tabKey(t) {
  switch (t.kind) {
    case "run": return `run:${t.run}`;
    case "step": return `step:${t.run}:${t.step}`;
    case "changes": case "docs": return `${t.kind}:${t.run}`;
    case "file": return `file:${t.run}:${t.log ? `log:${t.step}` : t.path}`;
    case "flow": case "res": return `${t.kind}:${t.ref.t}:${t.ref.id || ""}`;
    default: return t.kind;
  }
}
function activeTab() { return TABS.list.find((t) => t.key === TABS.active) || null; }

// opts.pin: open it pinned (or pin it if it is already open).
function openTab(spec, opts = {}) {
  const key = tabKey(spec);
  let have = TABS.list.find((x) => x.key === key);
  if (have) { if (opts.pin) have.pinned = true; }
  else {
    const cur = activeTab();
    if (cur && !cur.pinned) leavePane(cur);
    for (const x of TABS.list) if (!x.pinned && x.kind !== "new") { const { key: k, ...s } = x; CLOSED.push(s); }
    CLOSED.splice(0, Math.max(0, CLOSED.length - 20));
    const { preview, ...clean } = spec;
    have = { ...clean, key, pinned: !!opts.pin };
    TABS.list = [...TABS.list.filter((x) => x.pinned), have];
  }
  normalizePins();
  activate(have.key);
  return have;
}

function activate(key) {
  const prev = activeTab();
  if (prev) leavePane(prev);
  TABS.active = key;
  const t = activeTab();
  S.run = t?.run || null;
  S.step = t?.kind === "step" ? t.step : null;
  S.detail = S.run ? DETAIL.get(S.run) || null : null;
  S.retryDetail = false;
  S.newMode = t?.kind === "new";
  if (S.run && !EXP.has(S.run) && t.kind === "step") { EXP.add(S.run); saveExp(); }
  renderTabbar();
  showPane(t);
  setHash(t);
  saveTabs();
  renderRunTree();
}

function closeTab(key) { closeTabs([key]); }

// Close several tabs at once. If the shown one goes, the one that takes its place (or `prefer`) is shown.
function closeTabs(keys, prefer = null) {
  const gone = new Set(keys), closing = TABS.list.filter((t) => gone.has(t.key));
  if (!closing.length) return;
  const at = TABS.list.findIndex((t) => t.key === TABS.active);
  const before = TABS.list.slice(0, Math.max(at, 0)).filter((t) => gone.has(t.key)).length;
  for (const t of closing) {
    if (t.kind === "run") delete DRAFT[t.run];
    if (t.kind !== "new") { const { key, ...spec } = t; CLOSED.push(spec); }
  }
  CLOSED.splice(0, Math.max(0, CLOSED.length - 20));
  TABS.list = TABS.list.filter((t) => !gone.has(t.key));
  if (!gone.has(TABS.active)) { renderTabbar(); saveTabs(); return; }
  const next = TABS.list.find((t) => t.key === prefer) || TABS.list[Math.min(at - before, TABS.list.length - 1)];
  if (next) { TABS.active = null; activate(next.key); return; }
  TABS.active = null;
  Object.assign(S, { run: null, step: null, detail: null, newMode: false });
  renderTabbar(); showPane(null); setHash(null); saveTabs(); renderRunTree();
}

const CLOSED = [];  // what was closed, newest last: "Reopen closed tab"
function reopenClosed() {
  while (CLOSED.length) {
    const spec = CLOSED.pop();
    if (!TABS.list.some((t) => t.key === tabKey(spec))) { openTab({ ...spec, pinned: false }); return; }
  }
}

// Pinned tabs sit first and are left alone by "Close others/all/to the right/left".
function normalizePins() {
  TABS.list = [...TABS.list.filter((t) => t.pinned), ...TABS.list.filter((t) => !t.pinned)];
}
function togglePin(key) {
  const t = TABS.list.find((x) => x.key === key);
  if (!t) return;
  t.pinned = !t.pinned;
  normalizePins(); renderTabbar(); saveTabs();
}

function saveTabs() {
  store.set("myorch.tabs", { list: TABS.list.map(({ key, ...t }) => t), active: TABS.active });
}
function restoreTabs(deepLink) {
  const s = store.get("myorch.tabs", null);
  if (!s?.list) return;
  // Knowledge pages were flow tabs before the Resources view existed.
  const moved = (t) => (t.kind === "flow" && ["kb", "kbform"].includes(t.ref?.t) ? { ...t, kind: "res" } : t);
  const list = s.list.filter((t) => t.kind && t.kind !== "new").map(moved).map(({ preview, ...t }) => ({ ...t, key: tabKey(t) }));
  s.active = s.active?.replace(/^flow:(kb|kbform):/, "res:$1:");
  // Saved before tabs replaced each other there could be several unpinned: keep the shown one, else the last.
  const loose = list.filter((t) => !t.pinned), keep = loose.find((t) => t.key === s.active) || loose[loose.length - 1];
  TABS.list = list.filter((t) => t.pinned || t === keep);
  normalizePins();
  const a = TABS.list.find((t) => t.key === s.active) || TABS.list[TABS.list.length - 1];
  if (a && !deepLink) activate(a.key);
}

function tabInfo(t) {
  const d = t.run ? DETAIL.get(t.run) : null, rl = t.run ? runLabel(t.run) : "";
  const icon = (text) => el("span", { class: "ti", text });
  switch (t.kind) {
    case "run": return { icon: st(shownStatus(d) || runOf(t.run)?.status || "pending"), title: rl, tip: `${t.run} · conversation` };
    case "step": {
      const i = d && findInstanceIn(d, t.step), loop = d?.tree.find((x) => x.kind === "loop" && x.id === t.step);
      return { icon: st(i?.status || loop?.status || "pending"), title: t.step, sub: rl, tip: `${t.run} · ${t.step}` };
    }
    case "changes": return { icon: icon("±"), title: "Changes", sub: rl, tip: `${t.run} · changes and review verdict` };
    case "docs": return { icon: icon("▤"), title: "Docs", sub: rl, tip: `${t.run} · docs/` };
    case "file": return { icon: icon("▢"), title: t.log ? `${t.step} · log` : t.path.split("/").pop(), sub: rl, tip: `${t.run} · ${t.log ? `${t.step} log of the last turn` : t.path}` };
    case "new": return { icon: icon("+"), title: "New run", tip: "New run" };
    case "profile": return { icon: icon("☺"), title: "Profile", tip: "Your profile" };
    case "admin": return { icon: icon("⚿"), title: "Admin", tip: "People and their projects" };
    case "flow": return { icon: icon("⑂"), title: t.ref.id, sub: { frag: "fragment", ev: "eval" }[t.ref.t] || "", tip: t.ref.id || "" };
    case "res": return { icon: icon(t.ref.t === "project" ? "◈" : "▤"), tip: t.ref.id || "",
      title: t.ref.t === "kbform" ? "Register resource" : t.ref.id.split("/").pop(), sub: { project: "project", kb: "resource" }[t.ref.t] || "" };
    default: return { icon: icon("·"), title: t.kind };
  }
}

// A shortcut as the keyboard prints it: "Alt+Shift+T" is ⌥⇧T on a Mac. shortcuts.js binds them.
const IS_MAC = /mac|iphone|ipad/i.test(navigator.userAgentData?.platform || navigator.platform || "");
function keyParts(spec) {
  const mac = { Alt: "⌥", Shift: "⇧", Ctrl: "⌃", Cmd: "⌘" };
  return spec.split("+").map((k) => (IS_MAC && mac[k]) || k);
}
const keyLabel = (spec) => keyParts(spec).join(IS_MAC ? "" : "+");
const copyText = (text) => navigator.clipboard?.writeText(text).catch(() => {});
const FINISHED = new Set(["succeeded", "failed", "rejected", "cancelled"]);
const runStatusOf = (t) => (t.run ? DETAIL.get(t.run)?.status || runOf(t.run)?.status || "" : "");

function tabMenu(t, x, y) {
  const list = TABS.list, i = list.findIndex((o) => o.key === t.key);
  const loose = (arr) => arr.filter((o) => !o.pinned && o.key !== t.key).map((o) => o.key);  // pinned tabs stay
  const others = loose(list), right = loose(list.slice(i + 1)), left = loose(list.slice(0, i));
  const finished = list.filter((o) => !o.pinned && FINISHED.has(runStatusOf(o))).map((o) => o.key);
  const link = hashOf(t);
  const copy = copyText;
  showMenu(x, y, [
    { label: "Close", hint: keyLabel("Alt+W"), run: () => closeTab(t.key) },
    { label: "Close others", hint: keyLabel("Alt+Shift+W"), disabled: !others.length, run: () => closeTabs(others, t.key) },
    { label: "Close to the right", disabled: !right.length, run: () => closeTabs(right, t.key) },
    { label: "Close to the left", disabled: !left.length, run: () => closeTabs(left, t.key) },
    { label: "Close tabs of finished runs", disabled: !finished.length, run: () => closeTabs(finished, t.key) },
    { label: "Close all", disabled: !list.some((o) => !o.pinned), run: () => closeTabs(list.filter((o) => !o.pinned).map((o) => o.key)) },
    "-",
    { label: t.pinned ? "Unpin" : "Pin (keep open)", hint: keyLabel("Alt+P"), run: () => togglePin(t.key) },
    ...(link || t.run ? ["-"] : []),
    ...(link ? [{ label: "Copy link", run: () => copy(`${location.origin}${location.pathname}${link}`) }] : []),
    ...(t.run ? [{ label: "Copy run id", run: () => copy(t.run) }] : []),
    "-",
    { label: "Reopen closed tab", hint: keyLabel("Alt+Shift+T"), disabled: !CLOSED.length, run: reopenClosed },
  ]);
}

// Right click on the empty part of the tab bar.
function tabbarMenu(x, y) {
  showMenu(x, y, [
    { label: "New run", hint: keyLabel("Alt+N"), run: () => openNewRun() },
    { label: "Reopen closed tab", hint: keyLabel("Alt+Shift+T"), disabled: !CLOSED.length, run: reopenClosed },
    "-",
    { label: "Close all", disabled: !TABS.list.some((o) => !o.pinned), run: () => closeTabs(TABS.list.filter((o) => !o.pinned).map((o) => o.key)) },
  ]);
}

// Drag a tab to put it somewhere else: the bar shows the edge it would land on.
const TAB_DRAG = "text/x-myorch-tab";
function dropSide(e, tabEl) { const r = tabEl.getBoundingClientRect(); return e.clientX < r.left + r.width / 2 ? "before" : "after"; }
function moveTab(key, target, side) {
  if (key === target) return;
  const [t] = TABS.list.splice(TABS.list.findIndex((o) => o.key === key), 1);
  const j = TABS.list.findIndex((o) => o.key === target);
  TABS.list.splice(side === "before" ? j : j + 1, 0, t);
  normalizePins(); renderTabbar(); saveTabs();
}

function renderTabbar() {
  const bar = $("#tabbar");
  bar.replaceChildren(...TABS.list.map((t) => {
    const info = tabInfo(t);
    const tab = el("div", { class: `etab${t.key === TABS.active ? " on" : ""}${t.pinned ? " pinned" : " preview"}`, role: "tab",
      title: t.pinned ? info.tip : `${info.tip}\nThe next thing you open replaces this tab: pin it (◇ or double click) to keep it.`,
      "aria-selected": String(t.key === TABS.active), draggable: "true",
      onclick: () => { if (t.key !== TABS.active) activate(t.key); },
      ondblclick: () => { if (!t.pinned) togglePin(t.key); },
      onauxclick: (e) => { if (e.button === 1) { e.preventDefault(); if (!t.pinned) closeTab(t.key); } },
      oncontextmenu: (e) => { e.preventDefault(); tabMenu(t, e.clientX, e.clientY); },
      ondragstart: (e) => { e.dataTransfer.setData(TAB_DRAG, t.key); e.dataTransfer.effectAllowed = "move"; tab.classList.add("dragging"); },
      ondragend: () => { tab.classList.remove("dragging"); bar.querySelectorAll(".drop-before, .drop-after").forEach((x) => x.classList.remove("drop-before", "drop-after")); },
      ondragover: (e) => {
        if (![...(e.dataTransfer?.types || [])].includes(TAB_DRAG)) return;
        e.preventDefault();
        const side = dropSide(e, tab);
        tab.classList.toggle("drop-before", side === "before"); tab.classList.toggle("drop-after", side === "after");
      },
      ondragleave: () => tab.classList.remove("drop-before", "drop-after"),
      ondrop: (e) => {
        const key = e.dataTransfer?.getData(TAB_DRAG);
        if (!key) return;
        e.preventDefault();
        moveTab(key, t.key, dropSide(e, tab));
      } },
      info.icon, el("span", { class: "tt", text: info.title }), info.sub ? el("span", { class: "ts", text: info.sub }) : null,
      el("button", { type: "button", class: `pin${t.pinned ? "" : " off"}`, title: t.pinned ? "Pinned: click to unpin" : "Pin: keep this tab open",
        text: t.pinned ? "◆" : "◇", onclick: (e) => { e.stopPropagation(); togglePin(t.key); }, ondblclick: (e) => e.stopPropagation() }),
      t.pinned ? null : el("button", { type: "button", class: "tx", title: "Close (middle click works too)", text: "×", onclick: (e) => { e.stopPropagation(); closeTab(t.key); } }));
    return tab;
  }), el("button", { type: "button", class: "tnew", title: "New run", text: "+", onclick: () => openNewRun() }));
  bar.querySelector(".etab.on")?.scrollIntoView({ block: "nearest", inline: "nearest" });
}
$("#tabbar").addEventListener("contextmenu", (e) => { if (e.target === $("#tabbar") || e.target.closest(".tnew")) { e.preventDefault(); tabbarMenu(e.clientX, e.clientY); } });

// The address names the active tab, so a link opens the same thing (#run=…, &step=, &tab=changes|docs, #new, #flow=…).
function hashOf(t) {
  if (!t) return "";
  if (t.kind === "new") return "#new";
  if (t.kind === "profile") return "#profile";
  if (t.kind === "admin") return "#admin";
  if (t.kind === "flow") return t.ref.t === "flow" ? `#flow=${enc(t.ref.id)}` : "";
  if (t.kind === "res") return "";
  const base = `#run=${enc(t.run)}`;
  if (t.kind === "step") return `${base}&step=${enc(t.step)}`;
  if (t.kind === "changes" || t.kind === "docs") return `${base}&tab=${t.kind}`;
  if (t.kind === "file") return t.log ? `${base}&log=${enc(t.step)}` : `${base}&file=${enc(t.path)}`;
  return base;
}
function setHash(t) {
  const h = hashOf(t);
  if (h !== location.hash) history.replaceState(null, "", h || location.pathname);
}
function applyHash() {
  const h = new URLSearchParams(location.hash.slice(1));
  if (h.has("new")) return openNewRun(), true;
  if (h.has("profile")) return openTab({ kind: "profile" }), true;  // me.js
  if (h.has("admin")) return openTab({ kind: "admin" }), true;  // admin.js
  if (h.get("flow")) return openFlows(h.get("flow")), true;  // flows.js
  const run = h.get("run");
  if (!run) return false;
  if (h.get("step")) openTab({ kind: "step", run, step: h.get("step") });
  else if (["changes", "docs"].includes(h.get("tab"))) openTab({ kind: h.get("tab"), run });
  else if (h.get("file")) openTab({ kind: "file", run, path: h.get("file") });
  else if (h.get("log")) openTab({ kind: "file", run, step: h.get("log"), log: true });
  else openTab({ kind: "run", run });
  return true;
}

// ---- panes: one element per kind of tab, drawn for the active tab ---------------------------------

const PANES = ["empty", "run", "step", "changes", "docs", "file", "flow", "res", "new", "profile", "admin"];
function showPane(t) {
  const kind = t?.kind || "empty";
  for (const p of PANES) $(`#pane-${p}`).hidden = p !== kind;
  if (kind === "empty") return renderEmpty();
  if (kind === "run") { enterRunPane(t.run); if (S.detail) renderRunPane(S.detail); loadDetail(t.run, true); }
  else if (kind === "step") { S.stepKey = null; S.stepReveal = true; renderStep(); loadDetail(t.run, true); }
  else if (kind === "changes") { loadChanges(); if (!S.detail) loadDetail(); }
  else if (kind === "docs") { loadDocs(); if (!S.detail) loadDetail(); }
  else if (kind === "file") { loadFileTab(t); if (!S.detail) loadDetail(); }
  else if (kind === "new") renderNewPane();  // newrun.js
  else if (kind === "flow") flShowTab(t.ref);  // flows.js
  else if (kind === "res") resShowTab(t.ref);  // resources.js
  else if (kind === "profile") renderProfile();  // me.js
  else if (kind === "admin") renderAdmin();  // admin.js
}

function leavePane(t) {
  if (t.kind === "run") { SCROLL[t.run] = $("#messages").scrollTop; DRAFT[t.run] = $("#input").value; }
}

function renderEmpty() {
  $("#pane-empty").replaceChildren(el("div", { class: "welcome" },
    el("h2", { text: "myorch console" }),
    el("p", { class: "muted", text: "Pick a run on the left, or start a new run. Click a run to see its conversation; expand it to see its steps. While a step runs, its live output shows at the bottom." }),
    el("div", { class: "row" }, el("button", { text: "+ New run", onclick: () => openNewRun() }),
      el("button", { class: "ghost", text: "Waiting on you", onclick: () => showView("inbox") }),
      el("button", { class: "ghost", text: "Flow definitions", onclick: () => showView("flows") }),
      el("button", { class: "ghost", text: "Resources", onclick: () => showView("resources") }))));
}

// ---- run detail ----------------------------------------------------------------------------------------

const reads = new DetailReads(run => api(`/api/runs/${enc(run)}`), applyDetail, run => watched(run));
function loadDetail(run = S.run, refresh = false) {
  return run ? reads.read(run, run === S.run, refresh) : Promise.resolve();
}
function applyDetail(run, d, e) {
  if (run === S.run) S.retryDetail = !!e && (!e.status || e.status >= 500);
  if (e) {
    if (run === S.run) {
      const t = activeTab();
      S.convKey = S.stepKey = null;
      const msg = el("p", { class: "muted pad", text: `Could not read ${run}: ${e.message}` });
      msg.append(" ", el("button", { class: "ghost small", text: "Retry", onclick: () => loadDetail(run) }));
      if (t?.kind === "run") $("#messages").replaceChildren(msg);
      if (t?.kind === "step") $("#pane-step").replaceChildren(msg);
    }
    return;
  }
  if (d.run_id !== run) return;
  DETAIL.set(run, d);
  if (EXP.has(run)) renderRunTree();
  renderTabbar();
  if (run !== S.run) { if (PANEL.open) renderPanelBar(); return; }
  S.detail = d;
  const t = activeTab();
  if (t?.kind === "run") renderRunPane(d);
  if (t?.kind === "step") {
    const key = S.step + JSON.stringify(findInstance(S.step) || d.tree.find((x) => x.id === S.step) || null);
    if (key !== S.stepKey) { S.stepKey = key; renderStep(); }
  }
  syncPanel(d);
}

function allInstances(d) { return d.tree.flatMap((t) => (t.kind === "step" ? t.instances : t.rounds.flatMap((r) => r.instances))); }

// A node's status: its instances' (worst first), or pending when nothing was created yet.
function aggStatus(insts) {
  if (!insts.length) return "pending";
  for (const s of ["waiting_approval", "waiting_input", "running", "failed", "rejected", "blocked", "cancelled", "pending"]) if (insts.some((i) => i.status === s)) return s;
  return insts.every((i) => i.status === "skipped") ? "skipped" : "succeeded";
}

function findInstanceIn(d, id) {
  for (const t of d.tree) {
    const hit = (t.kind === "step" ? t.instances : t.rounds.flatMap((r) => r.instances)).find((i) => i.id === id);
    if (hit) return hit;
  }
  return null;
}
function findInstance(id) { return S.detail ? findInstanceIn(S.detail, id) : null; }
// The definition of an instance's step (its exec, model, condition), in the tree or inside a loop.
function stepMeta(d, step) {
  return d.tree.find((t) => t.kind !== "loop" && t.id === step) || d.tree.filter((t) => t.kind === "loop").flatMap((t) => t.steps).find((s) => s.id === step) || null;
}

// A run's flow in the Flow manual (the published docs), next to the run's flow definition.
function flowManualLink(role) {
  return role ? el("a", { class: "doc-link", href: `https://leweii.github.io/myorch/workflows/#ch-${encodeURIComponent(role)}`, target: "_blank",
    rel: "noopener", title: `What the ${role} flow does, step by step`, text: "Flow manual ↗" }) : null;
}

function kv(rows) { return el("div", { class: "kv" }, rows.filter(([, v]) => v !== undefined && v !== null && v !== "").map(([k, v]) => el("div", {}, el("span", { class: "k", text: k }), v instanceof Node ? el("span", {}, v) : el("span", { text: String(v) })))); }

// ---- run pane: header, conversation, composer -----------------------------------------------------------

function enterRunPane(run) {
  const box = $("#messages");
  if (box.dataset.run !== run) {
    box.replaceChildren(); box.dataset.run = ""; S.convKey = null;
    $("#runHead").replaceChildren();
    $("#input").value = DRAFT[run] || "";
    $("#sendError").textContent = "";
  }
}

function renderRunPane(d) {
  renderRunHead(d);
  renderConversation(d);
}

function renderRunHead(d) {
  const m = d.mandate || {};
  const all = allInstances(d);
  const done = all.filter((i) => i.status === "succeeded" || i.status === "skipped").length;
  // While the run is active, later steps (after a gate, a when, a loop's next round) do not exist yet: no total then.
  const active = ACTIVE.has(d.status);
  const waits = d.waiting || [];
  const inputs = Object.entries(d.inputs || {}).filter(([, v]) => v !== "");
  const btn = (text, title, fn) => el("button", { type: "button", class: "ghost small", text, title, onclick: fn });
  $("#runHead").replaceChildren(...[
    el("div", { class: "rh1" }, st(shownStatus(d)), el("b", { text: d.labels?.[0] || d.flow }),
      el("span", { class: "muted", text: `${d.labels?.[0] ? `${d.flow} · ` : ""}${d.project || "no project"}` }),
      m.initiator ? el("span", { class: `starter${isMe(m.initiator) ? " me" : ""}`, title: `Started this run (its initiator)${m.requested_at ? `, ${fmtTime(m.requested_at)}` : ""}` },
        el("span", { class: "av", text: m.initiator[0].toUpperCase() }), isMe(m.initiator) ? "started by you" : `started by ${m.initiator}`) : null,
      ...labelChips((d.labels || []).slice(1)),
      el("span", { class: "spacer" }),
      btn("Changes", "Diff against base, review verdict, risk verdict", () => openTab({ kind: "changes", run: d.run_id })),
      btn("Docs", "The workspace's docs/", () => openTab({ kind: "docs", run: d.run_id })),
      btn("Flow definition", `Definition of ${d.flow}`, () => openFlows(d.flow)),
      flowManualLink(d.role)),
    el("div", { class: "rh2" }, el("span", { class: "mono", text: d.run_id }),
      m.requested_at ? el("span", { text: fmtTime(m.requested_at) }) : null,
      m.parent_run ? el("span", { title: `Started by the then: of ${m.parent_run} (depth ${m.depth} of chain ${m.chain_id})`, text: `follows ${m.parent_run}` }) : null,
      ...(d.follow_ups || []).map((f) => el("span", { class: `tag ${f.status === "blocked" ? "bad" : ""}`, title: f.reason || `Follow-up run, depth ${f.depth}`,
        text: f.status === "started" ? `then ${f.next_run}` : `then ${f.flow}: not started` })),
      el("span", { text: active ? `${done} steps done` : `${done}/${all.length} steps done` }),
      ...(active ? waits : []).map((w) => el("button", { type: "button", class: "tag wait", title: w.text || "", onclick: () => openTab({ kind: "step", run: d.run_id, step: w.step }),
        text: `waiting for you · ${w.step}${w.questions ? ` (${w.questions} questions)` : ""}` })),
      ...(d.knowledge || []).map((k) => el("span", { class: `tag k-${k.kind}`, title: `Knowledge, fixed at start: ${k.kind === "mcp" ? k.url : k.version}`,
        text: k.kind === "mcp" ? `${k.name} · mcp` : `${k.name} · ${k.version.replace("sha256:", "").slice(0, 7)}` }))),
    inputs.length ? el("details", { class: "inputs", open: store.get("myorch.inputs.open", false) || null,
      ontoggle: (e) => store.set("myorch.inputs.open", e.currentTarget.open) },
      el("summary", { title: "Show the inputs in full" }, el("span", { class: "ilabel", text: "Inputs" }),
        ...inputs.map(([k, v]) => { const s = String(v).replace(/\s+/g, " ");
          return el("span", { class: "ichip" }, el("span", { class: "k", text: k }), el("span", { text: s.length > 40 ? `${s.slice(0, 40)}…` : s })); })),
      el("div", { class: "igrid" }, inputs.flatMap(([k, v]) => [el("span", { class: "k", text: k }), el("span", { class: "v", text: String(v).slice(0, 2000) })]))) : null]
    .filter(Boolean));
}

// Whether a person a run records (its initiator, who replied or approved) is the one looking: me.js's ME.
// An older run may record a former name. Not known yet (ME still loading): nobody is.
const isMe = (name) => !!name && !!ME.user && (name === ME.user || name === ME.accounts?.former);
const whoSaid = (by) => (!by || isMe(by) ? "You" : by);
const WHAT = { approve: "approved", reject: "rejected", cancel: "cancelled the run", changes: "requested changes for", resume: "re-ran" };

// The instances a resume would run again (RunState.reopen): failed or cancelled, in a run that ended so.
function resumable(d) {
  if (!d || (d.status !== "failed" && d.status !== "cancelled")) return [];
  return allInstances(d).filter((i) => i.status === "failed" || i.status === "cancelled").map((i) => i.id);
}

// A failed or cancelled run continues: the same run, its failed steps again (relay.resume).
async function resumeRun(steps) {
  const what = steps ? `step ${steps.join(", ")}` : "all failed and cancelled steps";
  if (!confirm(`Continue ${S.run}: re-run ${what}, and the later steps they blocked. Steps that succeeded keep their results.`)) return;
  $("#sendError").textContent = "";
  try {
    await api(`/api/runs/${enc(S.run)}/do/resume`, { method: "POST", body: steps ? { steps } : {} });
    S.convKey = null; loadDetail(S.run, true); loadRuns();
  } catch (e) { const m = `Not continued: ${e.message}`; $("#sendError").textContent = m; if (activeTab()?.kind !== "run") alert(m); }
}

function renderConversation(d) {
  const conv = d.conversation;
  const key = JSON.stringify([d.run_id, conv, d.ra]);
  if (key === S.convKey) return;  // nothing new: keep the scroll position
  S.convKey = key;
  const box = $("#messages");
  const fresh = box.dataset.run !== d.run_id;
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  const typing = document.activeElement?.dataset?.qkey ? document.activeElement : null;  // an answer box (questionsGate)
  const items = conv.items.filter((it) => !(d.ra && it.kind === "approval" && it.step === "ra-release")).map(renderItem);
  if (d.ra) items.unshift(raReview(d.ra));
  box.replaceChildren(...items);
  if (typing && box.contains(document.activeElement) === false) {
    const again = [...box.querySelectorAll("textarea[data-qkey]")].find((t) => t.dataset.qkey === typing.dataset.qkey);
    if (again) { again.focus({ preventScroll: true }); again.setSelectionRange(typing.selectionStart, typing.selectionEnd); }
  }
  if (fresh) box.scrollTop = SCROLL[d.run_id] ?? (d.ra ? 0 : box.scrollHeight);
  else if (atBottom && !d.ra) box.scrollTop = box.scrollHeight;
  box.dataset.run = d.run_id;
  renderComposer(d, conv.target);
}

function bubble(cls, who, ...kids) {
  return el("div", { class: `msg ${cls}` }, who ? el("div", { class: "who", text: who }) : null, el("div", { class: "bubble" }, ...kids));
}

// A message that carried attachments ends with their placeholders and paths (attachments.py attach_block):
// show the files, not the paths. Messages from before files: "[myorch: attached images]", paths only.
const PLACEHOLDER = /\[(?:image|file) \d{1,2}(?:: [^\[\]\n]{1,120})?\]/g;
function splitAttachments(text) {
  const t = text || "", m = /\n\n\[myorch: attached (?:files|images)\]\n/.exec(t);
  if (!m) return { text: t, files: [] };
  const files = [...t.slice(m.index).matchAll(/^- (\[[^\n]*?\] )?\/sandbox\/workspace\/(docs\/attachments\/[0-9a-f]{16}\.([a-z]+))/gm)]
    .map(([, label, path, ext], n) => ({ label: (label || `[image ${n + 1}]`).trim(), path, image: ["png", "jpg", "gif", "webp"].includes(ext) }));
  return { text: t.slice(0, m.index).replace(/^\((?:Images|Attachments) only\.\)$/, ""), files };
}

// The text with its placeholders marked, so you see where each attachment belongs.
function withPlaceholders(text) {
  const out = [];
  let at = 0;
  for (const m of text.matchAll(PLACEHOLDER)) {
    if (m.index > at) out.push(text.slice(at, m.index));
    out.push(el("span", { class: "att-ph", text: m[0] }));
    at = m.index + m[0].length;
  }
  out.push(text.slice(at));
  return el("div", { class: "pre" }, ...out);
}

function attachmentsView(files) {
  if (!files.length) return null;
  return el("div", { class: "shots" }, files.map((f) => {
    const url = `/api/runs/${enc(S.run)}/raw?path=${encodeURI(f.path)}`;
    const name = (f.label.match(/^\[file \d+: (.*)\]$/) || [])[1] || "";
    return f.image
      ? el("a", { class: "shot", href: url, target: "_blank", rel: "noopener", title: "Open the image" },
        el("img", { src: url, alt: f.label, loading: "lazy" }), el("span", { class: "cap", text: f.label.slice(1, -1) }))
      : el("a", { class: "shot file", href: `${url}&name=${encodeURIComponent(name || f.path.split("/").pop())}`, title: "Download the file" },
        el("span", { class: "ext", text: f.path.split(".").pop().toUpperCase() }), el("span", { class: "cap", text: f.label.slice(1, -1) }));
  }));
}

// A script step that crashed leaves no manifest; the generic fallback ("the agent did not write a valid
// manifest.json") would blame an agent that is not there. Its log has the real error.
const scriptCrashed = (i, exec) => exec === "script" && i.manifest_status === "manifest_missing" && !!i.exit_code;
const stepSummary = (i, exec, onPage = false) => scriptCrashed(i, exec)
  ? `The script exited with code ${i.exit_code} before writing its result.${onPage ? "" : " Open the step for the end of its log."}` : i.summary;

function renderItem(it) {
  if (it.kind === "request") {
    const who = !it.by ? "The request" : isMe(it.by) ? "You started this run" : `Started by ${it.by}`;
    const { text, files } = splitAttachments(it.text);
    return bubble(`user${it.by && !isMe(it.by) ? " other" : ""}`, `${who}${it.at ? ` · ${fmtTime(it.at)}` : ""}`,
      withPlaceholders(text || (files.length ? "" : "(the original text was not recorded)")), attachmentsView(files));
  }
  if (it.kind === "step") {
    const [icon] = EXEC[it.exec] || ["·"];
    const insts = it.instances;
    const status = aggStatus(insts);
    const name = `${it.step}${it.round ? ` · round ${it.round}` : ""}`;
    return el("div", { class: `event s-${status}`, title: "Open this step", onclick: () => openTab({ kind: "step", run: S.run, step: insts[0].id }) },
      el("div", { class: "eh" }, st(status), el("span", { class: `ic k-${it.exec}`, text: icon }), el("b", { text: name }),
        insts[0].model ? el("span", { class: "tag", text: insts[0].model.replace("claude-", "") }) : null,
        insts.length > 1 ? el("span", { class: "muted small", text: ` ×${insts.length} parallel` }) : null,
        status === "running" ? el("button", { type: "button", class: "ghost small", text: "Live output", title: "See its output in the bottom panel",
          onclick: (e) => { e.stopPropagation(); panelOpen(S.run, insts.find((i) => i.status === "running")?.id || insts[0].id); } }) : null),
      insts.map((i) => (i.summary || i.error) ? el("div", { class: "es" }, insts.length > 1 ? el("span", { class: "muted", text: `x${i.replica} ` }) : null,
        el("span", { class: i.error || scriptCrashed(i, it.exec) ? "err" : "", text: i.error || stepSummary(i, it.exec) })) : null));
  }
  if (it.kind === "step_result") {  // what a step that asked questions concluded, after the conversation
    const insts = it.instances, status = aggStatus(insts);
    return el("div", { class: `event s-${status}`, title: "Open this step", onclick: () => openTab({ kind: "step", run: S.run, step: insts[0].id }) },
      el("div", { class: "eh" }, st(status), el("b", { text: `${it.step}${it.round ? ` · round ${it.round}` : ""} · result` })),
      insts.map((i) => (i.summary || i.error) ? el("div", { class: "es" }, insts.length > 1 ? el("span", { class: "muted", text: `x${i.replica} ` }) : null,
        el("span", { class: i.error || scriptCrashed(i, it.exec) ? "err" : "", text: i.error || stepSummary(i, it.exec) })) : null));
  }
  if (it.kind === "question") {
    return bubble(`agent${it.answered ? " answered" : " asking"}`, `${it.step}${it.answered ? "" : " · waiting for your reply"}`,
      el("div", { class: "pre", text: it.text }),
      it.options?.length ? el("ol", { class: "opts" }, it.options.map((o) => el("li", { text: o }))) : null);
  }
  if (it.kind === "said") {
    const { text: said, files } = it.what === "reply" ? splitAttachments(it.text) : { text: it.text, files: [] };
    const text = it.what === "reply" ? said : `${WHAT[it.what] || it.what} ${it.step || ""}${it.text ? `: ${it.text}` : ""}`;
    return bubble(`user${it.by && !isMe(it.by) ? " other" : ""}`, `${whoSaid(it.by)}${it.at ? ` · ${fmtTime(it.at)}` : ""}${it.what === "reply" ? ` → ${it.step}` : ""}`,
      text ? withPlaceholders(text) : null, attachmentsView(files));
  }
  if (it.kind === "approval" && it.questions?.length) return questionsGate(it);
  if (it.kind === "approval") {
    return bubble("agent asking", `${it.step} · waiting for your approval`, el("div", { text: it.missing || `${it.needed} approval(s) needed` }),
      el("div", { class: "small muted", text: `Approved by: ${it.approvals.join(", ") || "nobody"}` }),
      el("button", { class: "ghost small", text: "See changes and review verdict", onclick: () => openTab({ kind: "changes", run: S.run }) }));
  }
  if (it.kind === "pr") return el("div", { class: "event s-succeeded" }, el("div", { class: "eh" }, el("span", { class: "ic k-pr", text: "PR" }), el("b", { text: "PR opened " }), el("a", { href: it.url, target: "_blank", rel: "noopener", text: it.url })));
  if (it.kind === "watchdog") {  // myorch/watchdog.py: alive but not getting anywhere; the user decides
    return bubble("agent asking watchdog", `WATCHDOG · ${it.step} · ${it.label}`,
      el("div", { class: "pre", text: it.reason }),
      it.evidence ? el("pre", { class: "small", text: it.evidence }) : null,
      el("div", { class: "small muted", text: "The watchdog only alerts; it takes no action. You can cancel this run or let it go on." }),
      el("button", { class: "ghost small", text: "Got it", onclick: async () => {
        try { await api(`/api/runs/${enc(S.run)}/do/dismiss`, { method: "POST", body: { text: it.alert } }); S.convKey = null; loadDetail(S.run, true); loadRuns(); }
        catch (e) { $("#sendError").textContent = e.message; }
      } }));
  }
  if (it.kind === "end") {
    const line = el("div", { class: `endline s-${it.status}`, text: { succeeded: "✓ Run succeeded", failed: "✗ Run failed", cancelled: "⊘ Run cancelled" }[it.status] || it.status });
    const buttons = [
      resumable(S.detail).length ? el("button", { class: "ghost small", text: "Re-run failed steps", title: "The same run goes on: failed and cancelled steps run again; succeeded steps keep their results",
        onclick: () => resumeRun(null) }) : null,
      canContinue(S.detail) ? el("button", { class: "ghost small", text: continueLabel(S.detail), title: continuation(S.detail).spec.continue.title || "",
        onclick: continueRun }) : null].filter(Boolean);  // newrun.js
    return buttons.length ? el("div", {}, line, el("div", { class: "resumebar" }, ...buttons)) : line;
  }
  return el("div");
}

// ---- questions at a gate (approval.questions) -----------------------------------------------------------
// Each question is answered and saved on its own (relay.answer): the answer stays with the run, with who
// and when. "Update the cases" sends every saved answer back into the gate's loop (a change request);
// "Done" approves. The boxes keep what was typed while the page redraws (QA.draft), and a saved answer
// shows at once (QA.saved) until the run's own event brings it back.

const QA = { draft: {}, editing: new Set(), saved: {}, open: new Set(), busy: new Set(), note: {} };
const qaKey = (step, qid) => `${S.run}|${step}|${qid}`;
function qaRedraw() { S.convKey = null; if (S.detail) renderConversation(S.detail); }

const raPhase = { questions: "Needs answers", approval: "Awaiting approval", checking: "Verifying",
  released: "Released", rejected: "Returned", invalid: "Not released", unavailable: "Status unavailable", legacy: "Historical review" };
const raShort = { ...raPhase, questions: "Q&A", approval: "Review", legacy: "History", invalid: "Stopped" };
function raKey(it, id = "") {
  const b = it.binding;
  return JSON.stringify([it.viewer, b.run, b.requirement, b.version, b.round, b.resume, id, it.answers[id]?.version || 0]);
}

function raReview(it) {
  const b = it.binding, review = it.value?.review, phase = it.phase;
  const row = (...kids) => el("div", { class: "ra-row" }, ...kids);
  const tag = (text, tone = "") => el("span", { class: `tag ${tone}`, text });
  const sub = (text) => el("span", { class: "muted small", text });
  const title = row(el("strong", { text: "RA Verify" }), b && tag(b.ticket), el("span", { class: "spacer" }),
    tag(raPhase[phase], phase === "released" ? "ok" : it.editable ? "wait" : ""));
  const card = el("section", { class: `msg ra-review ra-${phase}` }, title);
  if (!review) {
    card.append(sub(({ legacy: "Read only · This run predates release tracking. Repeat CK1 before planning.",
      invalid: "No valid conclusion. Check the failed step and repeat CK1.",
      unavailable: "Could not confirm the review. Reload the run before taking action." })[phase] || "Checking requirements and code evidence…"));
    return card;
  }
  const busy = QA.busy.has(raKey(it)), pending = it.questions.filter((q) => !it.answers[q.id]).length;
  const editing = it.questions.some((q) => QA.editing.has(raKey(it, q.id)));
  const approved = it.decisions.at(-1);
  const heading = phase === "released" ? (approved.kind === "auto" ? "Automatically released" : `Approved by ${approved.by}`)
    : phase === "questions" ? `${pending} required answer${pending === 1 ? "" : "s"} remaining`
    : phase === "approval" ? (it.questions.length ? "Answers ready for review" : "Review the revised conclusion")
    : phase === "rejected" ? `Returned by ${approved.by}` : raPhase[phase];
  const caption = phase === "released" ? `${fmtTime(approved.at)} · CK3 can now be started separately.`
    : phase === "rejected" || phase === "invalid" ? "No release. Repeat CK1 to verify a new requirement."
    : phase === "checking" ? "Checking the approved version. CK3 is not released."
    : it.questions.length ? "Approval sends these answers for verification. A new PASS still needs your approval."
    : "The machine review passed. Only explicit approval releases this version for CK3.";
  card.append(el("div", { class: "ra-summary" }, row(sub(`Machine · round ${b.round}`),
    tag(review.verdict, review.verdict === "PASS" ? "ok" : "wait"), el("span", { class: "spacer" }),
    it.questions.length ? sub(`${it.questions.length - pending} / ${it.questions.length} saved`) : null),
    el("h3", { text: heading }), sub(caption),
    it.questions.length ? el("progress", { max: it.questions.length, value: it.questions.length - pending }) : null));
  const section = (label, lines) => lines.length ? el("div", { class: "ra-block" }, el("b", { text: label }),
    lines.map((text) => el("div", { class: "pre", text }))) : null;
  const evidence = el("details", { class: "ra-evidence", open: !it.questions.length || QA.open.has(raKey(it)) ? "" : null,
    ontoggle: (e) => e.target.open ? QA.open.add(raKey(it)) : QA.open.delete(raKey(it)) },
    el("summary", { text: `Review basis  ·  ${review.acceptance.length} ${review.acceptance.length === 1 ? "criterion" : "criteria"}  /  ${review.technical.length} code reference${review.technical.length === 1 ? "" : "s"}` }),
    section("Scope", review.scope), section("Out of scope", review.excluded),
    section("Acceptance", review.acceptance.map((a) => `${a.id}  ·  ${a.expected}  —  ${a.source}`)),
    section("Code evidence", review.technical.map((f) => `${f.file}:${f.line}  ·  ${f.fact}`)),
    section("Snapshot", [b.run, `Requirement  ${b.requirement}`, `Conclusion  ${b.version}`, `Code  ${it.value.preBase}`]));
  card.append(evidence);
  for (const decision of it.decisions.filter((d) => d.kind === "recheck")) {
    card.append(el("details", { class: "ra-evidence", open: phase === "approval" ? "" : null },
      el("summary", { text: `Round ${decision.binding.round} · answers approved by ${decision.by} · ${fmtTime(decision.at)}` }),
      decision.answers.map((a) => section(a.question, [a.answer, `${a.by} · ${fmtTime(a.at)} · v${a.version}`]))));
  }
  for (const q of it.questions) card.append(qaCard(it, q, it.answers[q.id], it.editable));
  if (it.editable) {
    const decide = (action) => {
      const message = action === "reject" ? "Return this review without releasing it?" : it.questions.length
        ? "Approve these saved answers and run verification again? This does not release CK3."
        : "Approve this PASS and release it for CK3? No downstream task will start.";
      if (confirm(`${b.ticket} · round ${b.round} · revision ${b.revision}\n${message}`)) raSend(it, action);
    };
    card.append(row(el("button", { class: "ghost", text: "Return", disabled: busy ? "" : null, onclick: () => decide("reject") }),
      sub(editing ? "Save or cancel edits first" : `Revision ${b.revision}`), el("span", { class: "spacer" }),
      el("button", { class: "ra-approve", text: busy ? "Confirming…" : "Approve and continue",
        disabled: busy || editing || pending ? "" : null, onclick: () => decide("approve") })));
  } else if (["questions", "approval"].includes(phase)) card.append(sub("Read only · A run decider must approve."));
  if (QA.note[b.run]) card.append(el("div", { class: "err", role: "alert", text: QA.note[b.run] }));
  return card;
}

async function raSend(it, action, question = "") {
  const { run } = it.binding, key = raKey(it), k = raKey(it, question);
  const text = question ? (QA.draft[k] || "").trim() : "";
  if (QA.busy.has(key)) return;
  if (question && !text) { QA.note[k] = "Write the answer first."; qaRedraw(); return; }
  delete QA.note[run]; QA.busy.add(key); qaRedraw();
  try {
    await api(`/api/runs/${enc(run)}/do/ra`, { method: "POST", signal: AbortSignal.timeout(22000),
      body: { binding: it.binding, viewer: it.viewer, action, question, text } });
    delete QA.draft[k]; delete QA.note[k]; QA.editing.delete(k);
  } catch (e) { QA.note[run] = `Update not confirmed: ${e.message} Check the current revision.`; }
  await loadDetail(run, true);
  QA.busy.delete(key);
  if (run === S.run) qaRedraw();
  loadRuns();
}

// The answer to show: one just saved here, else the run's record, else what the document already held.
function qaAnswer(it, q) {
  const k = qaKey(it.step, q.id), rec = it.answers?.[q.id], mine = QA.saved[k];
  if (mine && rec?.text === mine.text) delete QA.saved[k];
  else if (mine) return { ...mine, pending: true };
  if (rec) return rec;
  return q.answer ? { text: q.answer, doc: true } : null;
}

function questionsGate(it) {
  const may = S.detail?.can_act !== false;
  const answers = it.questions.map((q) => qaAnswer(it, q));
  const answered = answers.filter(Boolean).length;
  const openBlocking = it.questions.filter((q, n) => q.blocking && !answers[n]).length;
  const unsaved = it.questions.filter((q, n) => {
    const t = (QA.draft[qaKey(it.step, q.id)] || "").trim();
    return t && t !== answers[n]?.text;
  }).length;
  const counts = `${it.questions.length} question${it.questions.length === 1 ? "" : "s"} · ${answered} answered${openBlocking ? ` · ${openBlocking} blocking still open` : ""}`;
  const foot = may
    ? el("div", { class: "qa-foot" },
      el("button", { type: "button", text: `Update the cases with these answers (${answered})`, disabled: answered ? null : "",
        title: answered ? "The steps before this gate run again with every saved answer; then it asks again" : "Save at least one answer first",
        onclick: () => qaSendBack(it, answered, unsaved) }),
      el("button", { type: "button", class: "ghost", text: "Done, continue without updating", title: "Approve: the run goes on with the cases as they are",
        onclick: () => qaDone(it, openBlocking, unsaved) }))
    : el("div", { class: "small muted", text: `Only ${(S.detail?.deciders || []).join(", ") || "the initiator"} can answer.` });
  return bubble("agent asking qa-gate", `${it.step} · waiting for answers`,
    el("div", { class: "qa-intro" }, el("b", { text: counts }),
      el("div", { class: "small muted", text: "Answer each question and save it on its own; saved answers stay with the run. When you have what you need, update the cases." })),
    it.questions.map((q, n) => qaCard(it, q, answers[n], may)), foot);
}

function qaCard(it, q, ans, may) {
  const k = it.binding ? raKey(it, q.id) : qaKey(it.step, q.id);
  const editing = may && (!ans || QA.editing.has(k));
  const refs = Object.entries(q.refs || {}).map(([label, v]) => `${label} ${v}`).join(" · ");
  let detail = null;
  if (q.detail_html) {
    const md = el("div", { class: "md" });
    md.innerHTML = q.detail_html;  // rendered by the server without raw HTML (ui/app.py render_md)
    detail = el("details", { class: "qa-detail", open: QA.open.has(k) ? "" : null,
      ontoggle: (e) => (e.currentTarget.open ? QA.open.add(k) : QA.open.delete(k)) }, el("summary", { text: "Background" }), md);
  }
  let body;
  if (editing) body = qaForm(it, q, ans, k);
  else if (ans) {
    const meta = ans.doc ? "In the document from an earlier round"
      : [ans.by, fmtTime(ans.at), ans.version > 1 ? `edited (${ans.version})` : "", ans.pending ? "saving…" : ""].filter(Boolean).join(" · ");
    body = el("div", { class: "qa-answer" }, el("div", { class: "pre", text: ans.text }),
      el("div", { class: "qa-meta" }, el("span", { text: meta }),
        may ? el("button", { type: "button", class: "ghost small", text: "Edit", onclick: () => { QA.editing.add(k); QA.draft[k] ??= ans.text; qaRedraw(); } }) : null));
  } else body = el("div", { class: "qa-meta", text: "Not answered yet." });
  return el("div", { class: `qa-card${q.blocking && !ans ? " blocking" : ""}`, "data-q": q.id },
    el("div", { class: "qa-head" }, el("span", { class: "qa-id", text: it.binding ? `${q.id.startsWith("G-") ? "Technical gap" : "Product question"} ${it.questions.indexOf(q) + 1}` : q.id }),
      it.binding && ans ? null : el("span", { class: `tag${q.blocking ? " wait" : ""}`, text: q.blocking ? "blocking" : "not blocking" }),
      ans ? el("span", { class: "tag ok", text: ans.pending ? "saving…" : "answered" }) : null),
    el("div", { class: "qa-text", text: q.text }), refs ? el("div", { class: "qa-refs", text: refs }) : null, detail, body);
}

function qaForm(it, q, ans, k) {
  const busy = QA.busy.has(it.binding ? raKey(it) : k);
  const ta = el("textarea", { class: "qa-input", rows: "3", maxlength: "4000", "data-qkey": k, placeholder: "The answer, in the PM's words", disabled: busy ? "" : null });
  ta.value = QA.draft[k] ?? "";
  const note = el("span", { class: `qa-note${QA.note[k] ? " err" : ""}`, text: QA.note[k] || "" });
  if (it.binding) ta.placeholder = "Clarify this point and cite the source…";
  const save = el("button", { type: "button", class: "small", text: busy ? "Saving…" : "Save answer", disabled: busy ? "" : null,
    onclick: () => it.binding ? raSend(it, "answer", q.id) : qaSave(it.step, q.id, k) });
  ta.addEventListener("input", () => { QA.draft[k] = ta.value; if (QA.note[k]) { delete QA.note[k]; note.textContent = ""; } });
  ta.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); save.click(); } });
  const cancel = ans ? el("button", { type: "button", class: "ghost small", text: "Cancel", onclick: () => { QA.editing.delete(k); delete QA.draft[k]; delete QA.note[k]; qaRedraw(); } }) : null;
  return el("div", { class: "qa-form" }, ta, el("div", { class: "qa-actions" }, save, cancel, note,
    el("span", { class: "spacer" }), el("span", { class: "muted small", text: "⌘/Ctrl+Enter saves" })));
}

async function qaSave(step, qid, k) {
  const text = (QA.draft[k] || "").trim(), run = S.run;
  if (!text) { QA.note[k] = "Write the answer first."; qaRedraw(); return; }
  QA.busy.add(k); qaRedraw();
  try {
    await api(`/api/runs/${enc(run)}/do/answer`, { method: "POST", body: { step, question: qid, text } });
    QA.saved[k] = { text, by: ME.user, at: new Date().toISOString() };
    delete QA.draft[k]; delete QA.note[k]; QA.editing.delete(k);
  } catch (e) { QA.note[k] = `Not saved: ${e.message}`; }
  QA.busy.delete(k);
  if (run === S.run) { qaRedraw(); loadDetail(run, true); }
}

async function qaSendBack(it, answered, unsaved) {
  const warn = unsaved ? `\n\n${unsaved} box${unsaved === 1 ? " has" : "es have"} text that is not saved; it is not sent.` : "";
  if (!confirm(`Send ${answered} answer${answered === 1 ? "" : "s"} back? The steps before ${it.step} run again and update the cases with every saved answer; then ${it.step} asks again.${warn}`)) return;
  await qaDecide("changes", it.step);
}

async function qaDone(it, openBlocking, unsaved) {
  const warn = [openBlocking ? `${openBlocking} blocking question${openBlocking === 1 ? " has" : "s have"} no answer.` : "",
    unsaved ? `${unsaved} box${unsaved === 1 ? " has" : "es have"} text that is not saved.` : ""].filter(Boolean).join(" ");
  if (!confirm(`Finish ${it.step} without updating the cases? The run goes on with the cases as they are.${warn ? `\n\n${warn}` : ""}`)) return;
  await qaDecide("approve", it.step);
}

async function qaDecide(action, step) {
  $("#sendError").textContent = "";
  try {
    await api(`/api/runs/${enc(S.run)}/do/${action}`, { method: "POST", body: { step, text: "" } });
    S.convKey = null;
    await loadDetail(S.run, true); loadRuns();
  } catch (e) { $("#sendError").textContent = `Not done: ${e.message}`; }
}

function renderComposer(d, target) {
  if (d.ra && target.step === "ra-release") target = { mode: "ra" };
  S.target = target;
  const input = $("#input"), send = $("#sendBtn"), hint = $("#composerHint");
  // Anyone who sees the run's project answers, approves, cancels or re-runs it (deciders null). A run
  // that names its deciders (started before 2026-12-02 on a signed-in server, or a project.yaml's
  // approvers without sign-in) lets only them; the server refuses the others too.
  const may = d.can_act !== false, deciders = (d.deciders || []).join(", ");
  const asks = target.mode === "approve" && target.questions;  // approval.questions: sent back from the questions themselves
  $("#approveBar").hidden = target.mode !== "approve" || !may;
  $("#changesBtn").hidden = !d.can_request_changes || asks;
  $("#seeChanges").hidden = asks;
  $("#approveBtn").textContent = asks ? "Done, continue" : "Approve";
  $("#cancelRunBtn").hidden = d.status !== "running" || !may;
  const retry = resumable(d);
  $("#resumeRunBtn").hidden = !retry.length || !may;
  $("#resumeRunBtn").title = retry.length ? `Re-run: ${retry.join(", ")}, and the later steps they blocked` : "";
  $("#continueRunBtn").hidden = !canContinue(d);  // newrun.js: a flow input with a `continue` spec
  if (canContinue(d)) $("#continueRunBtn").textContent = continueLabel(d);
  let label, placeholder, can = true;
  if (target.mode === "reply") {
    label = `To → ${target.step} (waiting for your reply)`;
    placeholder = target.options?.length ? `The reply goes verbatim to ${target.step}. Reply with an option number or write your own answer.` : `The reply goes verbatim to ${target.step}. It continues its earlier session.`;
    hint.textContent = target.others?.length ? `Also waiting on you: ${target.others.join(", ")}. Handle them after this one.` : "Enter sends. Shift+Enter adds a new line.";
  } else if (target.mode === "approve") {
    label = asks ? `${target.step} waits for answers: save each one in its question above, then update the cases or finish`
      : `${target.step} waits for your approval: ${target.missing}`;
    placeholder = "Approval note (optional). Recorded with the approval or rejection.";
    hint.textContent = asks ? "Each answer is saved on its own, in the questions above." : "Look at Changes before you decide.";
    can = false;
  } else if (target.mode === "ra") {
    label = `RA Verify · ${raPhase[d.ra.phase]}`;
    placeholder = d.ra.editable ? "Review and decide in the card above." : "Read only";
    hint.textContent = "";
    can = false;
  } else if (target.mode === "busy") {
    label = `Running: ${target.running.join(", ") || "scheduling"}`;
    placeholder = "You cannot talk to a running step. Send when it asks, needs approval or ends.";
    hint.textContent = "";
    can = false;
  } else {
    label = `Run ended (${target.status})`;
    placeholder = retry.length ? `Failed steps: ${retry.join(", ")}. Fix the cause, then click "Re-run failed steps" at the bottom right to continue this run.`
      : canContinue(d) && continueEnded(d) ? continueEnded(d)
      : "This run has ended. To make more changes, click \"+\" to start a new run.";
    hint.textContent = retry.length ? "Steps that succeeded keep their results and do not run again." : "";
    can = false;
  }
  if (!may && (target.mode === "reply" || target.mode === "approve")) {
    label = `${target.step} waits for ${deciders || "the initiator"}`;
    placeholder = `Only ${deciders || "the initiator"} can answer or approve this run (its initiator and the project's approvers).`;
    hint.textContent = "";
    can = false;
  }
  const decide = target.mode === "approve" && may;
  const attach = target.mode === "reply" && target.kind === "question" && may;
  $("#attachBtn").hidden = !attach;
  if (attach) hint.textContent = `${hint.textContent} Paste (Ctrl/Cmd+V), drop or attach images and files (Excel, PDF, CSV…); each gets a placeholder in your text.`.trim();
  renderAttachBar();
  $("#target").textContent = label;
  $("#target").className = `target mode-${target.mode}`;
  // Nothing to write (running or ended): one row with the status, the explanation and the buttons,
  // instead of a disabled text box. The text box is kept for replies and approval notes.
  const compact = !can && !decide;
  $("#composer").classList.toggle("compact", compact);
  if (compact) hint.textContent = [placeholder, hint.textContent].filter(Boolean).join(" ");
  hint.title = compact ? hint.textContent : "";
  input.placeholder = placeholder;
  input.disabled = !(can || decide);
  send.hidden = !can;
}

async function sendMessage() {
  await adding;
  const text = $("#input").value, run = S.run, imgs = canAttach() ? attachments().slice() : [];
  $("#sendError").textContent = "";
  if (!run || S.target?.mode !== "reply" || (!text.trim() && !imgs.length)) return;
  $("#sendBtn").disabled = true;
  try {
    const paths = [];  // each file goes up on its own (raw bytes), then the reply names them
    for (const [n, a] of imgs.entries()) {
      $("#sendBtn").textContent = `Uploading ${n + 1}/${imgs.length}…`;
      const r = await fetch(`/api/runs/${enc(run)}/attachments?name=${encodeURIComponent(a.file.name || "")}`, { method: "POST", headers: { "X-Myorch-UI": "1" }, body: a.file });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
      paths.push({ path: d.path, name: a.file.name || "", label: a.label });
    }
    await api(`/api/runs/${enc(run)}/do/reply`, { method: "POST", body: { step: S.target.step, text, files: paths } });
    $("#input").value = ""; delete DRAFT[run];
    ATTACH[run] = []; renderAttachBar();
    S.convKey = null;
    await loadDetail(S.run, true);
  } catch (e) { $("#sendError").textContent = `Not sent: ${e.message}`; }
  $("#sendBtn").textContent = "Send";
  $("#sendBtn").disabled = false;
}

// ---- attachments in a message --------------------------------------------------------------------------
// Pasted (Ctrl/Cmd+V), dropped or picked files wait under the box and go with Send (a reply to an agent
// that asked) or Start (the request of a new run). Each one puts its placeholder ("[image 1]",
// "[file 2: mapping.xlsx]") where the cursor is, so the text says which file it means; the agents get the
// same placeholders with the paths (attachments.py). The page may only show data: images, so an image's
// thumbnail is a small canvas copy; the file itself is what is uploaded.
// A slot is where the files belong: a run id (its reply box), or "new" (the new-run form).

const ATTACH = {};  // slot -> [{file, thumb, label}], kept like DRAFT while you look at other runs
const ATTACH_MAX = 10, ATTACH_MAX_BYTES = 10_000_000, IMAGE_MAX_BYTES = 5_000_000;
const IMAGE_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"];
const FILE_EXTS = ["pdf", "xlsx", "xls", "docx", "doc", "pptx", "ppt", "csv", "tsv", "txt", "md", "json", "yaml", "yml", "xml", "log", "sql"];
const attachments = (slot = S.run) => (slot ? (ATTACH[slot] ||= []) : []);
const canAttach = (slot = S.run) => slot === "new" || (S.target?.mode === "reply" && S.target.kind === "question");
const attachBar = (slot) => $(slot === "new" ? "#nrAttachBar" : "#attachBar");
const attachNote = (slot) => $(slot === "new" ? "#nrError" : "#sendError");
const attachBox = (slot) => $(slot === "new" ? "#nrMessage" : "#input");
const extOf = (f) => (f.name || "").includes(".") ? f.name.split(".").pop().toLowerCase() : "";

async function thumbOf(file) {
  const bmp = await createImageBitmap(file);
  const k = Math.min(1, 128 / Math.max(bmp.width, bmp.height)), c = document.createElement("canvas");
  c.width = Math.max(1, Math.round(bmp.width * k)); c.height = Math.max(1, Math.round(bmp.height * k));
  c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
  bmp.close();
  return c.toDataURL("image/jpeg", 0.75);
}

// The placeholder goes where the cursor is, with a space on each side when it touches text.
function insertPlaceholder(box, text) {
  const v = box.value, a = box.selectionStart ?? v.length, b = box.selectionEnd ?? a;
  const before = a && !/\s$/.test(v.slice(0, a)) ? " " : "", after = b < v.length && !/^\s/.test(v.slice(b)) ? " " : "";
  box.value = v.slice(0, a) + before + text + after + v.slice(b);
  const at = a + before.length + text.length + after.length;
  box.setSelectionRange(at, at);
  box.dispatchEvent(new Event("input", { bubbles: true }));  // keeps the draft
}

let adding = Promise.resolve();  // additions run one after another; a send waits for them, so a quick Send loses no file
const addImages = (files, slot = S.run) => (adding = adding.then(() => addImagesNow(files, slot)));

async function addImagesNow(files, slot) {
  const list = attachments(slot), box = attachBox(slot);
  let note = "";
  for (const f of files) {
    const image = IMAGE_TYPES.includes(f.type), name = f.name && !/^image\.\w+$/.test(f.name) ? f.name : "";
    if (!image && !FILE_EXTS.includes(extOf(f))) { note = `${f.name || "This file"} cannot be attached: images, PDF, Word, Excel, PowerPoint and text files (CSV, TXT, JSON…) only.`; continue; }
    if (f.size > (image ? IMAGE_MAX_BYTES : ATTACH_MAX_BYTES)) { note = `${f.name || "The image"} is larger than ${(image ? IMAGE_MAX_BYTES : ATTACH_MAX_BYTES) / 1_000_000} MB.`; continue; }
    if (list.length >= ATTACH_MAX) { note = `At most ${ATTACH_MAX} files in one message.`; break; }
    let thumb = null;
    if (image) { try { thumb = await thumbOf(f); } catch { note = `${f.name || "The pasted image"} cannot be read as an image.`; continue; } }
    const n = Math.max(0, ...list.map((a) => a.n)) + 1;
    const label = image ? `[image ${n}]` : `[file ${n}: ${(f.name || `file.${extOf(f)}`).replace(/[[\]\n]/g, "").slice(0, 120)}]`;
    list.push({ file: f, thumb, label, n, name: name || f.name || "" });
    if (slot === "new" || S.run === slot) insertPlaceholder(box, label);
  }
  if (slot === "new" || S.run === slot) { attachNote(slot).textContent = note; renderAttachBar(slot); }
}

function removeAttachment(slot, i) {
  const list = attachments(slot), [a] = list.splice(i, 1), box = attachBox(slot);
  if (a && (slot === "new" || S.run === slot)) {
    box.value = box.value.split(a.label).join("").replace(/ {2,}/g, " ");
    box.dispatchEvent(new Event("input", { bubbles: true }));
  }
  renderAttachBar(slot);
}

function renderAttachBar(slot = S.run) {
  const list = attachments(slot), bar = attachBar(slot);
  bar.hidden = !list.length || !canAttach(slot);
  bar.replaceChildren(...list.map((a, i) => el("div", { class: `thumb${a.thumb ? "" : " file"}`, title: `${a.file.name || "pasted image"} · ${Math.max(1, Math.round(a.file.size / 1024))} KB` },
    a.thumb ? el("img", { src: a.thumb, alt: "" }) : el("span", { class: "ext", text: extOf(a.file).toUpperCase() || "FILE" }),
    el("span", { class: "cap", text: a.label.slice(1, -1) }),
    el("button", { type: "button", class: "rm", title: "Remove (and its placeholder)", text: "×", onclick: () => removeAttachment(slot, i) }))));
}

const toBase64 = (file) => new Promise((res, rej) => {
  const r = new FileReader();
  r.onload = () => res(String(r.result).split(",")[1]);
  r.onerror = () => rej(new Error(`Cannot read ${file.name || "the file"}.`));
  r.readAsDataURL(file);
});

// Paste, drop and a button for one box. slotOf: where the files go now; null when nothing can take them.
function wireImages({ box, zone, button, input, slotOf }) {
  const filesOf = (list) => [...(list || [])];
  const take = (files) => {
    const slot = slotOf();
    if (!slot || !canAttach(slot)) { $("#sendError").textContent = "Files can be attached when an agent is waiting for your answer."; return; }
    addImages(files, slot);
  };
  box.addEventListener("paste", (e) => {
    const files = filesOf(e.clipboardData?.files);
    if (!files.length) return;
    // A screenshot or a copied file: no text to paste (a file copied in Finder pastes its name as text).
    if (!e.clipboardData.getData("text/plain") || files.some((f) => !f.type.startsWith("image/"))) e.preventDefault();
    take(files);
  });
  zone.addEventListener("dragover", (e) => { if ([...(e.dataTransfer?.types || [])].includes("Files")) { e.preventDefault(); zone.classList.add("drop"); } });
  zone.addEventListener("dragleave", (e) => { if (e.target === zone) zone.classList.remove("drop"); });
  zone.addEventListener("drop", (e) => {
    zone.classList.remove("drop");
    const files = filesOf(e.dataTransfer?.files);
    if (!files.length) return;
    e.preventDefault();
    take(files);
  });
  button.addEventListener("click", () => input.click());
  input.addEventListener("change", (e) => { take(e.target.files); e.target.value = ""; });
}
wireImages({ box: $("#input"), zone: $("#composer"), button: $("#attachBtn"), input: $("#attachInput"), slotOf: () => S.run });
wireImages({ box: $("#nrMessage"), zone: $("#pane-new"), button: $("#nrAttachBtn"), input: $("#nrAttachInput"), slotOf: () => "new" });

async function decideApproval(action) {
  if (!S.run || S.target?.mode !== "approve") return;
  if (action === "reject" && !confirm(`Reject ${S.target.step}? The run ends after a rejection.`)) return;
  $("#sendError").textContent = "";
  try {
    await api(`/api/runs/${enc(S.run)}/do/${action}`, { method: "POST", body: { step: S.target.step, text: $("#input").value } });
    $("#input").value = ""; delete DRAFT[S.run];
    S.convKey = null;
    await loadDetail(S.run, true); loadRuns();
  } catch (e) { $("#sendError").textContent = `Not done: ${e.message}`; }
}

async function cancelRun() {
  if (!S.run || !confirm(`Cancel run ${S.run}? Running steps are stopped.`)) return;
  try { await api(`/api/runs/${enc(S.run)}/do/cancel`, { method: "POST", body: {} }); S.convKey = null; loadDetail(S.run, true); loadRuns(); }
  catch (e) { $("#sendError").textContent = `Not cancelled: ${e.message}`; }
}

// ---- step pane -----------------------------------------------------------------------------------------
// Everything about one step, loaded as soon as it opens: its record, its products and last log, what
// it read from the knowledge sources. Live output is in the panel below.

const SF = new Map();  // `${run}/${iid}` -> {sig, p: promise of the step's files}
function stepFiles(run, i) {
  const k = `${run}/${i.id}`, sig = `${i.status}/${i.attempts}/${i.turns}`;
  let c = SF.get(k);
  if (!c || c.sig !== sig) { c = { sig, p: api(`/api/runs/${enc(run)}/steps/${enc(i.id)}`) }; SF.set(k, c); c.p.catch(() => SF.delete(k)); }
  return c.p;
}
const KU = new Map();  // the same for the knowledge record
function stepKnowledge(run, i) {
  const k = `${run}/${i.id}`, sig = `${i.status}/${i.attempts}/${i.turns}`;
  let c = KU.get(k);
  if (!c || c.sig !== sig) { c = { sig, p: api(`/api/runs/${enc(run)}/steps/${enc(i.id)}/knowledge`) }; KU.set(k, c); c.p.catch(() => KU.delete(k)); }
  return c.p;
}

// What a step or loop waits on from you, answered on its own page: the same reply, approve and reject
// as the conversation's box. The text survives a redraw and other tabs.
const STEP_DRAFT = {};  // `${run}/${step}` -> text
function stepAskBox(run, d, w) {
  if (d.ra && w.step === "ra-release") return el("button", { text: "Open RA review", onclick: () => selectRun(run) });
  const approval = w.kind === "approval", k = `${run}/${w.step}`, deciders = (d.deciders || []).join(", ");
  const head = [el("h4", { text: approval ? "Waiting for your approval" : "Waiting for your reply" }), el("div", { class: "pre", text: w.text })];
  if (d.can_act === false) {
    return el("div", { class: "stepask" }, head, el("p", { class: "muted small", text: `Only ${deciders || "the initiator"} can ${approval ? "approve" : "answer"} this (its initiator and the project's approvers).` }));
  }
  const box = el("textarea", { rows: "3", oninput: () => { STEP_DRAFT[k] = box.value; },
    placeholder: approval ? "Approval note (optional). Recorded with the approval or rejection."
      : w.options?.length ? "Pick an option or write your own answer. Enter sends, Shift+Enter adds a new line." : `The reply goes verbatim to ${w.step}. Enter sends, Shift+Enter adds a new line.` });
  box.value = STEP_DRAFT[k] || "";
  const note = el("div", { class: "err small" });
  const act = async (action, button) => {
    const text = box.value;
    if (action === "reply" && !text.trim()) { note.textContent = "Write a reply first."; box.focus(); return; }
    if (action === "reject" && !confirm(`Reject ${w.step}? The run ends after a rejection.`)) return;
    note.textContent = ""; button.disabled = true;
    try {
      await api(`/api/runs/${enc(run)}/do/${action}`, { method: "POST", body: { step: w.step, text } });
      delete STEP_DRAFT[k]; S.convKey = null;
      await loadDetail(run, true); loadRuns();
    } catch (e) { note.textContent = `Not done: ${e.message}`; button.disabled = false; }
  };
  const button = (text, action, cls) => { const b = el("button", { type: "button", class: cls, text, onclick: () => act(action, b) }); return b; };
  if (approval) {
    return el("div", { class: "stepask" }, head, box,
      el("div", { class: "row" }, button("Approve", "approve", ""), button("Reject", "reject", "danger"),
        el("button", { type: "button", class: "ghost small", text: "See changes and review verdict", onclick: () => openTab({ kind: "changes", run }) })), note);
  }
  const send = button("Send", "reply", "");
  box.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send.click(); } });
  const opts = (w.options || []).map((o, n) => el("button", { type: "button", class: "ghost small opt", text: `${n + 1}. ${o}`, title: "Answer with this option",
    onclick: () => { box.value = String(n + 1); STEP_DRAFT[k] = box.value; box.focus(); } }));
  return el("div", { class: "stepask" }, head, opts.length ? el("div", { class: "opts2" }, opts) : null, box, el("div", { class: "row" }, send), note);
}
const waitingOn = (d, step) => (d.waiting || []).find((w) => w.step === step) || null;

function renderStep() {
  const pane = $("#pane-step"), d = S.detail, run = S.run;
  if (!d) { pane.replaceChildren(el("p", { class: "muted pad", text: "Loading…" })); return; }
  const i = findInstance(S.step);
  const loop = d.tree.find((t) => t.kind === "loop" && t.id === S.step);
  if (loop) return renderLoop(pane, run, loop);
  if (!i) {
    const meta = stepMeta(d, S.step);
    pane.replaceChildren(el("div", { class: "page" }, meta
      ? [el("div", { class: "ph" }, st("pending"), el("span", { class: `ic k-${meta.exec}`, text: (EXEC[meta.exec] || ["·"])[0] }), el("h2", { text: meta.id })),
        kv([["Status", "not started"], ["Executor", (EXEC[meta.exec] || [])[1]], ["Model", meta.model], ["Condition", meta.when], ["Needs", (meta.needs || []).join(", ")]])]
      : el("p", { class: "muted", text: `This run has no step ${S.step}.` })));
    return;
  }
  const btn = (text, fn, cls = "ghost small", title) => el("button", { type: "button", class: cls, text, title, onclick: fn });
  const exec = i.exec || stepMeta(d, i.step)?.exec;
  const head = el("div", { class: "ph" }, st(i.status), exec ? el("span", { class: `ic k-${exec}`, text: (EXEC[exec] || ["·"])[0] }) : null,
    el("h2", { text: i.id }), i.model ? el("span", { class: "tag", text: i.model.replace("claude-", "") }) : null,
    el("span", { class: "muted small", text: i.status }), el("span", { class: "spacer" }),
    btn("Live output", () => panelOpen(run, i.id), "ghost small", "See this step's output in the bottom panel"),
    i.status === "waiting_approval" ? btn("See changes and review verdict", () => openTab({ kind: "changes", run })) : null,
    (i.status === "failed" || i.status === "cancelled") && (d.status === "failed" || d.status === "cancelled")
      ? btn("Re-run from this step", () => resumeRun([i.id]), "ghost small", "Re-run only this step and the later steps it blocked") : null,
    btn("Conversation", () => openTab({ kind: "run", run }), "ghost small", "Back to this run's conversation"));
  const main = [], ask = waitingOn(d, i.id);
  if (ask) main.push(stepAskBox(run, d, ask));
  if (i.error) main.push(el("h4", { text: "Error" }), el("pre", { class: "err", text: i.error }));
  if (i.question && ask?.kind !== "question") main.push(el("h4", { text: "Question" }), el("pre", { text: i.question.question + (i.question.options.length ? "\n" + i.question.options.map((o, n) => `${n + 1}. ${o}`).join("\n") : "") }));
  if (i.summary) main.push(el("h4", { text: "Summary" }), el("div", { class: scriptCrashed(i, exec) ? "pre err" : "pre", text: stepSummary(i, exec, true) }));
  const tail = scriptCrashed(i, exec) ? el("pre", { class: "err small", text: "Loading…" }) : null;
  if (tail) main.push(el("h4", { text: "End of the log" }), tail);
  if (i.notes) main.push(el("h4", { text: "notes" }), el("div", { class: "pre small", text: i.notes }));
  if (Object.keys(i.outputs || {}).length) main.push(el("h4", { text: "outputs" }), fileView({ path: "outputs.json", title: `${i.id} · outputs`, text: JSON.stringify(i.outputs, null, 2), html: null }));
  if (!main.length) main.push(el("p", { class: "muted small", text: i.status === "running" ? "Running. The output is in the live output at the bottom; the summary shows here when it ends." : "No summary." }));

  const files = el("div", { class: "filelist" }, el("div", { class: "muted small", text: "Loading (about 2 s)…" }));
  const side = [el("h4", { text: "Status" }), kv([["Status", i.status], ["Model", i.model], ["Attempts", i.attempts > 1 ? i.attempts : null], ["Turns", i.turns > 1 ? i.turns : null],
    ["Exit code", i.exit_code], ["manifest", i.manifest_status !== "ok" ? i.manifest_status : null],
    ["Approvals", i.approvals_needed ? `${i.approvals.length}/${i.approvals_needed}: ${i.approvals.join(", ") || "none"}` : null]]),
    el("h4", { text: "Artifacts and logs" }), files];
  let kbox = null;
  if ((d.knowledge || []).length && exec === "agent") { kbox = el("div", { class: "kuse" }, el("div", { class: "muted small", text: "Loading…" })); side.push(el("h4", { text: "Knowledge reads" }), kbox); }
  pane.replaceChildren(el("div", { class: "page" }, head, el("div", { class: "pgrid" }, el("div", { class: "pmain" }, main), el("div", { class: "pside" }, side))));

  const still = () => activeTab()?.kind === "step" && S.run === run && S.step === i.id;
  stepFiles(run, i).then((f) => {
    if (!still()) return;
    if (tail) tail.textContent = (f.log || "").trimEnd().split("\n").slice(-15).join("\n") || "(the log is empty)";
    files.replaceChildren(
      el("div", { class: "f", title: "The full log of the last turn", onclick: () => openTab({ kind: "file", run, step: i.id, log: true }) }, el("span", { class: "fi", text: "≡" }), "Log (last turn)"),
      ...f.outputs.map((p) => el("div", { class: "f", title: p, onclick: () => openTab({ kind: "file", run, path: `${f.out_dir}/${p}` }) }, el("span", { class: "fi", text: "▢" }), p)));
  }).catch((e) => { if (still()) files.replaceChildren(el("div", { class: "muted small", text: e.message })); });
  if (kbox && typeof renderKnowledgeUse === "function") {  // knowledge.js
    stepKnowledge(run, i).then((u) => { if (still()) renderKnowledgeUse(kbox, u); })
      .catch((e) => { if (still()) kbox.replaceChildren(el("div", { class: "muted small", text: e.message })); });
  }
}

function renderLoop(pane, run, t) {
  const shown = loopShownRound(run, t);
  const insts = loopRoundInstances(run, t);
  pane.replaceChildren(el("div", { class: "page" },
    el("div", { class: "ph" }, st(t.status), el("span", { class: "ic k-loop", text: "LOOP" }), el("h2", { text: t.id }), el("span", { class: "muted small", text: `round ${t.round}/${t.max_rounds}` })),
    kv([["Status", t.status], ["Round", `${t.round}/${t.max_rounds}`], ["Until", t.until], ["Error", t.error]]),
    waitingOn(S.detail, t.id) ? stepAskBox(run, S.detail, waitingOn(S.detail, t.id)) : t.question ? [el("h4", { text: "Waiting for your decision" }), el("pre", { text: t.question.question + "\n" + t.question.options.map((o, n) => `${n + 1}. ${o}`).join("\n") }),
      el("button", { class: "ghost small", text: "Reply in the conversation", onclick: () => openTab({ kind: "run", run }) })] : null,
    t.rounds.length ? el("div", { class: "rtabs" }, t.rounds.map((r) => el("button", { type: "button", class: `rtab${r.round === shown ? " on" : ""}`, text: `round ${r.round}`,
      onclick: () => { S.loopRound[`${run}/${t.id}`] = r.round; renderLoop(pane, run, t); renderRunTree(); } }))) : null,
    el("div", { class: "filelist" }, t.steps.map((s) => {
      const si = insts.filter((i) => i.step === s.id);
      return el("div", { class: "f", onclick: () => openTab({ kind: "step", run, step: si[0]?.id || s.id }) },
        st(aggStatus(si)), ` ${s.id}`, si[0]?.summary ? el("span", { class: "muted", text: ` · ${si[0].summary.slice(0, 120)}` }) : null);
    }))));
}

// ---- live output: the panel at the bottom ----------------------------------------------------------------
// The worker copies a running step's log to the event log's output table (kept 7 days); /channel/output
// (SSE) replays it from the start and then follows. One stream, for the panel tab on show.

const PANEL = { tabs: store.get("myorch.panel.tabs", []), active: store.get("myorch.panel.active", null), open: store.get("myorch.panel.open", false),
  max: false, closedByUser: store.get("myorch.panel.closed", false), es: null, key: "", body: null, partial: "", turn: "", stick: true, wrap: true };
const LO_MAX_LINES = 4000;
const pkey = (run, step) => `${run}/${step}`;

function panelOpen(run, step, { focus = true, reveal = true } = {}) {
  const key = pkey(run, step);
  if (!PANEL.tabs.some((t) => t.key === key)) { PANEL.tabs.push({ key, run, step }); while (PANEL.tabs.length > 8) PANEL.tabs.shift(); }
  if (focus || !PANEL.active) PANEL.active = key;
  if (reveal) setPanelOpen(true, false);
  panelSave(); renderPanel();
}
function panelClose(key) { panelCloseMany([key]); }

// Close several panel tabs; if the shown one goes, its neighbour (or `prefer`) is shown.
function panelCloseMany(keys, prefer = null) {
  const gone = new Set(keys);
  if (!PANEL.tabs.some((t) => gone.has(t.key))) return;
  const at = PANEL.tabs.findIndex((t) => t.key === PANEL.active);
  const before = PANEL.tabs.slice(0, Math.max(at, 0)).filter((t) => gone.has(t.key)).length;
  PANEL.tabs = PANEL.tabs.filter((t) => !gone.has(t.key));
  if (gone.has(PANEL.active)) PANEL.active = (PANEL.tabs.find((t) => t.key === prefer) || PANEL.tabs[Math.min(at - before, PANEL.tabs.length - 1)])?.key || null;
  if (!PANEL.tabs.length) setPanelOpen(false, false);
  panelSave(); renderPanel();
}
function panelSave() { store.set("myorch.panel.tabs", PANEL.tabs); store.set("myorch.panel.active", PANEL.active); store.set("myorch.panel.open", PANEL.open); }
function setPanelOpen(on, byUser = true) {
  PANEL.open = on;
  if (byUser) { PANEL.closedByUser = !on; store.set("myorch.panel.closed", !on); }
  $("#work").classList.toggle("panel-off", !on);
  if (!on) setPanelMax(false);
  $("#panelBtn").classList.toggle("on", on);
  panelSave(); renderPanel();
}
function setPanelMax(on) {
  PANEL.max = on;
  $("#work").classList.toggle("panel-max", on);
  if (PANEL.body && PANEL.stick) PANEL.body.scrollTop = PANEL.body.scrollHeight;
  renderPanelBar();
}

// Opening a step tab brings up its output in the panel: live while it runs, replayed once it has run.
// Later, a step that starts running comes up too, unless the user put the panel away.
function syncPanel(d) {
  const t = activeTab();
  if (t?.kind === "step" && t.run === d.run_id) {
    const i = findInstanceIn(d, t.step), opened = S.stepReveal;
    S.stepReveal = false;
    if (i && (i.status === "running" || (opened && i.status !== "pending"))) panelOpen(d.run_id, i.id, { reveal: opened || !PANEL.closedByUser });
  }
  renderPanelBar();
}

function panelStatus(t) { const d = DETAIL.get(t.run); return (d && findInstanceIn(d, t.step)?.status) || "pending"; }

function renderPanel() {
  renderPanelBar();
  const want = PANEL.open ? PANEL.active : null;
  if (want === PANEL.key && (want === null || PANEL.body)) return;
  panelConnect(want);
}

function renderPanelBar() {
  $("#ptabs").replaceChildren(...PANEL.tabs.map((t) => el("div", { class: `ptab${t.key === PANEL.active ? " on" : ""}`, title: `${t.run} · ${t.step}`,
    onclick: () => { PANEL.active = t.key; panelSave(); renderPanel(); }, onauxclick: (e) => { if (e.button === 1) panelClose(t.key); },
    oncontextmenu: (e) => { e.preventDefault(); panelTabMenu(t, e.clientX, e.clientY); } },
    st(panelStatus(t)), el("span", { class: "tt", text: t.step }), el("span", { class: "ts", text: runLabel(t.run) }),
    el("button", { type: "button", class: "tx", text: "×", title: "Close", onclick: (e) => { e.stopPropagation(); panelClose(t.key); } }))),
    ...(PANEL.tabs.length ? [] : [el("span", { class: "muted small", text: "Live output: open a running step, or click its \"Live output\"." })]));
  const t = PANEL.tabs.find((x) => x.key === PANEL.active);
  const b = (text, title, fn, on) => el("button", { type: "button", class: `vbtn${on ? " on" : ""}`, text, title, onclick: fn });
  $("#pactions").replaceChildren(...[
    t ? b("Open step", "Open this step in the editor area", () => openTab({ kind: "step", run: t.run, step: t.step })) : null,
    t ? b("Full log", "The full log of the last turn", () => openTab({ kind: "file", run: t.run, step: t.step, log: true })) : null,
    b("Wrap", "Wrap long lines", () => { PANEL.wrap = !PANEL.wrap; PANEL.body?.classList.toggle("nowrap", !PANEL.wrap); renderPanelBar(); }, PANEL.wrap),
    b(PANEL.max ? "⤡ Restore" : "⤢ Maximise", PANEL.max ? "Restore (Esc)" : "Fill the editor area", () => setPanelMax(!PANEL.max)),
    b("⌄", "Hide", () => setPanelOpen(false))].filter(Boolean));
}

const PFINISHED = new Set(["succeeded", "failed", "skipped", "blocked", "cancelled", "rejected"]);

function panelTabMenu(t, x, y) {
  const list = PANEL.tabs, i = list.findIndex((o) => o.key === t.key), ks = (arr) => arr.map((o) => o.key);
  const others = ks(list.filter((o) => o.key !== t.key)), right = ks(list.slice(i + 1)), left = ks(list.slice(0, i));
  const finished = ks(list.filter((o) => PFINISHED.has(panelStatus(o))));
  const shown = t.key === PANEL.active && PANEL.body;
  showMenu(x, y, [
    { label: "Close", run: () => panelClose(t.key) },
    { label: "Close others", disabled: !others.length, run: () => panelCloseMany(others, t.key) },
    { label: "Close to the right", disabled: !right.length, run: () => panelCloseMany(right, t.key) },
    { label: "Close to the left", disabled: !left.length, run: () => panelCloseMany(left, t.key) },
    { label: "Close finished steps", disabled: !finished.length, run: () => panelCloseMany(finished, t.key) },
    { label: "Close all", run: () => panelCloseMany(ks(list)) },
    "-",
    { label: "Open step", run: () => openTab({ kind: "step", run: t.run, step: t.step }) },
    { label: "Open full log", run: () => openTab({ kind: "file", run: t.run, step: t.step, log: true }) },
    { label: "Open run", run: () => openTab({ kind: "run", run: t.run }) },
    "-",
    { label: "Copy output", disabled: !shown, hint: shown ? "" : "shown tab only", run: () => copyText(PANEL.body.innerText) },
    { label: "Copy run id", run: () => copyText(t.run) },
    { label: "Copy step id", run: () => copyText(t.step) },
  ]);
}

// The empty part of the panel's bar.
function panelBarMenu(x, y) {
  showMenu(x, y, [
    { label: PANEL.wrap ? "Don't wrap lines" : "Wrap lines", run: () => { PANEL.wrap = !PANEL.wrap; PANEL.body?.classList.toggle("nowrap", !PANEL.wrap); renderPanelBar(); } },
    { label: PANEL.max ? "Restore" : "Maximise", run: () => setPanelMax(!PANEL.max) },
    { label: "Hide panel", run: () => setPanelOpen(false) },
    "-",
    { label: "Close all tabs", disabled: !PANEL.tabs.length, run: () => panelCloseMany(PANEL.tabs.map((o) => o.key)) },
  ]);
}

// Right click in the output: copy, select all, scroll. Shift + right click keeps the browser's own menu.
function panelOutputMenu(x, y) {
  const picked = String(getSelection() || ""), body = PANEL.body, t = PANEL.tabs.find((o) => o.key === PANEL.active);
  showMenu(x, y, [
    { label: "Copy", disabled: !picked, run: () => copyText(picked) },
    { label: "Select all", run: () => { const r = document.createRange(); r.selectNodeContents(body); getSelection().removeAllRanges(); getSelection().addRange(r); } },
    { label: "Copy all output", run: () => copyText(body.innerText) },
    "-",
    { label: "Scroll to the end", run: () => { PANEL.stick = true; body.scrollTop = body.scrollHeight; } },
    { label: PANEL.wrap ? "Don't wrap lines" : "Wrap lines", run: () => { PANEL.wrap = !PANEL.wrap; body.classList.toggle("nowrap", !PANEL.wrap); renderPanelBar(); } },
    ...(t ? [{ label: "Open full log", run: () => openTab({ kind: "file", run: t.run, step: t.step, log: true }) }] : []),
  ]);
}
$(".pbar").addEventListener("contextmenu", (e) => { if (e.target.closest(".ptab, button")) return; e.preventDefault(); panelBarMenu(e.clientX, e.clientY); });
$("#pbody").addEventListener("contextmenu", (e) => { if (e.shiftKey || !PANEL.body || !PANEL.body.contains(e.target)) return; e.preventDefault(); panelOutputMenu(e.clientX, e.clientY); });

function panelConnect(key) {
  if (PANEL.es) PANEL.es.close();
  Object.assign(PANEL, { es: null, key: key || "", partial: "", turn: "", stick: true, body: null });
  const box = $("#pbody");
  if (!key) { box.replaceChildren(); return; }
  const t = PANEL.tabs.find((x) => x.key === key);
  if (!DETAIL.has(t.run)) loadDetail(t.run);
  const body = el("div", { class: `liveout${PANEL.wrap ? "" : " nowrap"}` },
    el("div", { class: "lo-meta", text: panelStatus(t) === "running" ? "Waiting for output…" : "Reading the output record… (output is kept 7 days; if there is none, click \"Full log\")" }));
  body.addEventListener("scroll", () => { PANEL.stick = body.scrollTop + body.clientHeight >= body.scrollHeight - 24; });
  PANEL.body = body;
  box.replaceChildren(body);
  if (!window.EventSource) return;
  PANEL.es = new EventSource(`/channel/output?run=${enc(t.run)}&step=${enc(t.step)}`);
  PANEL.es.addEventListener("output", (m) => {
    let c = null;
    try { c = JSON.parse(m.data); } catch { return; }
    if (PANEL.key === key) appendLiveOutput(c);
  });
}

function liveLineClass(line) {
  if (line.startsWith("→ ")) return "lo-tool";
  if (line.startsWith("  ✗ ")) return "lo-err";
  if (line.startsWith("  ← ")) return "lo-res";
  if (line.startsWith("· ") || line.startsWith("═══")) return "lo-meta";
  return "";
}

function appendLiveOutput(c) {
  const box = PANEL.body;
  if (!box) return;
  if (box.childElementCount === 1 && box.firstChild.classList.contains("lo-meta") && !PANEL.turn) box.replaceChildren();
  const turn = `${c.attempt}/${c.turn}`;
  if (turn !== PANEL.turn) {
    if (PANEL.partial) { box.append(el("div", { text: PANEL.partial })); PANEL.partial = ""; }
    if (PANEL.turn) box.append(el("div", { class: "lo-sep", text: `—— attempt ${c.attempt} · turn ${c.turn} ——` }));
    PANEL.turn = turn;
  }
  const lines = (PANEL.partial + c.text).split("\n");
  PANEL.partial = lines.pop();
  const frag = document.createDocumentFragment();
  for (const line of lines) frag.append(el("div", { class: liveLineClass(line), text: line || " " }));
  box.append(frag);
  while (box.childElementCount > LO_MAX_LINES) box.firstChild.remove();
  if (PANEL.stick) box.scrollTop = box.scrollHeight;
}

// ---- docs, files, changes ----------------------------------------------------------------------------

async function loadDocs(force = false) {
  const pane = $("#pane-docs"), run = S.run;
  if (!run) return;
  if (!force && pane.dataset.run === run && pane.childElementCount) return;
  pane.dataset.run = run;
  const viewer = el("div", { class: "dview" }, el("p", { class: "muted small pad", text: "Pick a file on the left." }));
  const list = el("div", { class: "dlist" }, el("div", { class: "muted small", text: "Loading…" }));
  pane.replaceChildren(list, viewer);
  try {
    const files = await api(`/api/runs/${enc(run)}/files?dir=docs`);
    if (run !== S.run) return;
    list.replaceChildren(el("div", { class: "row" }, el("h4", { text: "docs/" }), el("span", { class: "spacer" }), el("button", { class: "ghost small", text: "Refresh", onclick: () => loadDocs(true) })),
      el("div", { class: "filelist" }, files.length ? files.map((p) => el("div", { class: "f", title: p, text: p.replace(/^docs\//, ""), onclick: (e) => {
        list.querySelectorAll(".f.on").forEach((x) => x.classList.remove("on")); e.currentTarget.classList.add("on"); showFile(p, viewer);
      } })) : el("div", { class: "muted small", text: "No docs yet." })));
  } catch (e) { list.replaceChildren(el("p", { class: "muted small", text: e.message })); }
}

async function showFile(path, target) {
  target.replaceChildren(el("div", { class: "muted small pad", text: `Loading ${path} …` }));
  try {
    const f = await api(`/api/runs/${enc(S.run)}/file?path=${enc(path)}`);
    target.replaceChildren(fileView(f));
  } catch (e) { target.replaceChildren(el("div", { class: "muted small pad", text: e.message })); }
}

async function loadFileTab(t) {
  const pane = $("#pane-file"), key = t.key;
  pane.replaceChildren(el("div", { class: "muted small pad", text: t.log ? "Loading the log (about 2 s)…" : `Loading ${t.path} …` }));
  try {
    let f;
    if (t.log) {
      if (!DETAIL.get(t.run)) await loadDetail(t.run);
      const i = DETAIL.get(t.run) && findInstanceIn(DETAIL.get(t.run), t.step);
      const sf = i ? await stepFiles(t.run, i) : await api(`/api/runs/${enc(t.run)}/steps/${enc(t.step)}`);
      f = { path: "step.log", title: `${t.step} · log (last turn)`, text: sf.log || "(no log)", html: null };
    } else f = await api(`/api/runs/${enc(t.run)}/file?path=${enc(t.path)}`);
    if (TABS.active === key) pane.replaceChildren(fileView(f));
  } catch (e) { if (TABS.active === key) pane.replaceChildren(el("div", { class: "muted small pad", text: e.message })); }
}

// ---- file viewer: syntax highlight, JSON formatting, full screen ---------------------------------
// f = { path, text, html, title? }. html is the server's sanitised Markdown rendering (only for .md).
// highlight.js output is HTML-escaped by the library, so it may go through innerHTML.

const EXT_LANG = { py: "python", pyi: "python", java: "java", kt: "kotlin", kts: "kotlin", groovy: "groovy", gradle: "gradle",
  scala: "scala", js: "javascript", mjs: "javascript", cjs: "javascript", jsx: "javascript", ts: "typescript", tsx: "typescript",
  json: "json", jsonl: "json", ndjson: "json", yaml: "yaml", yml: "yaml", toml: "ini", ini: "ini", cfg: "ini", conf: "ini",
  properties: "properties", xml: "xml", html: "xml", htm: "xml", svg: "xml", sh: "bash", bash: "bash", zsh: "bash",
  sql: "sql", go: "go", rs: "rust", rb: "ruby", php: "php", c: "c", h: "c", cc: "cpp", cpp: "cpp", hpp: "cpp", cs: "csharp",
  swift: "swift", css: "css", scss: "scss", less: "less", lua: "lua", r: "r", md: "markdown", diff: "diff", patch: "diff",
  proto: "protobuf", graphql: "graphql", gql: "graphql", mk: "makefile" };
const NAME_LANG = { dockerfile: "dockerfile", makefile: "makefile", jenkinsfile: "groovy", gradlew: "bash", "nginx.conf": "nginx" };
const HL_MAX = 400000;  // larger files are shown without highlighting

const parsesAsJson = (s) => { try { JSON.parse(s); return true; } catch { return false; } };

function langOf(path, text) {
  const name = path.split("/").pop().toLowerCase();
  if (NAME_LANG[name]) return NAME_LANG[name];
  if (name.startsWith("dockerfile.")) return "dockerfile";
  const ext = name.includes(".") ? name.split(".").pop() : "";
  if (EXT_LANG[ext]) return EXT_LANG[ext];
  const t = (text || "").trimStart();
  if ((t[0] === "{" || t[0] === "[") && parsesAsJson(text)) return "json";
  if (t.startsWith("<?xml")) return "xml";
  return "plaintext";
}

// Re-indent JSON without parsing the values: big integers, number spelling and key order stay exact.
function prettyJson(src) {
  let out = "", ind = 0, inStr = false, esc = false;
  const nl = () => "\n" + "  ".repeat(ind);
  for (let i = 0; i < src.length; i++) {
    const c = src[i];
    if (inStr) { out += c; if (esc) esc = false; else if (c === "\\") esc = true; else if (c === '"') inStr = false; continue; }
    if (c === '"') { inStr = true; out += c; }
    else if (c === "{" || c === "[") {
      let j = i + 1; while (j < src.length && /\s/.test(src[j])) j++;
      if (src[j] === (c === "{" ? "}" : "]")) { out += c + src[j]; i = j; } else { ind++; out += c + nl(); }
    } else if (c === "}" || c === "]") { ind--; out += nl() + c; }
    else if (c === ",") out += "," + nl();
    else if (c === ":") out += ": ";
    else if (!/\s/.test(c)) out += c;
  }
  return out;
}

// Returns { text, note }. Only JSON is formatted; other languages are shown as written.
function formatText(text, lang, path) {
  if (lang !== "json") return { text, note: "" };
  if (/\.(jsonl|ndjson)$/i.test(path)) {
    let bad = 0;
    const out = text.split("\n").filter((l) => l.trim()).map((l) => { if (!parsesAsJson(l)) { bad++; return l; } return prettyJson(l); });
    return { text: out.join("\n"), note: bad ? `Formatted. ${bad} lines are not valid JSON and stay as they are` : "Formatted" };
  }
  if (!parsesAsJson(text)) return { text, note: "Not valid JSON. Showing the original text" };
  const out = prettyJson(text);
  return { text: out, note: out === text.trim() ? "" : "Formatted" };
}

function highlighted(text, lang) {
  const code = el("code", { class: `hljs language-${lang}` });
  if (window.hljs && lang !== "plaintext" && text.length <= HL_MAX && hljs.getLanguage(lang)) {
    code.innerHTML = hljs.highlight(text, { language: lang, ignoreIllegals: true }).value;
  } else code.textContent = text;
  return code;
}

function highlightMdBlocks(root) {
  if (!window.hljs) return;
  root.querySelectorAll("pre code").forEach((c) => {
    const m = /language-([\w+-]+)/.exec(c.className);
    const lang = m && (hljs.getLanguage(m[1]) ? m[1] : null);
    if (!lang || c.textContent.length > HL_MAX) return;
    c.innerHTML = hljs.highlight(c.textContent, { language: lang, ignoreIllegals: true }).value;
    c.classList.add("hljs");
  });
}

function fileView(f, opts = {}) {
  if (f.image) return imageView(f, opts);
  const lang = langOf(f.path, f.text);
  const isMd = typeof f.html === "string";
  const st = { mode: isMd ? "render" : "source", fmt: true, wrap: lang === "plaintext" || lang === "markdown", full: false, ...opts };
  const box = el("div", { class: `viewer${st.full ? " full" : ""}` });
  const draw = () => {
    const shown = st.fmt ? formatText(f.text, lang, f.path) : { text: f.text, note: "" };
    const rendered = isMd && st.mode === "render";
    let body;
    if (rendered) {
      body = Object.assign(el("div", { class: "vbody md" }), { innerHTML: f.html });
      highlightMdBlocks(body);
    } else {
      const n = shown.text.split("\n").length;
      body = el("div", { class: `vbody code${st.wrap ? " wrap" : ""}` },
        st.wrap ? null : el("pre", { class: "gut", "aria-hidden": "true", text: Array.from({ length: n }, (_, k) => k + 1).join("\n") }),
        el("pre", { class: "src" }, highlighted(shown.text, lang)));
    }
    const btn = (label, on, fn, title) => el("button", { type: "button", class: `vbtn${on ? " on" : ""}`, title, text: label, onclick: fn });
    const set = (k, v) => () => { st[k] = v; draw(); };
    const copy = btn("Copy", false, async (e) => {
      const b = e.currentTarget;
      try { await navigator.clipboard.writeText(rendered ? f.text : shown.text); b.textContent = "Copied"; }
      catch { b.textContent = "Copy failed"; }
      setTimeout(() => { b.textContent = "Copy"; }, 1200);
    }, "Copy what is shown now");
    const bar = el("div", { class: "vbar" },
      el("span", { class: "vpath", title: f.path, text: f.title || f.path }),
      el("span", { class: "tag vlang", text: lang === "plaintext" ? "text" : lang }),
      shown.note && !rendered ? el("span", { class: "vnote", text: shown.note }) : null,
      el("span", { class: "spacer" }),
      isMd ? el("span", { class: "seg" }, btn("Rendered", st.mode === "render", set("mode", "render")), btn("Source", st.mode === "source", set("mode", "source"))) : null,
      lang === "json" ? btn("Format", st.fmt, set("fmt", !st.fmt), "Format / show the original text") : null,
      rendered ? null : btn("Wrap", st.wrap, set("wrap", !st.wrap), "Wrap long lines"),
      copy,
      st.full ? btn("Close", false, () => $("#viewerDlg").close(), "Close (Esc)")
        : btn("⤢ Full screen", false, () => openFull(f, st), "View full screen in a dialog"));
    box.replaceChildren(bar, body);
  };
  draw();
  return box;
}

// f.image is the server's /raw address for an image in the run's workspace (screenshots, attachments).
function imageView(f, opts = {}) {
  const full = !!opts.full;
  const btn = (label, fn, title) => el("button", { type: "button", class: "vbtn", title, text: label, onclick: fn });
  const img = el("img", { class: "vimg", src: f.image, alt: f.path });
  const body = el("div", { class: "vbody image" }, img);
  img.addEventListener("error", () => body.replaceChildren(el("div", { class: "muted small", text: `Could not load: ${f.path}` })));
  const bar = el("div", { class: "vbar" },
    el("span", { class: "vpath", title: f.path, text: f.title || f.path }),
    el("span", { class: "tag vlang", text: "image" }),
    el("span", { class: "spacer" }),
    el("a", { class: "vbtn", href: f.image, target: "_blank", rel: "noopener", text: "Original" }),
    full ? btn("Close", () => $("#viewerDlg").close(), "Close (Esc)") : btn("⤢ Full screen", () => openFull(f, {}), "View full screen in a dialog"));
  return el("div", { class: `viewer${full ? " full" : ""}` }, bar, body);
}

function openFull(f, st) {
  const dlg = $("#viewerDlg");
  dlg.replaceChildren(fileView(f, { ...st, full: true }));
  if (!dlg.open) dlg.showModal();
}

// ---- maximise: a panel fills the window where it is ------------------------------------------------
// The element is pinned over the page (.maxed) rather than moved into a dialog, so a live log keeps
// streaming into it and keeps its scroll position. Esc, the scrim or the button put it back.
const MAX = { box: null, scrim: null, watch: null };

function maxButton(box) {
  return el("button", { type: "button", class: "vbtn maxbtn", text: "⤢ Maximise", title: "Fill the window (Esc restores)",
    onclick: () => setMax(box, MAX.box !== box) });
}

function setMax(box, on) {
  if (on && MAX.box && MAX.box !== box) setMax(MAX.box, false);
  if (!on && MAX.box !== box) return;
  box.classList.toggle("maxed", on);
  const b = box.querySelector(":scope > * > .maxbtn");
  if (b) { b.textContent = on ? "⤡ Restore" : "⤢ Maximise"; b.title = on ? "Restore (Esc)" : "Fill the window (Esc restores)"; }
  if (!MAX.scrim) {
    MAX.scrim = el("div", { class: "maxscrim", hidden: true, onclick: () => MAX.box && setMax(MAX.box, false) });
    document.body.append(MAX.scrim);
  }
  MAX.scrim.hidden = !on;
  document.body.classList.toggle("has-max", on);
  MAX.box = on ? box : null;
  // the pane may be redrawn under it (step ended, run switched): drop the scrim with it
  if (MAX.watch) { MAX.watch.disconnect(); MAX.watch = null; }
  if (on) {
    MAX.watch = new MutationObserver(() => { if (MAX.box && !MAX.box.isConnected) setMax(MAX.box, false); });
    MAX.watch.observe(document.body, { childList: true, subtree: true });
  }
  box.dispatchEvent(new Event("maxchange"));
}

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && MAX.box && !document.querySelector("dialog[open]")) { e.preventDefault(); setMax(MAX.box, false); }
});


// The changes tab: one drawn page per run, kept until Refresh (the diff takes a helper container, ~2 s).
const CH = new Map(), CHMODE = new Map();  // CHMODE: run -> "base" when the person chose the whole pull request
async function loadChanges(force = false) {
  const pane = $("#pane-changes"), runId = S.run;
  if (!runId) return;
  if (!force && CH.has(runId)) { pane.replaceChildren(CH.get(runId)); return; }
  pane.replaceChildren(el("p", { class: "muted small pad", text: "Loading the changes (about 2 s)…" }));
  let d;
  try { d = await api(`/api/runs/${enc(runId)}/changes${CHMODE.get(runId) === "base" ? "?against=base" : ""}`); }
  catch (e) { if (runId === S.run) pane.replaceChildren(el("p", { class: "muted small pad", text: `Could not read the changes: ${e.message}` })); return; }
  const fromStart = d.mode === "start";
  const kids = [el("div", { class: "row" },
    el("h4", { text: fromStart ? `Changes since this run started (${d.start})` : `Changes against ${d.base}` }), el("span", { class: "spacer" }),
    d.has_start ? el("button", { class: "ghost small", text: fromStart ? `Show all against ${d.base}` : "Show only this run's changes",
      title: fromStart ? "The whole pull request, including the commits of the branch this run started from" : "Only what this run changed on top of the branch it started from",
      onclick: () => { CHMODE.set(runId, fromStart ? "base" : "start"); loadChanges(true); } }) : null,
    el("button", { class: "ghost small", text: "Refresh", onclick: () => loadChanges(true) }))];
  if (d.no_diff_reason || !d.files.length) {
    kids.push(el("p", { class: "muted small", text: d.no_diff_reason ? "This run has no code repository, or has not fetched the code yet." : "No changes." }));
  } else {
    const added = d.files.reduce((n, f) => n + f.added, 0), removed = d.files.reduce((n, f) => n + f.removed, 0);
    const diffs = el("div", { class: "diffs" });
    for (const f of d.files) diffs.append(renderDiff(f));
    const box = el("div", { class: "diffbox" });
    box.append(el("div", { class: "dbar" }, el("span", { class: "small muted", text: `${d.files.length} files, +${added} −${removed}` }),
      el("span", { class: "spacer" }), maxButton(box)),
    el("div", { class: "dbody" },
      d.log ? el("pre", { class: "small", text: d.log }) : null,
      el("div", { class: "filelist" }, d.files.map((f, n) => el("div", { class: "f", onclick: () => diffs.children[n]?.scrollIntoView({ block: "start" }) },
        el("span", { text: f.path }), el("span", { class: "add", text: ` +${f.added}` }), el("span", { class: "del", text: ` −${f.removed}` })))),
      diffs));
    kids.push(box);
  }
  if (d.review_round) {
    kids.push(el("h4", { text: `Review verdict (round ${d.review_round})` }));
    if (d.summary_html) kids.push(Object.assign(el("div", { class: "md small" }), { innerHTML: d.summary_html }));
    const open = d.findings.filter((f) => f.status !== "fixed");
    if (open.length) kids.push(el("table", { class: "findings" }, el("tr", {}, ["Severity", "Location", "Problem"].map((h) => el("th", { text: h }))),
      open.map((f) => el("tr", {}, el("td", { class: `sev-${f.severity}`, text: f.severity || "" }), el("td", { text: `${f.file || ""}${f.line ? `:${f.line}` : ""}` }),
        el("td", {}, el("div", { text: f.title || "" }), f.evidence ? el("div", { class: "muted", text: f.evidence }) : null)))));
  }
  if (d.risk_html) kids.push(el("h4", { text: "Risk verdict" }), Object.assign(el("div", { class: "md small" }), { innerHTML: d.risk_html }));
  const page = el("div", { class: "page" }, kids);
  CH.set(runId, page);
  if (runId === S.run && activeTab()?.kind === "changes") pane.replaceChildren(page);
}

function renderDiff(f) {
  const pre = el("pre", { class: "diff" });
  for (const line of f.diff.split("\n")) {
    const cls = line.startsWith("diff --git") ? "file" : line.startsWith("@@") ? "hunk"
      : line.startsWith("+") && !line.startsWith("+++") ? "add" : line.startsWith("-") && !line.startsWith("---") ? "del" : "";
    pre.append(el("span", { class: cls, text: line + "\n" }));
  }
  return el("details", { open: true }, el("summary", { text: `${f.path}  +${f.added} −${f.removed}` }), pre);
}

// ---- wiring ----------------------------------------------------------------------------------------------

$("#composer").addEventListener("submit", (e) => { e.preventDefault(); sendMessage(); });
$("#input").addEventListener("keydown", (e) => {
  if (e.isComposing || e.key !== "Enter" || e.shiftKey) return;
  e.preventDefault(); $("#composer").requestSubmit();
});
$("#input").addEventListener("input", (e) => { if (S.run) DRAFT[S.run] = e.target.value; });
$("#approveBtn").addEventListener("click", () => decideApproval("approve"));
$("#rejectBtn").addEventListener("click", () => decideApproval("reject"));
$("#changesBtn").addEventListener("click", () => {
  if (!$("#input").value.trim()) { $("#sendError").textContent = "Write your change requests in the input box first."; $("#input").focus(); return; }
  decideApproval("changes");
});
$("#seeChanges").addEventListener("click", () => openTab({ kind: "changes", run: S.run }));
$("#cancelRunBtn").addEventListener("click", cancelRun);
$("#resumeRunBtn").addEventListener("click", () => resumeRun(null));
$("#continueRunBtn").addEventListener("click", () => continueRun());
$("#projectFilter").addEventListener("change", (e) => { S.project = e.target.value; loadRuns(); });
$("#runPrev").addEventListener("click", () => loadRuns(-1));
$("#runNext").addEventListener("click", () => loadRuns(1));
S.scope = store.get("myorch.runs.scope", "running") === "all" ? "all" : "running";
$("#runScope").addEventListener("click", (e) => { const b = e.target.closest("[data-scope]"); if (b) setScope(b.dataset.scope); });
S.mine = store.get("myorch.runs.mine", false) === true;
$("#runMine").classList.toggle("on", S.mine);
$("#runMine").setAttribute("aria-pressed", String(S.mine));
$("#runMine").addEventListener("click", () => setMine(!S.mine));
let searchTimer = null;
$("#runSearch").addEventListener("input", (e) => {
  pages.request?.abort();
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => setSearch(e.target.value), 300);
});
document.querySelectorAll(".activity [data-view]").forEach((b) => b.addEventListener("click", () => showView(b.dataset.view, true)));
$("#userBtn").addEventListener("click", () => toggle($("#userPanel")));
$("#stInbox").addEventListener("click", () => showView("inbox"));
$("#panelBtn").addEventListener("click", () => setPanelOpen(!PANEL.open));
$("#viewerDlg").addEventListener("click", (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); });  // backdrop
window.addEventListener("hashchange", applyHash);  // links such as an eval case's replay run
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && PANEL.max && !MAX.box && !document.querySelector("dialog[open]")) { e.preventDefault(); setPanelMax(false); }
});

// ---- sizes: drag the side bar's edge and the panel's top edge; double click resets -----------------------

const SIDE_MIN = 200, SIDE_MAX = 640, PANEL_MIN = 90;
function applySizes() {
  const w = store.get("myorch.w.side", null), h = store.get("myorch.h.panel", null);
  if (w) document.body.style.setProperty("--w-side", `${w}px`); else document.body.style.removeProperty("--w-side");
  if (h) $("#work").style.setProperty("--h-panel", `${h}px`); else $("#work").style.removeProperty("--h-panel");
}
function dragger(handle, axis, read, write, reset) {
  handle.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    handle.setPointerCapture(e.pointerId);
    const p0 = axis === "x" ? e.clientX : e.clientY, start = read();
    let v = start;
    handle.classList.add("on"); document.body.classList.add(axis === "x" ? "resizing" : "resizing-y");
    const move = (ev) => { v = write(start + (axis === "x" ? ev.clientX - p0 : p0 - ev.clientY), false); };
    const up = () => {
      handle.removeEventListener("pointermove", move); handle.removeEventListener("pointerup", up); handle.removeEventListener("pointercancel", up);
      handle.classList.remove("on"); document.body.classList.remove("resizing", "resizing-y");
      write(v, true);
    };
    handle.addEventListener("pointermove", move); handle.addEventListener("pointerup", up); handle.addEventListener("pointercancel", up);
  });
  handle.addEventListener("dblclick", reset);
}
const sideGutter = $(".gutter[data-side=side]");
dragger(sideGutter, "x", () => $("#side").getBoundingClientRect().width, (px, save) => {
  const w = Math.round(Math.max(SIDE_MIN, Math.min(SIDE_MAX, window.innerWidth - 480, px)));
  document.body.style.setProperty("--w-side", `${w}px`);
  if (save) store.set("myorch.w.side", w);
  return w;
}, () => { store.set("myorch.w.side", null); applySizes(); });
sideGutter.addEventListener("keydown", (e) => {
  if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
  e.preventDefault();
  const w = $("#side").getBoundingClientRect().width + (e.shiftKey ? 64 : 16) * (e.key === "ArrowRight" ? 1 : -1);
  const v = Math.round(Math.max(SIDE_MIN, Math.min(SIDE_MAX, w)));
  document.body.style.setProperty("--w-side", `${v}px`); store.set("myorch.w.side", v);
});
dragger($("#pgutter"), "y", () => $("#panel").getBoundingClientRect().height, (px, save) => {
  const h = Math.round(Math.max(PANEL_MIN, Math.min($("#work").clientHeight - 140, px)));
  $("#work").style.setProperty("--h-panel", `${h}px`);
  if (save) store.set("myorch.h.panel", h);
  return h;
}, () => { store.set("myorch.h.panel", null); applySizes(); });
applySizes();

// ---- live: the channel relay's event stream ------------------------------------------------------------
// The worker writes events; /channel/events (SSE) pushes each one as it is written, named by kind.
// An event of a run with an open tab or tree node redraws it; any event refreshes the run list and inbox.
// EventSource reconnects by itself and sends Last-Event-ID, so nothing is missed. A slow poll stays as a
// safety net: runs started before the event-detail patch, and a run terminated from outside, write no events.

const EVENT_KINDS = ["run_started", "run_resumed", "question", "approval", "approval_reminder", "pr_opened", "run_finished",
  "step_started", "step_finished", "approval_progress", "loop_round", "replied", "changes_requested", "chain_started", "chain_blocked",
  "answered"];
const LIVE = { timers: {}, ok: false };
function liveSoon(key, fn, ms) { clearTimeout(LIVE.timers[key]); LIVE.timers[key] = setTimeout(fn, ms); }
const watched = (run) => run === S.run || (EXP.has(run) && runOf(run)) ||
  (PANEL.open && PANEL.tabs.some((t) => t.key === PANEL.active && t.run === run));
function connectLive(after) {
  if (!window.EventSource) return;
  const es = new EventSource(`/channel/events?after=${after}`);
  const on = (m) => {
    let e = null;
    try { e = JSON.parse(m.data); } catch { return; }
    if (e.run_id && watched(e.run_id)) liveSoon(`detail:${e.run_id}`, () => loadDetail(e.run_id, true), 120);
    else if (e.run_id) DETAIL.delete(e.run_id);
    window.onLiveEvent?.(e);  // me.js: a run of yours finished
    liveSoon("runs", loadRuns, 400);
    if (e.run_id === S.run && e.kind === "step_finished") {
      if (activeTab()?.kind === "docs") liveSoon("docs", () => loadDocs(true), 800);
      CH.delete(e.run_id);
    }
  };
  for (const k of EVENT_KINDS) es.addEventListener(k, on);
  es.onopen = () => { LIVE.ok = true; $("#meta").classList.add("live-on"); $("#meta").title = "Event stream connected"; };
  es.onerror = () => { LIVE.ok = false; $("#meta").classList.remove("live-on"); $("#meta").title = "Event stream disconnected, reconnecting"; };
}

(async () => {
  let seq = 0;
  try { const m = await api("/api/meta"); $("#meta").textContent = m.user; seq = m.seq || 0; } catch { /* ignore */ }
  window.loadMe?.();  // me.js: profile, notification settings
  loadProjects();
  showView(store.get("myorch.view", "runs"));
  if (store.get("myorch.side", "on") === "off") document.body.classList.add("side-off");
  $("#work").classList.toggle("panel-off", !PANEL.open);
  $("#panelBtn").classList.toggle("on", PANEL.open);
  restoreTabs(new URLSearchParams(location.hash.slice(1)).get("run"));
  if (applyHash()) BOOT.picked = true;
  else if (TABS.list.length) BOOT.picked = true;
  else showPane(null);
  renderPanel();
  loadRuns();
  connectLive(seq);
  setInterval(loadRuns, 30000);  // safety net, see above
  setInterval(() => {
    if (!document.hidden && S.run && (S.retryDetail || (ACTIVE.has(S.detail?.status) && (!LIVE.ok || S.detail.source === "engine")))) loadDetail();
  }, 5000);
})();
