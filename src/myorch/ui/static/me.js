// Who is signed in, and their profile page (channels/auth.py: GET/POST /auth/me...). The avatar at the
// bottom of the activity bar and the name in the status bar open it (a tab, #profile).
//
// Browser notifications: while the console is open in a tab you are not looking at, something new that
// waits on you (a question, an approval) or the end of a run you started shows as a system notification.
// Which kinds is your choice on the profile page. Browsers allow notifications only on https or localhost;
// with the console tab closed nothing is shown (Slack still is, if you have it on).

const ME = { user: "", auth: false, kind: "local", profile: null, accounts: {}, tokens: [], github: null, session: null, seen: null, loaded: false };
const NOTIFY = [["question", "A step asks you a question"], ["approval", "A change waits for your approval"],
  ["finished", "A run you started succeeded"], ["failed", "A run you started failed, was rejected or cancelled"]];

const meName = () => ME.profile?.display_name || ME.github?.name || ME.user;
const initials = (s) => (s || "?").split(/[\s._-]+/).filter(Boolean).slice(0, 2).map((w) => w[0].toUpperCase()).join("") || "?";
function avatar(size) {
  const box = el("span", { class: "avatar", style: `--s:${size}px`, title: meName() });
  if (ME.github?.avatar) box.append(el("img", { src: ME.github.avatar, alt: "" }));
  else box.textContent = initials(meName());
  return box;
}
function signedInText() {
  if (!ME.auth) return "No sign-in on this machine: the console acts as its user.";
  if (ME.kind === "token") return "Signed in with a personal token.";
  return ME.session ? `Signed in with GitHub since ${fmtTime(new Date(ME.session.since * 1000).toISOString())}.` : "Signed in with GitHub.";
}

async function loadMe() {
  try { Object.assign(ME, await api("/auth/me"), { loaded: true }); } catch { return; }
  renderRunTree();  // app.js isMe: "you" in the run list and the run's page
  if (S.detail && activeTab()?.kind === "run") { S.convKey = null; renderRunPane(S.detail); }
  const who = `${meName()}${ME.github ? ` (@${ME.github.login})` : ""}`;
  const meta = $("#meta");
  meta.textContent = meName();
  meta.classList.add("me-link");
  meta.title = `${who}. ${signedInText()} Click for your profile.`;
  $("#meAvatar").replaceWith(Object.assign(avatar(26), { id: "meAvatar" }));
  $("#meBtn").title = `${who}: your profile`;
  $("#adminBtn").hidden = !(ME.admin && (ME.kind === "session" || !ME.auth));  // admin.js
  if (activeTab()?.kind === "profile") renderProfile();
}

function openProfile() { openTab({ kind: "profile" }); }
$("#meBtn").addEventListener("click", openProfile);
$("#meta").addEventListener("click", openProfile);
$("#meta").addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openProfile(); } });

function notifyState() {
  if (!window.isSecureContext) return ["off", "This browser blocks notifications here: the console must be opened over https (or on localhost)."];
  if (!("Notification" in window)) return ["off", "This browser has no notifications."];
  if (Notification.permission === "granted") return ["on", "Allowed in this browser."];
  if (Notification.permission === "denied") return ["off", "Blocked in this browser: allow notifications for this site in the browser's site settings."];
  return ["ask", "Not allowed in this browser yet."];
}

// ---- the profile page -----------------------------------------------------------------------------------

// channels/auth.py LANGUAGES; not chosen ("") is English.
const LANGS = [["en", "English"], ["zh", "中文 (简体)"]];

