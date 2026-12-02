// The admin page (#admin; admins only, channels/people.py and /api/admin/people): invite people by their
// GitHub login, give them projects as member or approver, make them admins, remove them. The server
// checks every change; this page only draws and sends them.

const ADM = { data: null, editing: null, sent: null };
const ADM_ROLES = [["", "none"], ["member", "member"], ["approver", "approver"]];

$("#adminBtn").addEventListener("click", () => openTab({ kind: "admin" }));

async function renderAdmin() {
  const pane = $("#pane-admin");
  if (!ADM.data) pane.replaceChildren(el("p", { class: "muted pad", text: "Loading…" }));
  try { ADM.data = await api("/api/admin/people"); } catch (e) { pane.replaceChildren(el("p", { class: "warn pad", text: e.message })); return; }
  if (activeTab()?.kind !== "admin") return;
  drawAdmin();
}

function admSend(path, body) {  // a change; the server answers with the new list
  return api(path, { method: "POST", body: body || {} }).then((d) => { ADM.data = d; return d; });
}

function roleSelect(id, value) {
  return el("select", { id, class: "small" }, ...ADM_ROLES.map(([v, label]) => el("option", { value: v, selected: v === (value || "") ? "selected" : null, text: label })));
}
function projectRoles(prefix, current) {
  return el("div", { class: "adm-roles" }, ...ADM.data.projects.map((p) => el("label", { class: "adm-role" },
    el("span", { class: "mono", text: p }), roleSelect(`${prefix}-${p}`, current?.[p]))));
}
const readRoles = (prefix) => Object.fromEntries(ADM.data.projects.map((p) => [p, $(`#${prefix}-${p}`).value]).filter(([, r]) => r));

function inviteMessage(p) {
  const url = ADM.data.url || location.origin;
  return `You can use myorch now: ${url}\nSign in with your GitHub account ${p.github}.\nFirst time: trust the server's certificate (ask me for myorch-root.crt), see "Using the console" in the Docs.`;
}

