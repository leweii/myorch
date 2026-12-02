// The admin page (#admin; admins only, channels/people.py and /api/admin/people): a searchable list of
// people, a panel on the right to see and change one person (or to invite someone), and a Projects tab.
// Projects give access and the right to decide their runs, so there are no approvers to assign. The server
// checks every change; this page draws and sends them.

const ADM = { data: null, tab: "people", q: "", sel: null, mode: "view", sent: null, error: "" };

$("#adminBtn").addEventListener("click", () => openTab({ kind: "admin" }));

async function renderAdmin() {
  const pane = $("#pane-admin");
  if (!ADM.data) pane.replaceChildren(el("p", { class: "muted pad", text: "Loading…" }));
  try { ADM.data = await api("/api/admin/people"); } catch (e) { pane.replaceChildren(el("p", { class: "warn pad", text: e.message })); return; }
  if (activeTab()?.kind !== "admin") return;
  drawAdmin();
}

async function admSend(path, body) {  // a change; the server answers with the new list
  ADM.data = await api(path, { method: "POST", body: body || {} });
  return ADM.data;
}

const admPerson = (name) => ADM.data.people.find((p) => p.person === name) || null;
const admAgo = (t) => (t ? fmtTime(new Date(t * 1000).toISOString()) : "");
function admAvatar(p, size) {
  const box = el("span", { class: "avatar", style: `--s:${size}px` });
  if (p.avatar) box.append(el("img", { src: `/api/admin/people/${encodeURIComponent(p.person)}/avatar`, alt: "" }));
  else box.textContent = initials(p.display_name || p.github_name || p.person);
  return box;
}
function admStatus(p) {
  if (p.last_seen) return ["on", `seen ${admAgo(p.last_seen)}`];
  return ["off", "never signed in"];
}
const admTag = (text, cls, title) => el("span", { class: `tag ${cls || ""}`, text, title: title || "" });

function drawAdmin() {
  const d = ADM.data, pane = $("#pane-admin");
  const head = el("div", { class: "adm-head" },
    el("h2", { text: "Admin" }),
    el("div", { class: "seg adm-tabs", role: "tablist" },
      ...[["people", `People ${d.people.length}`], ["projects", `Projects ${d.projects.length}`]].map(([k, label]) =>
        el("button", { type: "button", class: `vbtn${ADM.tab === k ? " on" : ""}`, text: label, onclick: () => { ADM.tab = k; drawAdmin(); } }))),
    el("span", { class: "spacer" }),
    ADM.tab === "people" ? el("input", { type: "search", class: "adm-search", placeholder: "Search people, GitHub, projects", value: ADM.q,
      oninput: (e) => { ADM.q = e.target.value; drawList(); } }) : null,
    el("button", { type: "button", text: "Invite person", onclick: () => { ADM.mode = "invite"; ADM.sel = null; ADM.sent = null; ADM.error = ""; drawAdmin(); } }));
  const body = el("div", { class: "adm-body" }, el("div", { class: "adm-main", id: "admMain" }), el("aside", { class: "adm-panel", id: "admPanel" }));
  pane.replaceChildren(el("div", { class: "adm" }, head,
    d.managed ? null : el("p", { class: "warn small pad", text: "Sign-in is off on this machine: everyone acts as its user and sees every project. People and projects here take effect with GitHub sign-in." }),
    body));
  drawList();
  drawPanel();
}