async function renderProfile() {
  const pane = $("#pane-profile");
  if (!ME.loaded) { pane.replaceChildren(el("p", { class: "muted pad", text: "Loading…" })); await loadMe(); if (!ME.loaded) return; }
  const [runs, projects] = await Promise.all([api("/api/runs?limit=200").catch(() => ({ runs: [], inbox: [] })), api("/api/projects").catch(() => [])]);
  if (activeTab()?.kind !== "profile") return;  // another tab was opened meanwhile
  const p = ME.profile || { notify: {} }, gh = ME.github, acc = ME.accounts || {};
  // Runs record who started them by name: yours under this name, or a former one (channels.yaml former:).
  const names = new Set([ME.user, ...Object.values(ME.accounts || {})]);
  const mine = (runs.runs || []).filter((r) => names.has(r.initiator));
  // Projects and roles from the admin page (channels/people.py); without it, project.yaml's approvers.
  const roles = Object.keys(ME.projects || {});
  const approves = (projects || []).filter((x) => (x.approvers || []).includes(ME.user)).map((x) => x.name);
  const error = el("span", { class: "warn small" }), saved = el("span", { class: "muted small" });

  const head = el("div", { class: "prof-head" }, avatar(64), el("div", {},
    el("h2", { text: meName() }),
    el("div", { class: "muted small", text: [gh ? `@${gh.login}` : "", `person ${ME.user}`].filter(Boolean).join(" · ") }),
    el("div", { class: "small", text: signedInText() })),
    el("span", { class: "spacer" }),
    ME.auth && ME.kind === "session" ? el("button", { type: "button", class: "ghost small", text: "Sign out", onclick: async () => {
      try { const r = await api("/auth/logout", { method: "POST" }); location.href = r.login || "/auth/login"; } catch (e) { error.textContent = e.message; }
    } }) : null);

  const ghLink = gh ? el("span", {}, el("a", { href: `https://github.com/${encodeURIComponent(gh.login)}`, target: "_blank", rel: "noopener",
    text: `${gh.login}${gh.name ? ` (${gh.name})` : ""}` }), el("span", { class: "muted", text: ` · id ${gh.id}` })) : acc.github || "";
  const nameNote = el("span", {}, ME.user, el("span", { class: "muted", text: ` · how runs and approvals record you${gh ? `; you sign in as GitHub ${gh.login}` : ""}${acc.former ? `; formerly ${acc.former}` : ""}` }));
  const info = kv([
    ["Name", meName()],
    ["Name in myorch", nameNote],
    ["GitHub", ghLink || "not registered"],
    ["Slack", acc.slack ? `member ${acc.slack}` : "not registered (ask the administrator to add your member id)"],
    ["Email", p.email || "not set"],
    ["Language", LANGS.find(([k]) => k === (p.language || "en"))?.[1]],
    ["Role", ME.admin ? "Admin: sees every project, manages people and projects" : "Member: sees your projects; you approve the runs you start"],
    ["Projects", roles.length ? roles.join(", ") : ME.admin ? "all (admin)" : ME.auth ? "none yet: ask an admin to give you a project" : approves.join(", ") || "all"],
    ["Session", ME.session ? `since ${fmtTime(new Date(ME.session.since * 1000).toISOString())}, until ${fmtTime(new Date(ME.session.expires * 1000).toISOString())}` : null],
  ]);

  const waiting = (runs.inbox || []).length;
  const runList = mine.length ? el("div", { class: "prof-runs" }, ...mine.slice(0, 12).map((r) => el("div", { class: "prof-run", title: r.run_id,
    onclick: () => openTab({ kind: "run", run: r.run_id }) }, st(r.status), el("span", { class: "nm", text: r.labels?.[0] || r.run_id }),
    el("span", { class: "muted small", text: r.flow || "" }), el("span", { class: "spacer" }), el("span", { class: "muted small", text: fmtTime(r.requested_at) }))))
    : el("p", { class: "muted small", text: "You have not started a run yet." });

  const field = (id, label, value, ph) => [el("label", { for: id, text: label }), el("input", { id, value: value || "", placeholder: ph || "" })];
  const check = (id, label, on) => el("label", { class: "pj-check" }, el("input", { type: "checkbox", id, checked: on ? "checked" : null }), ` ${label}`);
  const [state, why] = notifyState();
  const allow = state === "ask" ? el("button", { type: "button", class: "ghost small", text: "Allow in this browser", onclick: async () => {
    await Notification.requestPermission(); renderProfile();
  } }) : null;
  const form = el("form", { class: "prof-form", autocomplete: "off", onsubmit: async (ev) => {
    ev.preventDefault(); error.textContent = ""; saved.textContent = "";
    const body = { display_name: $("#meName").value, email: $("#meEmail").value, language: $("#meLang").value, browser: $("#meBrowser").checked,
      slack: $("#meSlack").checked, notify: Object.fromEntries(NOTIFY.map(([k]) => [k, $(`#meN-${k}`).checked])) };
    try { ME.profile = (await api("/auth/me/profile", { method: "POST", body })).profile; await loadMe(); saved.textContent = "Saved."; }
    catch (e) { error.textContent = e.message; }
  } },
    el("div", { class: "pj-grid" }, ...field("meName", "Display name", p.display_name, gh?.name || ME.user), ...field("meEmail", "Email", p.email),
      el("label", { for: "meLang", text: "Language" }),
      el("div", {}, el("select", { id: "meLang" }, ...LANGS.map(([k, label]) => el("option", { value: k, text: label, selected: k === (p.language || "en") ? "selected" : null }))),
        el("div", { class: "muted small me-lang-note", text: "Agents in the runs you start write their questions and step summaries in this language. Documents, code and commit messages stay in English. Applies to runs started after you save." }))),
    el("h4", { text: "Notifications" }),
    el("div", { class: "me-notify" },
      check("meBrowser", "Browser notifications while the console is open", p.browser),
      el("div", { class: `muted small me-state ${state}` }, why, allow ? " " : "", allow),
      ...NOTIFY.map(([k, label]) => check(`meN-${k}`, label, p.notify?.[k] !== false)),
      check("meSlack", acc.slack ? "Slack direct messages for runs you start" : "Slack direct messages (no Slack account registered for you)", p.slack)),
    el("div", { class: "row prof-save" }, el("button", { type: "submit", text: "Save" }), saved, error));
  if (ME.kind === "token") for (const x of form.querySelectorAll("input, button")) x.disabled = true;  // a token can only read

  pane.replaceChildren(el("div", { class: "page prof" }, head,
    el("h4", { text: "Basic information" }), info,
    el("h4", { text: `Your runs (${mine.length} recent${waiting ? `, ${waiting} waiting on you` : ""})` }), runList,
    el("h4", { text: "Edit your profile" }), form,
    ME.auth && ME.kind === "session" ? [el("h4", { text: "Personal tokens" }), tokenBox(error)] : null));
}

