// Problem reports (POST /api/feedback, myorch/feedback.py): a tab on the right edge opens a small panel to
// say what went wrong in a run. The run and step come from the tab you are on; the server keeps what the run
// looked like at that moment, for the admin's daily review (admin.js, Issues).

const FB = { open: false, sent: null, error: "", text: "", run: "", step: "", busy: false };

const fbTab = el("button", { type: "button", class: "fb-tab", title: "Report a problem with a run", text: "Report a problem",
  onclick: () => (FB.open ? fbClose() : fbOpen()) });
const fbPanel = el("aside", { class: "fb-panel", role: "dialog", "aria-label": "Report a problem", hidden: "hidden" });
document.body.append(fbTab, fbPanel);
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && FB.open) fbClose(); });

function fbOpen() {
  const t = activeTab();
  FB.open = true; FB.sent = null; FB.error = "";
  if (!FB.text.trim()) { FB.run = t?.run || ""; FB.step = t?.step || ""; }  // a half-written report keeps what it was about
  fbDraw();
  fbPanel.querySelector("textarea")?.focus();
}
function fbClose() { FB.open = false; fbPanel.hidden = true; fbTab.classList.remove("on"); }

// The step's error, from the detail the page already has: shown, and one click quotes it in the report.
function fbStepError() {
  const d = FB.run ? DETAIL.get(FB.run) : null;
  if (!d || !FB.step) return "";
  const i = findInstanceIn(d, FB.step);
  return (i?.error || "").trim();
}

function fbDraw() {
  fbPanel.hidden = false; fbTab.classList.add("on");
  const close = el("button", { type: "button", class: "ghost small adm-x", text: "×", title: "Close (Esc)", onclick: fbClose });
  if (FB.sent) {
    fbPanel.replaceChildren(close, el("h3", { text: "Thanks, it is on the list" }),
      el("p", { class: "small", text: `Issue #${FB.sent.id}${FB.sent.run_id ? ` about ${FB.sent.run_id}${FB.sent.step ? ` · ${FB.sent.step}` : ""}` : ""}. An admin reviews the list every day.` }),
      el("div", { class: "row" }, el("button", { type: "button", class: "ghost small", text: "Report another", onclick: () => { FB.sent = null; fbOpen(); } })));
    return;
  }
  const d = FB.run ? DETAIL.get(FB.run) : null;
  const err = fbStepError();
  const runIn = el("input", { id: "fbRun", value: FB.run, placeholder: "run id, e.g. development-53a93890", oninput: (e) => { FB.run = e.target.value.trim(); } });
  const stepIn = el("input", { id: "fbStep", value: FB.step, placeholder: "step (optional), e.g. classify-risk", oninput: (e) => { FB.step = e.target.value.trim(); } });
  const box = el("textarea", { id: "fbText", rows: "6", oninput: (e) => { FB.text = e.target.value; },
    placeholder: "What went wrong, and what you expected instead.\nFor example: classify-risk failed before the agent started: the sandbox said the prompt is over 32 KB." });
  box.value = FB.text;
  const about = d ? el("div", { class: "fb-about" },
    st(d.status), el("b", { text: d.labels?.[0] || d.flow || FB.run }), el("span", { class: "muted", text: ` · ${d.flow || ""} · ${d.status}` })) : null;
  fbPanel.replaceChildren(close,
    el("h3", { text: "Report a problem" }),
    el("p", { class: "fb-hint", text: "Say which run, and what exactly went wrong: the step, what you saw (an error, a wrong result, a stuck step) and what you expected. The run's state right now is saved with it." }),
    el("label", { class: "adm-k", for: "fbRun", text: "Run" }), runIn, about,
    el("label", { class: "adm-k", for: "fbStep", text: "Step" }), stepIn,
    err ? el("div", { class: "fb-err" }, el("div", { class: "small muted", text: "The step's error" }), el("pre", { text: err.slice(0, 600) }),
      el("button", { type: "button", class: "ghost small", text: "Quote it in the report", onclick: () => {
        FB.text = `${FB.text.trim() ? `${FB.text.trim()}\n\n` : ""}Error: ${err.split("\n").slice(0, 4).join("\n")}`;
        box.value = FB.text; box.focus();
      } })) : null,
    el("label", { class: "adm-k", for: "fbText", text: "What went wrong" }), box,
    el("div", { class: "warn small", text: FB.error }),
    el("div", { class: "row adm-acts" }, el("button", { type: "button", text: FB.busy ? "Sending…" : "Send", disabled: FB.busy ? "disabled" : null, onclick: fbSend }),
      el("span", { class: "muted small", text: "Ctrl+Enter sends" })));
  box.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); fbSend(); } });
}

async function fbSend() {
  if (FB.busy) return;
  if (!FB.text.trim()) { FB.error = "Say what went wrong."; fbDraw(); return; }
  FB.busy = true; FB.error = ""; fbDraw();
  try {
    const r = await api("/api/feedback", { method: "POST", body: { run_id: FB.run, step: FB.step, text: FB.text, page: location.hash } });
    FB.sent = r.issue; FB.text = "";
  } catch (e) { FB.error = `Not sent: ${e.message}`; }
  FB.busy = false; fbDraw();
}