function drawList() {
  const d = ADM.data, main = $("#admMain");
  if (ADM.tab === "projects") {
    main.replaceChildren(el("table", { class: "adm-table" },
      el("tr", {}, ...["Project", "People", ""].map((h) => el("th", { text: h }))),
      ...d.projects.map((proj) => {
        const who = d.people.filter((p) => p.projects[proj]);
        return el("tr", {}, el("td", { class: "mono", text: proj }),
          el("td", {}, ...(who.length ? who.map((p) => el("button", { type: "button", class: "adm-chip", onclick: () => { ADM.tab = "people"; select(p.person); } },
            admAvatar(p, 18), p.person)) : [el("span", { class: "muted small", text: "nobody (admins see every project)" })])),
          el("td", { class: "muted small", text: `${who.length}` }));
      })));
    return;
  }
  const q = ADM.q.trim().toLowerCase();
  const shown = d.people.filter((p) => !q || [p.person, p.github, p.display_name, p.github_name, ...Object.keys(p.projects)].some((x) => (x || "").toLowerCase().includes(q)));
  main.replaceChildren(el("table", { class: "adm-table adm-people" },
    el("tr", {}, ...["Person", "GitHub", "Projects", "Status"].map((h) => el("th", { text: h }))),
    ...shown.map((p) => {
      const [state, text] = admStatus(p);
      return el("tr", { class: `adm-row${ADM.sel === p.person ? " sel" : ""}`, tabindex: "0", onclick: () => select(p.person),
        onkeydown: (e) => { if (e.key === "Enter") select(p.person); } },
        el("td", {}, el("div", { class: "adm-person" }, admAvatar(p, 28), el("div", {},
          el("div", {}, el("strong", { text: p.person }), p.admin ? admTag("admin", "adm-admin") : null, p.person === d.you ? admTag("you") : null),
          el("div", { class: "muted small", text: p.display_name || p.github_name || "" })))),
        el("td", { class: "mono small", text: p.github || "—" }),
        el("td", {}, ...(Object.keys(p.projects).length ? Object.keys(p.projects).map((x) => admTag(x))
          : [el("span", { class: "muted small", text: p.admin ? "all (admin)" : "none" })])),
        el("td", {}, el("span", { class: `adm-dot ${state}` }), el("span", { class: "small", text })));
    }),
    shown.length ? null : el("tr", {}, el("td", { colspan: "4", class: "muted small", text: `Nobody matches "${ADM.q}".` }))));
}

function select(person) {
  ADM.sel = person; ADM.mode = "view"; ADM.sent = null; ADM.error = "";
  drawAdmin();
}

function projectChecks(prefix, current) {
  return el("div", { class: "adm-checks" }, ...ADM.data.projects.map((p) => el("label", { class: "pj-check" },
    el("input", { type: "checkbox", id: `${prefix}-${p}`, checked: current?.[p] ? "checked" : null }), ` ${p}`)));
}
const readChecks = (prefix) => Object.fromEntries(ADM.data.projects.filter((p) => $(`#${prefix}-${p}`).checked).map((p) => [p, "member"]));

function inviteMessage(p) {
  const url = ADM.data.url || location.origin;
  return `You can use myorch now: ${url}\nSign in with your GitHub account ${p.github}.\nFirst time: trust the console's certificate (ask me for myorch-root.crt); see "Using the console" in the Docs.`;
}

