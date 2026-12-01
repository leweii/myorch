// Your profile and notifications (channels/auth.py: GET/POST /auth/me...). Click your name at the bottom left.
//
// Browser notifications: while the console is open in a tab you are not looking at, something new that
// waits on you (a question, an approval) or the end of a run you started shows as a system notification.
// Which kinds is your choice in the profile. Browsers allow notifications only on https or localhost;
// with the console tab closed nothing is shown (Slack still is, if you have it on).

const ME = { user: "", auth: false, kind: "local", profile: null, accounts: {}, tokens: [], seen: null };
const NOTIFY = [["question", "A step asks you a question"], ["approval", "A change waits for your approval"],
  ["finished", "A run you started succeeded"], ["failed", "A run you started failed, was rejected or cancelled"]];

async function loadMe() {
  try { Object.assign(ME, await api("/auth/me")); } catch { return; }
  const meta = $("#meta");
  meta.textContent = ME.profile?.display_name || ME.user;
  meta.classList.add("me-link");
  meta.title = `Signed in as ${ME.user}${ME.auth ? "" : " (this machine's user)"}. Click for your profile and notifications.`;
}

$("#meta").addEventListener("click", () => openProfile());
$("#meta").addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openProfile(); } });

function notifyState() {
  if (!window.isSecureContext) return ["off", "This browser blocks notifications here: the console must be opened over https (or on localhost)."];
  if (!("Notification" in window)) return ["off", "This browser has no notifications."];
  if (Notification.permission === "granted") return ["on", "Allowed in this browser."];
  if (Notification.permission === "denied") return ["off", "Blocked in this browser: allow notifications for this site in the browser's site settings."];
  return ["ask", "Not allowed in this browser yet."];
}

function openProfile() {
  let dlg = $("#meDlg");
  if (!dlg) { dlg = el("dialog", { id: "meDlg", class: "pdlg medlg", "aria-label": "Your profile" }); document.body.append(dlg); }
  const p = ME.profile || { notify: {} };
  const field = (id, label, value, ph) => [el("label", { for: id, text: label }), el("input", { id, value: value || "", placeholder: ph || "" })];
  const check = (id, label, on) => el("label", { class: "pj-check" }, el("input", { type: "checkbox", id, checked: on ? "checked" : null }), ` ${label}`);
  const [state, why] = notifyState();
  const allow = state === "ask" ? el("button", { type: "button", class: "ghost small", text: "Allow in this browser", onclick: async () => {
    await Notification.requestPermission(); openProfile();
  } }) : null;
  const accounts = Object.entries(ME.accounts || {}).map(([k, v]) => `${k}: ${v}`).join(" · ");
  const error = el("span", { class: "warn small" });

  const tokenBox = el("div", { class: "me-tokens" });
  const drawTokens = (fresh) => {
    tokenBox.replaceChildren(
      el("p", { class: "muted small", text: "For the host CLI (myorch logs, ...), the Claude Code channel and deploy/update.sh: set MYORCH_TOKEN. A token acts as you but can never approve, reject or request changes." }),
      fresh ? el("div", { class: "me-fresh" }, el("div", { class: "small", text: `New token "${fresh.name}". Copy it now; it is not shown again:` }),
        el("code", { text: fresh.token })) : null,
      ...ME.tokens.map((t) => el("div", { class: "me-token" }, el("span", { text: t.name }),
        el("span", { class: "muted small", text: `created ${fmtTime(new Date(t.created * 1000).toISOString())}${t.used ? ` · used ${fmtTime(new Date(t.used * 1000).toISOString())}` : " · never used"}` }),
        el("button", { type: "button", class: "ghost small", text: "Revoke", onclick: async () => {
          try { await api(`/auth/me/tokens/${encodeURIComponent(t.id)}/revoke`, { method: "POST" }); ME.tokens = ME.tokens.filter((x) => x.id !== t.id); drawTokens(); }
          catch (e) { error.textContent = e.message; }
        } }))),
      el("div", { class: "row" }, el("input", { id: "meTokenName", placeholder: "What it is for, e.g. laptop CLI" }),
        el("button", { type: "button", class: "ghost small", text: "Create token", onclick: async () => {
          try {
            const t = await api("/auth/me/tokens", { method: "POST", body: { name: $("#meTokenName").value } });
            ME.tokens.push({ id: t.id, name: t.name, created: Date.now() / 1000, used: null }); drawTokens(t);
          } catch (e) { error.textContent = e.message; }
        } })));
  };
  if (ME.auth && ME.kind === "session") drawTokens();

  dlg.replaceChildren(el("form", { autocomplete: "off", onsubmit: async (ev) => {
    ev.preventDefault();
    const body = { display_name: $("#meName").value, email: $("#meEmail").value, browser: $("#meBrowser").checked,
      slack: $("#meSlack").checked, notify: Object.fromEntries(NOTIFY.map(([k]) => [k, $(`#meN-${k}`).checked])) };
    try { ME.profile = (await api("/auth/me/profile", { method: "POST", body })).profile; await loadMe(); dlg.close(); }
    catch (e) { error.textContent = e.message; }
  } },
    el("div", { class: "np-title", text: `Profile · ${ME.user}` }),
    accounts ? el("p", { class: "muted small", text: `Accounts (channels.yaml, set by the administrator): ${accounts}` }) : null,
    el("div", { class: "pj-grid" }, ...field("meName", "Display name", p.display_name, ME.user), ...field("meEmail", "Email", p.email)),
    el("h4", { text: "Notifications" }),
    el("div", { class: "me-notify" },
      check("meBrowser", "Browser notifications while the console is open", p.browser),
      el("div", { class: `muted small me-state ${state}` }, why, allow ? " " : "", allow),
      ...NOTIFY.map(([k, label]) => check(`meN-${k}`, label, p.notify?.[k] !== false)),
      check("meSlack", ME.accounts?.slack ? "Slack direct messages for runs you start" : "Slack direct messages (no Slack account registered for you)", p.slack)),
    ME.auth && ME.kind === "session" ? [el("h4", { text: "Personal tokens" }), tokenBox] : null,
    el("div", { class: "np-foot" }, error, el("span", { class: "spacer" }),
      ME.auth ? el("button", { type: "button", class: "ghost", text: "Sign out", onclick: async () => {
        try { const r = await api("/auth/logout", { method: "POST" }); location.href = r.login || "/auth/login"; } catch (e) { error.textContent = e.message; }
      } }) : null,
      el("button", { type: "button", class: "ghost", text: "Cancel", onclick: () => dlg.close() }),
      el("button", { type: "submit", text: "Save" }))));
  if (!dlg.open) dlg.showModal();
}