function drawAdmin() {
  const d = ADM.data, pane = $("#pane-admin");
  const error = el("span", { class: "warn small" });
  const invite = el("form", { class: "adm-card", autocomplete: "off", onsubmit: async (ev) => {
    ev.preventDefault(); error.textContent = "";
    const body = { person: $("#admName").value, github: $("#admGithub").value, slack: $("#admSlack").value,
      admin: $("#admAdmin").checked, projects: readRoles("admNew") };
    try {
      const r = await admSend("/api/admin/people", body);
      ADM.sent = { person: (body.person.trim() || body.github.trim()).toLowerCase(), github: body.github.trim(), note: r.note };
      drawAdmin();
    }
    catch (e) { error.textContent = e.message; }
  } },
    el("h4", { text: "Invite a person" }),
    el("div", { class: "pj-grid" },
      el("label", { for: "admGithub", text: "GitHub login" }), el("input", { id: "admGithub", placeholder: "how they sign in", required: "required" }),
      el("label", { for: "admName", text: "Name" }), el("input", { id: "admName", placeholder: "optional: their GitHub login, lowercased" }),
      el("label", { for: "admSlack", text: "Slack" }), el("input", { id: "admSlack", placeholder: "optional: member id U…" }),
      el("span"), el("label", { class: "pj-check" }, el("input", { type: "checkbox", id: "admAdmin" }), " Admin: sees every project, manages people")),
    el("div", { class: "muted small adm-hint", text: "Projects: member sees the project's runs, starts runs and acts on their own; approver also approves others' runs." }),
    projectRoles("admNew", {}),
    el("div", { class: "row prof-save" }, el("button", { type: "submit", text: "Invite" }), error));

  const sent = ADM.sent ? el("div", { class: "adm-sent" },
    el("div", { text: `${ADM.sent.person} can sign in now. Send them this:` }),
    ADM.sent.note ? el("div", { class: "warn small", text: ADM.sent.note }) : null,
    el("pre", { text: inviteMessage(ADM.sent) }),
    el("button", { type: "button", class: "ghost small", text: "Copy", onclick: (e) => {
      navigator.clipboard?.writeText(inviteMessage(ADM.sent)).then(() => { e.target.textContent = "Copied"; }, () => {});
    } }),
    el("button", { type: "button", class: "ghost small", text: "Done", onclick: () => { ADM.sent = null; drawAdmin(); } })) : null;

  const badge = (text, cls, title) => el("span", { class: `tag ${cls || ""}`, text, title: title || "" });
  const rows = d.people.map((p) => ADM.editing === p.person ? editRow(p) : el("tr", {},
    el("td", {}, el("div", { class: "adm-person" }, el("strong", { text: p.person }),
      p.admin ? badge("admin", "adm-admin", p.env_admin ? "Admin in deploy/.env (MYORCH_ADMINS)" : "") : null,
      p.env_admin ? badge(".env", "", "MYORCH_ADMINS in deploy/.env: change it there") : null,
      p.in_file ? badge("channels.yaml", "", "Listed in channels.yaml: removed only there") : null,
      p.person === d.you ? badge("you") : null)),
    el("td", { class: "mono small", text: p.github || "—" }),
    el("td", { class: "mono small", text: p.slack || "—" }),
    el("td", {}, ...(Object.keys(p.projects).length ? Object.entries(p.projects).map(([proj, r]) => badge(`${proj} · ${r}`, r === "approver" ? "adm-appr" : ""))
      : [el("span", { class: "muted small", text: p.admin ? "all (admin)" : "none" })])),
    el("td", { class: "muted small", text: p.invited_by ? `${p.invited_by}, ${fmtTime(new Date(p.invited_at * 1000).toISOString())}` : "" }),
    el("td", { class: "muted small", text: p.last_seen ? fmtTime(new Date(p.last_seen * 1000).toISOString()) : "never" }),
    el("td", { class: "adm-acts" },
      el("button", { type: "button", class: "ghost small", text: "Edit", onclick: () => { ADM.editing = p.person; drawAdmin(); } }),
      !p.env_admin && !p.in_file && p.person !== d.you ? el("button", { type: "button", class: "ghost small danger", text: "Remove", onclick: async () => {
        if (!confirm(`Remove ${p.person}? They are signed out at once and lose their projects and tokens.`)) return;
        try { await admSend(`/api/admin/people/${encodeURIComponent(p.person)}/remove`); drawAdmin(); } catch (e) { alert(e.message); }
      } }) : null)));

  const byProject = d.projects.map((proj) => {
    const who = (role) => d.people.filter((p) => p.projects[proj] === role).map((p) => p.person);
    return el("tr", {}, el("td", { class: "mono", text: proj }), el("td", { text: who("approver").join(", ") || "—" }),
      el("td", { text: who("member").join(", ") || "—" }));
  });

  pane.replaceChildren(el("div", { class: "page adm" },
    el("div", { class: "ph" }, el("h2", { text: "Admin" }), el("span", { class: "muted small", text: "People, their projects and roles" })),
    d.managed ? null : el("p", { class: "warn small", text: "Sign-in is off on this machine: everyone acts as its user and sees every project. Projects and roles here take effect with GitHub sign-in." }),
    sent, invite,
    el("h4", { text: `People (${d.people.length})` }),
    el("table", { class: "adm-table" }, el("tr", {}, ...["Person", "GitHub", "Slack", "Projects", "Invited", "Last seen", ""].map((h) => el("th", { text: h }))), ...rows),
    el("h4", { text: "Projects" }),
    el("table", { class: "adm-table" }, el("tr", {}, ...["Project", "Approvers", "Members"].map((h) => el("th", { text: h }))), ...byProject),
    el("p", { class: "muted small", text: "Admins see every project. A run's approvers are fixed when it starts: a change here counts for runs started afterwards." })));
}

function editRow(p) {
  const error = el("div", { class: "warn small" });
  const save = async () => {
    error.textContent = "";
    const body = { github: $("#admEdGithub").value, slack: $("#admEdSlack").value, admin: $("#admEdAdmin").checked, projects: readRoles("admEd") };
    try { await admSend(`/api/admin/people/${encodeURIComponent(p.person)}`, body); ADM.editing = null; drawAdmin(); } catch (e) { error.textContent = e.message; }
  };
  return el("tr", { class: "adm-edit" }, el("td", { colspan: "7" },
    el("div", { class: "pj-grid" },
      el("label", { text: "Person" }), el("strong", { text: p.person }),
      el("label", { for: "admEdGithub", text: "GitHub login" }), el("input", { id: "admEdGithub", value: p.github }),
      el("label", { for: "admEdSlack", text: "Slack" }), el("input", { id: "admEdSlack", value: p.slack, placeholder: "member id U…" }),
      el("span"), el("label", { class: "pj-check" }, el("input", { type: "checkbox", id: "admEdAdmin", checked: p.admin ? "checked" : null,
        disabled: p.env_admin ? "disabled" : null }), p.env_admin ? " Admin (set in deploy/.env)" : " Admin")),
    projectRoles("admEd", p.projects), error,
    el("div", { class: "row prof-save" }, el("button", { type: "button", text: "Save", onclick: save }),
      el("button", { type: "button", class: "ghost", text: "Cancel", onclick: () => { ADM.editing = null; drawAdmin(); } }))));
}