// A prompt for Claude Code on a colleague's computer: installs myorch's Claude Code channel (an MCP server
// that uses this console's API with the token) and trusts the console's certificate. Tokens never approve.
function setupPrompt(token) {
  const url = location.origin;
  return `Set up the myorch Claude Code channel on this computer, so Claude Code can list my myorch runs, read their logs, start runs and answer their questions (it can never approve). Do these steps in order and show me the result of the last one:

1. Check that git and uv are installed; install uv if it is missing (https://docs.astral.sh/uv/getting-started/installation/).
2. Get the code: git clone https://github.com/leweii/myorch.git ~/myorch (if ~/myorch exists: git -C ~/myorch pull), then: cd ~/myorch && uv sync
3. Get the console's certificate: mkdir -p ~/.myorch && curl -fsSk ${url}/myorch-root.crt -o ~/.myorch/myorch-root.crt
4. Register the channel for all my projects, replacing an older myorch entry:
   claude mcp remove --scope user myorch 2>/dev/null; claude mcp add --scope user myorch -e MYORCH_URL=${url} -e MYORCH_TOKEN=${token} -e MYORCH_CA_FILE=$HOME/.myorch/myorch-root.crt -- uv run --quiet --project $HOME/myorch python -m myorch.channels.claude_code
5. Check: claude mcp list shows myorch as connected. Then tell me to start a new Claude Code session and ask "list my myorch runs".

The token acts as me: never commit it, print it in logs or paste it anywhere else.`;
}

function setupBlock(token, open) {
  const text = setupPrompt(token);
  const pre = el("pre", { class: "me-prompt", text });
  return el("details", { class: "me-setup", open: open ? "open" : null },
    el("summary", { text: "Use myorch from Claude Code on your computer" }),
    el("p", { class: "muted small", text: open ? "Paste this into Claude Code on your computer. It has your new token in it: treat it like a password."
      : "Create a token below, then paste this into Claude Code on your computer (with the token in place of <your token>). The console's own commands (myorch run, list, approve) work only on the machine that runs it." }),
    pre,
    el("button", { type: "button", class: "ghost small", text: "Copy", onclick: (e) => {
      const select = () => { const r = document.createRange(); r.selectNodeContents(pre); getSelection().removeAllRanges(); getSelection().addRange(r); e.target.textContent = "Selected: press ⌘C"; };
      if (!navigator.clipboard) return select();
      navigator.clipboard.writeText(text).then(() => { e.target.textContent = "Copied"; }, select);
    } }));
}