function drawPanel() {
  const box = $("#admPanel"), d = ADM.data;
  const error = el("div", { class: "warn small", text: ADM.error });
  const close = el("button", { type: "button", class: "ghost small adm-x", text: "×", title: "Close", onclick: () => { ADM.sel = null; ADM.mode = "view"; ADM.sent = null; drawAdmin(); } });
  if (ADM.sent) {
    box.hidden = false;
    box.replaceChildren(close, el("h3", { text: `${ADM.sent.person} can sign in now` }),
      ADM.sent.note ? el("p", { class: "warn small", text: ADM.sent.note }) : null,
      el("p", { class: "small", text: "Send them this:" }), el("pre", { class: "adm-msg", text: inviteMessage(ADM.sent) }),
      el("div", { class: "row" }, el("button", { type: "button", class: "ghost small", text: "Copy", onclick: (e) => {
        navigator.clipboard?.writeText(inviteMessage(ADM.sent)).then(() => { e.target.textContent = "Copied"; }, () => {});
      } }), el("button", { type: "button", class: "ghost small", text: "Open their row", onclick: () => select(ADM.sent.person) })));
    return;
  }
  if (ADM.mode === "invite") {
    box.hidden = false;
    box.replaceChildren(close, el("h3", { text: "Invite a person" }),
      el("form", { autocomplete: "off", onsubmit: async (ev) => {
        ev.preventDefault();
        const body = { github: $("#admGithub").value, person: $("#admName").value, slack: $("#admSlack").value, admin: $("#admAdmin").checked, projects: readChecks("admNew") };
        try {
          const r = await admSend("/api/admin/people", body);
          ADM.sent = { person: (body.person.trim() || body.github.trim()).toLowerCase(), github: body.github.trim(), note: r.note };
          ADM.mode = "view"; ADM.error = ""; drawAdmin();
        } catch (e) { ADM.error = e.message; drawPanel(); }
      } },
        el("label", { class: "adm-k", for: "admGithub", text: "GitHub login" }), el("input", { id: "admGithub", required: "required", placeholder: "how they sign in" }),
        el("label", { class: "adm-k", for: "admName", text: "Name in myorch" }), el("input", { id: "admName", placeholder: "optional: their GitHub login" }),
        el("label", { class: "adm-k", for: "admSlack", text: "Slack" }), el("input", { id: "admSlack", placeholder: "optional: member id U…" }),
        el("div", { class: "adm-k", text: "Projects" }), projectChecks("admNew", {}),
        el("label", { class: "pj-check adm-admin-check" }, el("input", { type: "checkbox", id: "admAdmin" }), " Admin: sees every project, manages people"),
        el("p", { class: "muted small", text: "The account is checked on GitHub and tied to this person by its id: only that account signs in as them." }),
        error, el("div", { class: "row" }, el("button", { type: "submit", text: "Invite" }))));
    return;
  }
  const p = ADM.sel && admPerson(ADM.sel);
  if (!p) { box.hidden = true; box.replaceChildren(); return; }
  box.hidden = false;
  const [state, text] = admStatus(p);
  const facts = kv([
    ["GitHub", p.github ? el("span", {}, el("a", { href: `https://github.com/${encodeURIComponent(p.github)}`, target: "_blank", rel: "noopener", text: p.github }),
      p.github_id ? el("span", { class: "muted", text: ` · id ${p.github_id}` }) : el("span", { class: "muted", text: " · not tied yet (at first sign-in)" })) : "—"],
    ["Slack", p.slack || "—"],
    ["Status", el("span", {}, el("span", { class: `adm-dot ${state}` }), text)],
    ["Invited", p.invited_by ? `by ${p.invited_by}, ${admAgo(p.invited_at)}` : p.in_file ? "listed in channels.yaml" : "—"],
    ["Former name", p.former || null],
    ["Tokens", p.tokens ? `${p.tokens}` : null],
  ]);
  const locked = p.env_admin;
  box.replaceChildren(close,
    el("div", { class: "adm-ph" }, admAvatar(p, 56), el("div", {},
      el("h3", { text: p.display_name || p.github_name || p.person }),
      el("div", { class: "muted small" }, p.person, p.admin ? admTag("admin", "adm-admin") : null, p.person === d.you ? admTag("you") : null))),
    facts,
    el("div", { class: "adm-k", text: "Projects" }), projectChecks("admEd", p.projects),
    el("label", { class: "pj-check adm-admin-check" }, el("input", { type: "checkbox", id: "admEdAdmin", checked: p.admin ? "checked" : null, disabled: locked ? "disabled" : null }),
      locked ? " Admin (set in deploy/.env)" : " Admin: sees every project, manages people"),
    el("details", { class: "adm-more" }, el("summary", { text: "Accounts" }),
      el("label", { class: "adm-k", for: "admEdGithub", text: "GitHub login" }), el("input", { id: "admEdGithub", value: p.github }),
      el("label", { class: "adm-k", for: "admEdSlack", text: "Slack" }), el("input", { id: "admEdSlack", value: p.slack, placeholder: "member id U…" })),
    error,
    el("div", { class: "row adm-acts" },
      el("button", { type: "button", text: "Save", onclick: async () => {
        const body = { github: $("#admEdGithub").value, slack: $("#admEdSlack").value, projects: readChecks("admEd"), ...(locked ? {} : { admin: $("#admEdAdmin").checked }) };
        try { await admSend(`/api/admin/people/${encodeURIComponent(p.person)}`, body); ADM.error = ""; drawAdmin(); } catch (e) { ADM.error = e.message; drawPanel(); }
      } }),
      el("span", { class: "spacer" }),
      !p.env_admin && !p.in_file && p.person !== d.you ? el("button", { type: "button", class: "ghost small danger", text: "Remove", onclick: async () => {
        if (!confirm(`Remove ${p.person}? They are signed out at once and lose their projects and tokens.`)) return;
        try { await admSend(`/api/admin/people/${encodeURIComponent(p.person)}/remove`); ADM.sel = null; drawAdmin(); } catch (e) { ADM.error = e.message; drawPanel(); }
      } }) : el("span", { class: "muted small", text: p.in_file ? "Removed only in channels.yaml" : "" })));
}