// ---- notifications ---------------------------------------------------------------------------------

function notify(kind, title, body, run) {
  const p = ME.profile;
  if (!p || p.browser === false || p.notify?.[kind] === false) return;
  if (!window.isSecureContext || !("Notification" in window) || Notification.permission !== "granted") return;
  if (document.hasFocus()) return;  // you are looking at the console: the inbox and the run already show it
  const n = new Notification(title, { body: (body || "").slice(0, 240), tag: `${run}:${kind}` });
  n.onclick = () => { window.focus(); location.hash = `run=${encodeURIComponent(run)}`; n.close(); };
}

const INBOX_KIND = { question: "question", loop: "question", approval: "approval" };

// The inbox after each refresh: only what the server says waits on you. The first one is the baseline.
window.onInbox = (items) => {
  const keys = new Set(items.map((w) => `${w.run_id}|${w.step}|${w.kind}`));
  document.title = items.length ? `(${items.length}) myorch console` : "myorch console";
  if (ME.seen === null) { ME.seen = keys; return; }
  for (const w of items) {
    const key = `${w.run_id}|${w.step}|${w.kind}`, kind = INBOX_KIND[w.kind];
    if (ME.seen.has(key) || !kind) continue;
    notify(kind, kind === "approval" ? `Approval needed: ${w.step}` : `Question from ${w.step}`, `${w.run_id}\n${w.text || ""}`, w.run_id);
  }
  ME.seen = keys;
};

// A run you started ended (the event stream; its initiator comes from the run itself).
window.onLiveEvent = async (e) => {
  if (e.kind !== "run_finished" || !e.run_id) return;
  let d;
  try { d = await api(`/api/runs/${encodeURIComponent(e.run_id)}`); } catch { return; }
  if ((d.mandate?.initiator || "") !== ME.user) return;
  const status = e.data?.status || d.status;
  if (status === "succeeded") notify("finished", `Run succeeded: ${e.run_id}`, e.data?.pr_url ? `PR ${e.data.pr_url}` : "", e.run_id);
  else notify("failed", `Run ${status}: ${e.run_id}`, e.data?.failure || e.data?.stopped || "", e.run_id);
};