function tokenBox(error) {
  const box = el("div", { class: "me-tokens" });
  const draw = (fresh) => box.replaceChildren(...[  // replaceChildren would print a null as "null"
    el("p", { class: "muted small", text: "For the host CLI (myorch logs, ...), the Claude Code channel and deploy/update.sh: set MYORCH_TOKEN. A token acts as you but can never approve, reject or request changes." }),
    fresh ? el("div", { class: "me-fresh" }, el("div", { class: "small", text: `New token "${fresh.name}". Copy it now; it is not shown again:` }),
      el("code", { text: fresh.token })) : null,
    setupBlock(fresh ? fresh.token : "<your token>", !!fresh),
    ...ME.tokens.map((t) => el("div", { class: "me-token" }, el("span", { text: t.name }),
      el("span", { class: "muted small", text: `created ${fmtTime(new Date(t.created * 1000).toISOString())}${t.used ? ` · used ${fmtTime(new Date(t.used * 1000).toISOString())}` : " · never used"}` }),
      el("button", { type: "button", class: "ghost small", text: "Revoke", onclick: async () => {
        try { await api(`/auth/me/tokens/${encodeURIComponent(t.id)}/revoke`, { method: "POST" }); ME.tokens = ME.tokens.filter((x) => x.id !== t.id); draw(); }
        catch (e) { error.textContent = e.message; }
      } }))),
    el("div", { class: "row" }, el("input", { id: "meTokenName", placeholder: "What it is for, e.g. laptop CLI" }),
      el("button", { type: "button", class: "ghost small", text: "Create token", onclick: async () => {
        try {
          const t = await api("/auth/me/tokens", { method: "POST", body: { name: $("#meTokenName").value } });
          ME.tokens.push({ id: t.id, name: t.name, created: Date.now() / 1000, used: null }); draw(t);
        } catch (e) { error.textContent = e.message; }
      } }))].filter(Boolean));
  draw();
  return box;
}

// ---- notifications ---------------------------------------------------------------------------------

function canNotify(kind) {
  const p = ME.profile;
  return p && p.browser !== false && p.notify?.[kind] !== false && window.isSecureContext &&
    "Notification" in window && Notification.permission === "granted" && !document.hasFocus();
}

function notify(kind, title, body, run) {
  if (!canNotify(kind)) return;
  const n = new Notification(title, { body: (body || "").slice(0, 240), tag: `${run}:${kind}` });
  n.onclick = () => { window.focus(); location.hash = `run=${encodeURIComponent(run)}`; n.close(); };
}

const NOTIFY_KIND_OF = { question: "question", loop: "question", approval: "approval" };

// The inbox after each refresh: only what the server says waits on you. The first one is the baseline.
window.onInbox = (items) => {
  const keys = new Set(items.map((w) => `${w.run_id}|${w.step}|${w.kind}`));
  document.title = items.length ? `(${items.length}) myorch console` : "myorch console";
  if (ME.seen === null) { ME.seen = keys; return; }
  for (const w of items) {
    const key = `${w.run_id}|${w.step}|${w.kind}`, kind = NOTIFY_KIND_OF[w.kind];
    if (ME.seen.has(key) || !kind) continue;
    notify(kind, kind === "approval" ? `Approval needed: ${w.step}` : `Question from ${w.step}`, `${w.run_id}\n${w.text || ""}`, w.run_id);
  }
  ME.seen = keys;
};

// A run you started ended (the event stream; its initiator comes from the run itself).
window.onLiveEvent = async (e) => {
  if (e.kind !== "run_finished" || !e.run_id) return;
  const status = e.data?.status;
  if (!status || !canNotify(status === "succeeded" ? "finished" : "failed")) return;
  let initiator = runOf(e.run_id)?.initiator || DETAIL.get(e.run_id)?.mandate?.initiator;
  if (!initiator) {
    try { initiator = (await api(`/api/runs/${enc(e.run_id)}?summary=1`)).initiator; }
    catch { return; }
  }
  if (initiator !== ME.user) return;
  if (status === "succeeded") notify("finished", `Run succeeded: ${e.run_id}`, e.data?.pr_url ? `PR ${e.data.pr_url}` : "", e.run_id);
  else notify("failed", `Run ${status}: ${e.run_id}`, e.data?.failure || e.data?.stopped || "", e.run_id);
};
