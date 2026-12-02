// The docs view (activity bar, Docs): search the User manual and the Flow manual and open a section.
// The indexes are generated with the docs (docs/build-html.py, docs/workflows/build.py): every
// chapter and heading with its link on the published docs, so they never drift from the docs.

const DOCS_SITE = "https://leweii.github.io/myorch/";  // SITE in docs/build-html.py (tests/test_ui.py checks)
const DOCS = { list: null };
const DOCS_START = [  // shown above the chapters while nothing is typed: what most people come for
  ["12-console", "Operations guide: using the console"], ["13-server", "Setup guide: a shared server"],
  ["04-setup", "Setup guide: one person on a Mac"], ["11-troubleshooting", "Troubleshooting"]];

async function docsOpenView() {
  if (!DOCS.list) {
    $("#docList").replaceChildren(el("div", { class: "muted small pad", text: "Loading…" }));
    try {
      const [manual, flows] = await Promise.all([api("/static/docs-manual.json"), api("/static/docs-flows.json")]);
      DOCS.list = [...manual, ...flows];
    } catch (e) { $("#docList").replaceChildren(el("div", { class: "muted small pad", text: `Could not load the docs index: ${e.message}` })); return; }
  }
  docsRender();
}

function docItem(e, label, snippet) {
  return el("a", { class: "doc-item", href: e.u, target: "_blank", rel: "noopener", title: e.u },
    el("span", { class: "dt", text: label || e.t }), e.c ? el("span", { class: "dc", text: e.c }) : null,
    snippet ? el("span", { class: "dx", text: snippet }) : null);
}

// Where a word occurs in a section's text, with a little around it.
function snippetOf(text, word) {
  const i = text.toLowerCase().indexOf(word);
  if (i < 0) return "";
  const from = Math.max(0, i - 50), to = Math.min(text.length, i + word.length + 70);
  return `${from ? "…" : ""}${text.slice(from, to).trim()}${to < text.length ? "…" : ""}`;
}

function docsRender() {
  const box = $("#docList"), q = $("#docSearch").value.trim().toLowerCase();
  if (!DOCS.list) return;
  if (!q) {
    const byKey = (k) => DOCS.list.find((e) => e.u === `${DOCS_SITE}#ch-${k}`);
    const start = DOCS_START.map(([k, label]) => byKey(k) && docItem(byKey(k), label)).filter(Boolean);
    const groups = {};
    for (const e of DOCS.list) if (!e.c) (groups[e.g] ||= []).push(e);  // chapters only
    box.replaceChildren(el("div", { class: "doc-grp", text: "Start here" }), ...start,
      ...Object.entries(groups).flatMap(([g, list]) => [el("div", { class: "doc-grp", text: g }), ...list.map((e) => docItem(e))]));
    return;
  }
  // Every word must occur in the title, the chapter or the section's text. Titles rank first.
  const words = q.split(/\s+/);
  const hits = DOCS.list.map((e) => {
    const t = e.t.toLowerCase(), x = (e.x || "").toLowerCase(), all = `${t} ${e.c.toLowerCase()} ${x}`;
    if (!words.every((w) => all.includes(w))) return null;
    const inTitle = words.filter((w) => t.includes(w)).length;
    const often = words.reduce((n, w) => n + Math.min(x.split(w).length - 1, 10), 0);  // among text matches, more is better
    const score = (words.length - inTitle) * 2 + (t.startsWith(words[0]) ? 0 : 1) + (e.c ? 0.5 : 0) - often * 0.15;
    const missing = words.find((w) => !t.includes(w) && x.includes(w));
    return { e, score, snippet: missing ? snippetOf(e.x, missing) : "" };
  }).filter(Boolean).sort((a, b) => a.score - b.score).slice(0, 80);
  box.replaceChildren(...(hits.length ? hits.map((h) => docItem(h.e, "", h.snippet))
    : [el("div", { class: "muted small pad", text: `Nothing in the docs matches "${q}".` })]));
}

$("#docSearch").addEventListener("input", docsRender);
$("#docSearch").addEventListener("keydown", (e) => {  // Enter opens the first result
  if (e.key === "Enter") { const a = $("#docList .doc-item"); if (a) { e.preventDefault(); window.open(a.href, "_blank", "noopener"); } }
});

// A link to a flow's chapter in the Flow manual (the run page shows it next to the run's flow).
function flowManualLink(role) {
  return role ? el("a", { class: "doc-link", href: `${DOCS_SITE}workflows/#ch-${encodeURIComponent(role)}`, target: "_blank", rel: "noopener",
    title: `What the ${role} flow does, step by step`, text: "Flow manual ↗" }) : null;
}
