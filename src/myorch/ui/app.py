"""The console's web server: the page and its JSON API.

There is no agent in the console: it is a workbench where each run opens as a tab holding its
conversation, and what the user writes goes verbatim to the run (the first message is the request;
later ones are replies to the step that asked). Approvals are buttons.

Local only (127.0.0.1). Defences, since run content is untrusted and the page can approve:
- Host must be localhost/127.0.0.1 (DNS rebinding).
- Every POST needs the X-Myorch-UI header, which a cross-site form or fetch cannot send without a
  CORS preflight we never answer (CSRF).
- Markdown is rendered without raw HTML and with only http(s)/relative links; the page's CSP allows
  scripts from /static only, so injected markup cannot run code or press a button.
"""

from __future__ import annotations

import asyncio
import base64
import getpass

import json
import os
import posixpath
import re
from html import escape, unescape
from pathlib import Path
from typing import Callable
from urllib.parse import quote

import markdown
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from myorch.attachments import ATTACH_PATH, MAX_ATTACH_BYTES
from myorch.channels.auth import acting_kind
from myorch.channels.http import HUMAN_ONLY
from myorch.channels.http import allowed_hosts as channel_allowed_hosts
from myorch.channels.http import labels_of
from myorch.channels.relay import NotAllowed
from myorch.core import ra
from myorch.ui import runview
from myorch.ui.flowgraph import FlowDefs
from myorch.ui.service import ReadUnavailable, Service, image_type

STATIC = Path(__file__).parent / "static"
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


RUN_ROUTE = re.compile(r"^/api/runs/([^/]+)")  # a run's own routes; /api/runs itself lists and starts
RUN_ID_TEXT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")


def feedback_context(d: dict, step: str) -> dict:
    """What a run looked like when someone reported a problem with it: for the review, after it moved on."""
    out = {k: d.get(k) for k in ("status", "flow", "project")}
    out["labels"] = (d.get("labels") or [])[:3]
    out["initiator"] = (d.get("mandate") or {}).get("initiator")
    insts = [i for t in d.get("tree") or [] for i in (t.get("instances") or [] if t.get("kind") == "step"
                                                       else [x for r in t.get("rounds") or [] for x in r.get("instances") or []])]
    i = next((x for x in insts if x.get("id") == step), None) or next((x for x in insts if x.get("step") == step), None)
    if i is not None:
        out["step_status"], out["attempts"] = i.get("status"), i.get("attempts")
        out["step_error"] = (i.get("error") or "")[:1500]
        out["step_summary"] = (i.get("summary") or "")[:500]
    out["failed_steps"] = [x["id"] for x in insts if x.get("status") in ("failed", "waiting_input") and x.get("error")][:10]
    return out


LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+\.)\s")


def _blank_before_lists(text: str) -> str:
    """Agents write a list right under a line of text; Markdown needs a blank line before it."""
    out: list[str] = []
    for line in (text or "").splitlines():
        if LIST_ITEM.match(line) and out and out[-1].strip() and not LIST_ITEM.match(out[-1]):
            out.append("")
        out.append(line)
    return "\n".join(out)


# A link or image address without a scheme, not absolute and not in-page: a path relative to the file.
RELATIVE_URL = re.compile(r'(href|src)="(?![a-zA-Z][a-zA-Z0-9+.-]*:|#|/)([^"]*)"')
# A workspace path to an image written as plain text (ticket.md lists its attachments that way). Not
# inside an attribute value: those start right after a quote, = or /.
IMAGE_PATH = re.compile(r'(?<![\w/"\'=.-])((?:docs|repo)/[\w./-]+?\.(?:png|jpe?g|gif|webp))(?![\w/-])', re.I)


def raw_url(rid: str, path: str) -> str:
    return f"/api/runs/{quote(rid, safe='')}/raw?path={quote(path, safe='/')}"


def render_md(text: str, image: Callable[[str, bool], str | None] | None = None) -> str:
    """Markdown to HTML without raw HTML. `image(path, relative)` turns a path to an image into the
    address the page loads it from (None: leave it); relative paths are relative to the file."""
    text = _blank_before_lists(text)
    md = markdown.Markdown(extensions=["tables", "fenced_code", "sane_lists"])
    md.preprocessors.deregister("html_block")  # raw HTML is shown as text, never as markup
    md.inlinePatterns.deregister("html")
    out = md.convert(text or "")
    if image:
        def relative(m: re.Match) -> str:
            url = image(unescape(m.group(2)), True)
            return f'{m.group(1)}="{escape(url)}"' if url else m.group(0)

        def plain(m: re.Match) -> str:
            url = image(m.group(1), False)
            return f'<a href="{escape(url)}" target="_blank" rel="noopener">{m.group(1)}</a>' if url else m.group(0)

        out = RELATIVE_URL.sub(relative, out)
        out = re.sub(r"(>)([^<]+)", lambda m: m.group(1) + IMAGE_PATH.sub(plain, m.group(2)), out)  # text only
    # Only http(s), relative and in-page links; nothing like javascript: or data:.
    return re.sub(r'(href|src)="(?!https?://|#|/|\.)[^"]*"', r'\1="#"', out)


def run_md(text: str, rid: str, path: str) -> str:
    """A Markdown file of a run: its images (relative to the file, or workspace paths in the text)
    load from the run's workspace."""
    base = posixpath.dirname(path)

    def image(p: str, relative: bool) -> str | None:
        p = p.split("#", 1)[0].split("?", 1)[0]
        full = posixpath.normpath(posixpath.join(base, p) if relative else p)
        if full.startswith(("..", "/")) or not image_type(full):
            return None
        return raw_url(rid, full)

    return render_md(text, image)


def create_app(*, client, store, config: Path, kb_root: Path, data_root: Path, port: int,
               relay=None, watchdog=None, directory=None) -> Starlette:
    """The console: the web adapter of the channel layer. `myorch serve` passes its relay and its
    watchdog; the console reads and writes runs only through the relay."""
    if relay is None:  # standalone (tests): a relay of its own
        from myorch.channels.relay import Relay
        from myorch.storage.events import EventLog

        relay = Relay(client, store, EventLog(data_root / "events.db"), config, kb_root)
    # The person of each request comes from channels/auth.py (svc.user); without login, the host's user.
    svc = Service(relay, config, kb_root, getpass.getuser(), log_dir=data_root / "ui" / "runs", directory=directory)
    from myorch.feedback import FeedbackStore

    feedback_store = FeedbackStore(data_root / "feedback.db")

    def admin_only() -> JSONResponse | None:
        """None for an admin at a browser (channels/people.py); a 403 for anyone else, and for tokens."""
        if svc.is_admin() and acting_kind() != "token":
            return None
        return err("Only an admin can do this.", 403)

    def err(msg: str, code: int = 400) -> JSONResponse:
        return JSONResponse({"error": msg}, status_code=code)

    async def body_of(req: Request) -> dict:
        try:
            b = await req.json()
        except ValueError:
            return {}
        return b if isinstance(b, dict) else {}

    async def index(_: Request) -> Response:
        # Versioned asset URLs: after an update the browser loads the new scripts, not its cached copy.
        html = (STATIC / "index.html").read_text()
        for name in re.findall(r'/static/([\w./-]+\.(?:js|css))"', html):
            v = int((STATIC / name).stat().st_mtime)
            html = html.replace(f'/static/{name}"', f'/static/{name}?v={v}"')
        return Response(html, media_type="text/html")

    async def meta(_: Request) -> Response:
        try:
            seq = await asyncio.to_thread(relay.events_log.last_seq)
        except Exception:  # no event log yet
            seq = 0
        return JSONResponse({"user": svc.user, "auth": acting_kind() != "local", "admin": svc.is_admin(),
                             "data": str(data_root), "seq": seq})

    async def runs(req: Request) -> Response:
        if req.method == "POST":  # start: the first message is the request, saved verbatim
            b = await body_of(req)
            flow, project = str(b.get("flow") or ""), (str(b.get("project") or "") or None)
            inputs = {str(k): str(v) for k, v in (b.get("inputs") or {}).items()}
            try:
                images = [base64.b64decode(str(x), validate=True) for x in b.get("images") or []]  # attached to the request
                files = [{"data": base64.b64decode(str(f.get("data") or ""), validate=True), "name": str(f.get("name") or "")[:200],
                          "label": str(f.get("label") or "")[:160]} for f in b.get("files") or [] if isinstance(f, dict)]
            except ValueError:
                return err("An attached file is not valid base64.")
            try:
                kn = b.get("knowledge")  # names to mount; absent: the project's defaults
                run_id = await svc.start(flow, project, inputs, str(b.get("message") or ""),
                                         [str(x) for x in kn] if isinstance(kn, list) else None, labels_of(b), images, files)
            except NotAllowed as e:  # not one of this person's projects
                return err(str(e), 403)
            except (ValueError, FileNotFoundError) as e:
                return err(str(e))
            return JSONResponse({"run_id": run_id})
        q = req.query_params
        filters = dict(project=q.get("project") or None, label=q.get("label") or q.get("q") or None,
                       mine=q.get("mine") == "1")
        alerts = watchdog.alerts() if watchdog is not None else []
        paged = "cursor" in q or "scope" in q
        try:
            limit = int(q.get("limit", 20 if paged else 60))
        except ValueError:
            return err("Expected an integer limit.")
        if paged:
            try:
                data = await svc.run_page(limit=limit, cursor=q.get("cursor", ""), scope=q.get("scope", "all"),
                                          alerts=alerts, choices=q.get("choices") == "1", **filters)
            except ValueError as e:
                return err(str(e))
            live = data.pop("_live", {})
        else:
            data = await svc.runs(limit=limit, **filters)
            live = {r["run_id"]: r for r in data["runs"] if r["status"] == "RUNNING"}
        if alerts and live:  # steps that are alive but not getting anywhere (myorch/watchdog.py)
            data["inbox"] += [{"kind": "watchdog", "run_id": a["run_id"], "step": a["instance"], "alert": a["id"],
                               "text": f"{a['label']}: {a['reason']}", "project": live[a["run_id"]].get("project"),
                               "flow": live[a["run_id"]].get("flow")} for a in alerts if a["run_id"] in live]
        return JSONResponse(data)

    async def waiting(req: Request) -> Response:
        """Waiting-step hints for the CLI's already listed running IDs."""
        ids = req.query_params.get("runs", "").split(",")
        if len(ids) > 50 or not all(RUN_ID_TEXT.fullmatch(rid) for rid in ids):
            return err("Expected 1-50 run IDs.")
        result = {}
        for rid, evs in (await relay.activity_events(ids)).items():
            view = runview.activity(evs)
            if svc.sees(view["mandate"].get("project")) and svc.can_act(view):
                result[rid] = [w["step"] for w in view["waiting"]]
        return JSONResponse(result)

    async def run_detail(req: Request) -> Response:
        rid = req.path_params["rid"]
        try:
            if req.query_params.get("summary") == "1":
                started = await relay.started(rid)
                if started is None:
                    return err("The run does not exist or has not started yet.", 404)
                return JSONResponse({"run_id": rid, "initiator": started.get("initiator")})
            d = await svc.run_detail(rid)
        except ValueError as e:
            return err(str(e))
        if not d:
            return err("The run does not exist or has not started yet.", 404)
        from myorch.core.flow import role_of

        d["role"] = role_of(d.get("flow") or "", d.get("role"))  # what the flow does: the page decides by role
        d["labels"] = await svc.run_labels(rid)
        d["conversation"] = await svc.conversation(rid, d)
        for it in d["conversation"]["items"]:  # approval.questions: each question's background, as the page shows it
            for q in it.get("questions") or []:
                q["detail_html"] = render_md(q["detail"]) if q.get("detail") else ""
        if watchdog is not None and d["status"] == "running":
            items = d["conversation"]["items"]
            for a in watchdog.alerts(rid):
                items.append({"kind": "watchdog", "step": a["instance"], "alert": a["id"], "label": a["label"],
                              "reason": a["reason"], "evidence": a["evidence"], "at": a["at"]})
        d["can_request_changes"] = svc.can_request_changes
        if d["flow"] == ra.FLOW:
            d["ra"] = await svc.ra_detail(rid, d)
            d["ra"]["viewer"] = svc.user
            d["ra"]["editable"] = (d["status"] == "running" and acting_kind() != "token" and svc.can_act(d)
                                  and d["ra"]["phase"] in ("questions", "approval"))
        deciders = svc.deciders(d)
        d["deciders"], d["can_act"] = sorted(deciders) if deciders is not None else None, svc.can_act(d)
        return JSONResponse(d)

    async def act(req: Request) -> Response:
        """reply / approve / reject / cancel, done by the user on the page."""
        rid, action = req.path_params["rid"], req.path_params["action"]
        b = await body_of(req)
        step, text = str(b.get("step") or ""), str(b.get("text") or "")
        if action == "ra" and acting_kind() == "token":
            return err("Sign in to the console to answer or decide a review.", 403)
        if action in HUMAN_ONLY and acting_kind() == "token":
            return err(f"A personal token cannot {action}: sign in to the console, or use Slack.", 403)
        try:
            if action == "ra":
                await relay.decide_ra(rid, b, via="web", account=svc.user)
            elif action == "reply":
                files = [f if isinstance(f, dict) else str(f) for f in [*(b.get("files") or []), *(b.get("images") or [])]]
                if not text.strip() and not files:
                    return err("The reply cannot be empty.")
                await svc.reply(rid, step, text, files)
            elif action == "approve":
                await svc.approve(rid, step, text)
            elif action == "reject":
                await svc.reject(rid, step, text)
            elif action == "cancel":
                await svc.cancel(rid)
            elif action == "resume":  # a failed or cancelled run: its failed steps run again
                steps = [str(x) for x in b.get("steps") or []]
                return JSONResponse({"ok": True, "reset": await svc.resume(rid, steps or None)})
            elif action == "changes":  # a gate with approval.questions sends back its answers; text is a note
                await svc.request_changes(rid, step, text)
            elif action == "answer":  # one question at a gate with approval.questions
                question = str(b.get("question") or "")
                if not text.strip():
                    return err("The answer cannot be empty.")
                await svc.answer(rid, step, question, text)
            elif action == "dismiss":  # a watchdog alert, seen by the user
                if watchdog is None or not any(a["id"] == text for a in watchdog.alerts(rid)) or not watchdog.dismiss(text, svc.user):
                    return err("No such alert, or it was already handled.", 404)
            else:
                return err("Unknown action.", 404)
        except NotAllowed as e:  # not one of their projects, or a run that names its deciders
            return err(str(e), 403)
        except ValueError as e:  # the step is not waiting for this, bad ids
            return err(str(e), 409)
        return JSONResponse({"ok": True})

    async def attach(req: Request) -> Response:
        """POST /api/runs/{rid}/attachments?name=<file name>: the bytes of one file; answers {path, derived}.
        The reply names it afterwards."""
        if int(req.headers.get("content-length") or 0) > MAX_ATTACH_BYTES:
            return err(f"The file is larger than {MAX_ATTACH_BYTES // 1_000_000} MB.", 413)
        try:
            return JSONResponse(await svc.attach(req.path_params["rid"], await req.body(), req.query_params.get("name", "")[:200]))
        except NotAllowed as e:
            return err(str(e), 403)
        except (ValueError, RuntimeError) as e:
            return err(str(e))

    async def knowledge(req: Request) -> Response:
        if req.query_params.get("project") and not svc.sees(req.query_params["project"]):
            return err("No such project.", 404)
        try:
            if req.query_params.get("all"):
                return JSONResponse(await svc.knowledge_all())
            return JSONResponse(await svc.knowledge_catalog(req.query_params.get("project") or None))
        except (ValueError, RuntimeError) as e:  # a broken registry file, Docker down
            return err(str(e))

    async def knowledge_edit(req: Request) -> Response:
        """POST /api/knowledge/{op}: check | register | remove, body {name, project, data, replace}."""
        if (denied := admin_only()) is not None:
            return denied
        b = await body_of(req)
        try:
            return JSONResponse(await svc.knowledge_edit(req.path_params["op"], str(b.get("name") or ""),
                                                         b.get("project") or None, b.get("data") or {}, bool(b.get("replace"))))
        except (ValueError, RuntimeError) as e:  # KnowledgeError is a ValueError
            return err(str(e))

    async def schedules(_: Request) -> Response:
        if (denied := admin_only()) is not None:
            return denied
        try:
            return JSONResponse(await svc.schedules())
        except Exception as e:  # Temporal unreachable: the console shows why instead of failing the view
            return err(f"Cannot read the schedules: {e}")

    async def schedule_action(req: Request) -> Response:
        """POST /api/schedules/{name}/{op}: pause | resume | trigger."""
        if (denied := admin_only()) is not None:
            return denied
        try:
            await svc.schedule_action(req.path_params["name"], req.path_params["op"])
            return JSONResponse({"ok": True})
        except Exception as e:  # unknown schedule or action, Temporal down
            return err(str(e))

    async def step_knowledge(req: Request) -> Response:
        try:
            return JSONResponse(await svc.step_knowledge_use(req.path_params["rid"], req.path_params["iid"]))
        except (ValueError, RuntimeError) as e:
            return err(str(e))

    async def eval_cases(req: Request) -> Response:
        """Reviewer-eval cases (myorch/evals.py): candidates and their findings; POST keeps the real ones."""
        from myorch import evals

        if (denied := admin_only()) is not None:  # cases hold every project's code and findings
            return denied
        if req.method == "POST":
            b = await body_of(req)
            try:
                return JSONResponse(evals.decide(data_root, req.path_params["cid"], list(b.get("keep") or []), svc.user))
            except ValueError as e:
                return err(str(e))
        def with_replays():  # a postmortem case: did each replay catch the expected findings?
            out = []
            for c in evals.list_cases(data_root):
                if c.get("status") == "draft":
                    continue
                want = evals.expected(c) if c.get("status") == "confirmed" else c.get("findings") or []
                c["replay_scores"] = {}
                for phase, rid in (c.get("replays") or {}).items():
                    text = store.read_file(f"runs/{rid}/docs/review/round-1/verified.json")
                    found = json.loads(text) if text else None
                    c["replay_scores"][phase] = {"run": rid, **(evals.score(found, want) if isinstance(found, list) else {"pending": True})}
                out.append(c)
            return out
        return JSONResponse(await asyncio.to_thread(with_replays))

    async def step_files(req: Request) -> Response:
        try:
            return JSONResponse(await svc.step_files(req.path_params["rid"], req.path_params["iid"]))
        except (ValueError, RuntimeError) as e:
            return err(str(e))

    async def list_files(req: Request) -> Response:
        try:
            return JSONResponse(await svc.list_files(req.path_params["rid"], req.query_params.get("dir", "docs")))
        except (ValueError, RuntimeError) as e:
            return err(str(e))

    async def read_file(req: Request) -> Response:
        path, rid = req.query_params.get("path", ""), req.path_params["rid"]
        if image_type(path):  # the page loads the bytes from /raw; a binary file read as text is noise
            return JSONResponse({"path": path, "text": "", "html": None, "image": raw_url(rid, path)})
        try:
            text = await svc.read_file(rid, path)
        except (ValueError, RuntimeError) as e:  # RuntimeError: the storage helper (Docker) failed
            return err(str(e))
        if text is None:
            return err(f"No such file: {path}.", 404)
        return JSONResponse({"path": path, "text": text, "html": run_md(text, rid, path) if path.endswith(".md") else None})

    async def read_raw(req: Request) -> Response:
        path = req.query_params.get("path", "")
        if not image_type(path) and ATTACH_PATH.fullmatch(path):  # an attached document: downloaded, never shown
            try:
                data = await svc.read_attachment(req.path_params["rid"], path)
            except (ValueError, RuntimeError) as e:
                return err(str(e))
            if data is None:
                return err(f"No such file: {path}.", 404)
            name = re.sub(r"[^\w.-]", "_", req.query_params.get("name") or path.rsplit("/", 1)[-1])[:120]
            return Response(data, media_type="application/octet-stream",
                            headers={"content-disposition": f'attachment; filename="{name}"', "content-security-policy": "sandbox",
                                     "x-content-type-options": "nosniff", "cache-control": "no-store"})
        try:
            got = await svc.read_image(req.path_params["rid"], path)
        except (ValueError, RuntimeError) as e:
            return err(str(e))
        if got is None:
            return err(f"No such file: {path}.", 404)
        data, kind = got
        # An image only, never a document: no script, and a sandbox even when opened on its own.
        return Response(data, media_type=kind, headers={"content-security-policy": "sandbox", "cache-control": "no-store"})

    async def changes(req: Request) -> Response:
        try:
            d = await svc.changes(req.path_params["rid"], req.query_params.get("against"))
        except (ValueError, RuntimeError) as e:
            return err(str(e))
        d["summary_html"] = render_md(d["summary"]) if d["summary"] else None
        d["risk_html"] = render_md(d["risk"]) if d["risk"] else None
        return JSONResponse(d)

    async def flows(_: Request) -> Response:
        return JSONResponse(await asyncio.to_thread(svc.flows))

    async def projects(req: Request) -> Response:
        if req.method == "POST":
            if (denied := admin_only()) is not None:
                return denied
            try:
                return JSONResponse(await svc.create_project(await body_of(req)))
            except (ValueError, RuntimeError, FileNotFoundError) as e:
                return err(str(e))
        return JSONResponse(await asyncio.to_thread(svc.projects))

    async def templates(_: Request) -> Response:
        if (denied := admin_only()) is not None:
            return denied
        return JSONResponse(svc.templates())

    # ---- the admin page (channels/people.py): people, their projects and roles -----------------

    def project_names() -> list[str]:
        from myorch import project as projects

        return projects.list_projects(kb_root)

    async def admin_people(req: Request) -> Response:
        if (denied := admin_only()) is not None:
            return denied
        if directory is None:
            return err("The admin page needs myorch serve.", 404)
        from myorch.channels.people import PeopleError

        names = project_names()
        note = ""
        if req.method == "POST":  # invite
            b = await body_of(req)
            try:
                fields = admin_fields(b, invite=True)
                github, github_id, note = await lookup_github(fields["github"])
                fields["person"] = directory.invite(svc.user, fields["person"], github, fields["slack"], fields["projects"],
                                                    fields["admin"], names, github_id=github_id)
            except PeopleError as e:
                return err(str(e))
        return JSONResponse({"people": directory.people(names), "projects": names, "you": svc.user, "note": note,
                             "managed": directory.managed, "url": os.environ.get("MYORCH_PUBLIC_URL", "")})

    async def admin_person(req: Request) -> Response:
        """POST /api/admin/people/{person}: change accounts, admin, projects; .../remove: remove them."""
        if (denied := admin_only()) is not None:
            return denied
        if directory is None:
            return err("The admin page needs myorch serve.", 404)
        from myorch.channels.people import PeopleError

        person, op = req.path_params["person"], req.path_params.get("op", "")
        b = await body_of(req)
        note = ""
        try:
            if op == "remove":
                directory.remove(svc.user, person)
            elif op == "":
                fields = admin_fields(b, invite=False)
                github, github_id = fields["github"], None
                current = (directory.config().identities.get(person) or {}).get("github", "")
                if github is not None and github.lower() != current.lower():  # a new account: pin it too
                    github, github_id, note = await lookup_github(github)
                    directory.check_pin(person, github_id)
                directory.update(svc.user, person, github, fields["slack"], fields["projects"], fields["admin"], project_names())
                if github_id:
                    directory.store.pin_github(person, github, github_id)
            else:
                return err("Unknown action.", 404)
        except PeopleError as e:
            return err(str(e))
        return JSONResponse({"people": directory.people(project_names()), "projects": project_names(), "you": svc.user,
                             "note": note, "managed": directory.managed, "url": os.environ.get("MYORCH_PUBLIC_URL", "")})

    async def admin_avatar(req: Request) -> Response:
        """A person's GitHub picture for the admin page (kept at their sign-in; admins only)."""
        if (denied := admin_only()) is not None:
            return denied
        from myorch.attachments import sniff_image
        from myorch.channels.auth import AVATAR_TYPES

        data = directory.store.avatar(req.path_params["person"]) if directory is not None else None
        if not data:
            return err("No picture.", 404)
        return Response(data, media_type=AVATAR_TYPES[sniff_image(data) or "png"],
                        headers={"content-security-policy": "sandbox", "cache-control": "private, max-age=300"})

    async def feedback(req: Request) -> Response:
        """POST /api/feedback: report a problem (anyone). The run's state at this moment goes with it."""
        from myorch.feedback import FeedbackError

        b = await body_of(req)
        run_id, step = str(b.get("run_id") or "").strip(), str(b.get("step") or "").strip()[:200]
        if run_id and not RUN_ID_TEXT.match(run_id):
            return err(f"Not a run id: {run_id[:80]}")
        context: dict = {}
        if run_id:
            try:
                d = await svc.run_detail(run_id)
            except Exception:  # the report goes in without the run state, never fails for it
                d = None
            if d and svc.sees(d.get("project")):
                context = feedback_context(d, step)
        try:
            issue = await asyncio.to_thread(feedback_store.add, svc.user, str(b.get("text") or ""), run_id, step,
                                            str(b.get("page") or ""), context)
        except FeedbackError as e:
            return err(str(e))
        return JSONResponse({"issue": issue})

    async def admin_feedback(req: Request) -> Response:
        """GET /api/admin/feedback?status=open|reviewed|resolved (none: all); POST .../{id}: review one."""
        if (denied := admin_only()) is not None:
            return denied
        from myorch.feedback import FeedbackError

        if req.method == "POST":
            b = await body_of(req)
            note = b.get("note")
            try:
                await asyncio.to_thread(feedback_store.review, int(req.path_params["iid"]), svc.user,
                                        str(b.get("status") or ""), None if note is None else str(note))
            except (FeedbackError, ValueError) as e:
                return err(str(e))
        status = req.query_params.get("status") or None
        issues, counts = await asyncio.gather(asyncio.to_thread(feedback_store.list, status),
                                              asyncio.to_thread(feedback_store.counts))
        return JSONResponse({"issues": issues, "counts": counts})

    def admin_fields(b: dict, invite: bool) -> dict:
        """The admin page's fields, typed: strings, a dict of project roles, admin only when exactly true."""
        from myorch.channels.people import PeopleError

        def text(k: str) -> str | None:
            v = b.get(k)
            if v is None:
                return "" if invite else None
            if not isinstance(v, str):
                raise PeopleError(f"{k} must be text")
            return v.strip()

        projects = b.get("projects")
        if projects is not None and not isinstance(projects, dict):
            raise PeopleError("projects must map project names to roles")
        admin = b.get("admin")
        return {"person": text("person") or "", "github": text("github"), "slack": text("slack"),
                "projects": {str(k): str(v) for k, v in projects.items() if v} if isinstance(projects, dict) else ({} if invite else None),
                "admin": admin is True if (invite or admin is not None) else None}

    async def lookup_github(login: str | None) -> tuple[str, int | None, str]:
        """The account's canonical login and numeric id (pinned, so only that account signs in as the person)."""
        from myorch.channels.auth import github_account
        from myorch.channels.people import PeopleError

        if not login:
            return login or "", None, ""
        try:
            canonical, uid = await github_account(login)
        except ValueError as e:
            raise PeopleError(str(e)) from e
        except RuntimeError as e:  # GitHub not reachable: pinned at the first sign-in instead
            return login, None, f"Could not check {login} on GitHub ({e}); the account is pinned when they first sign in."
        return canonical, uid, ""

    flowdefs = FlowDefs(config, kb_root)  # flow definitions, read live from flows/ (ui/flowgraph.py)

    async def flowdefs_overview(_: Request) -> Response:
        return JSONResponse(await asyncio.to_thread(flowdefs.overview))

    async def flowdefs_version(_: Request) -> Response:
        return JSONResponse({"version": await asyncio.to_thread(flowdefs.version)})

    async def flowdefs_graph(req: Request) -> Response:
        q = req.query_params
        if q.get("project") and not svc.sees(q["project"]):  # not expanded with another project's settings
            return err("No such project.", 404)
        inputs = {k[2:]: v for k, v in q.items() if k.startswith("i.")}
        return JSONResponse(await asyncio.to_thread(flowdefs.graph, req.path_params["flow"], q.get("project"), inputs))

    routes = [
        Route("/", index),
        Route("/api/meta", meta),
        Route("/api/runs", runs, methods=["GET", "POST"]),
        Route("/api/waiting", waiting),
        Route("/api/runs/{rid}", run_detail),
        Route("/api/runs/{rid}/do/{action:str}", act, methods=["POST"]),
        Route("/api/runs/{rid}/attachments", attach, methods=["POST"]),
        Route("/api/runs/{rid}/steps/{iid}", step_files),
        Route("/api/runs/{rid}/steps/{iid}/knowledge", step_knowledge),
        Route("/api/schedules", schedules),
        Route("/api/schedules/{name}/{op:str}", schedule_action, methods=["POST"]),
        Route("/api/knowledge", knowledge),
        Route("/api/knowledge/{op:str}", knowledge_edit, methods=["POST"]),
        Route("/api/evals", eval_cases),
        Route("/api/evals/{cid}", eval_cases, methods=["POST"]),
        Route("/api/runs/{rid}/files", list_files),
        Route("/api/runs/{rid}/file", read_file),
        Route("/api/runs/{rid}/raw", read_raw),
        Route("/api/runs/{rid}/changes", changes),
        Route("/api/flows", flows),
        Route("/api/projects", projects, methods=["GET", "POST"]),
        Route("/api/templates", templates),
        Route("/api/flowdefs", flowdefs_overview),
        Route("/api/flowdefs/version", flowdefs_version),
        Route("/api/flowdefs/{flow}", flowdefs_graph),
        Route("/api/feedback", feedback, methods=["POST"]),
        Route("/api/admin/feedback", admin_feedback),
        Route("/api/admin/feedback/{iid:int}", admin_feedback, methods=["POST"]),
        Route("/api/admin/people", admin_people, methods=["GET", "POST"]),
        Route("/api/admin/people/{person}", admin_person, methods=["POST"]),
        Route("/api/admin/people/{person}/avatar", admin_avatar),
        Route("/api/admin/people/{person}/{op:str}", admin_person, methods=["POST"]),
        Mount("/static", app=StaticFiles(directory=STATIC)),
    ]
    async def unavailable(_: Request, exc: ReadUnavailable) -> Response:
        return JSONResponse({"error": str(exc)}, status_code=503, headers={"Retry-After": "5"})

    app = Starlette(routes=routes, exception_handlers={ReadUnavailable: unavailable})
    allowed_hosts = channel_allowed_hosts(port)

    class Guard:
        def __init__(self, inner) -> None:
            self.inner = inner

        async def __call__(self, scope, receive, send_):
            if scope["type"] != "http":
                return await self.inner(scope, receive, send_)
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            path, method = scope.get("path", ""), scope.get("method", "GET")
            if headers.get("host", "") not in allowed_hosts:
                return await PlainTextResponse("bad host", 403)(scope, receive, send_)
            if method not in ("GET", "HEAD") and headers.get("x-myorch-ui") != "1":
                return await PlainTextResponse("missing X-Myorch-UI header", 403)(scope, receive, send_)
            # A run's pages and actions (/api/runs/<id>...): only for someone who sees the run's project
            # (channels/people.py). Not "no access": the run does not exist for them.
            m = RUN_ROUTE.match(path)  # the path is already decoded: the id checked is the id the route gets
            if m:
                try:
                    seen = await relay.sees_run(m.group(1), relay.person("web", svc.user), recorded_only=method == "GET")
                except ValueError:  # not a run id at all
                    seen = False
                if not seen:
                    return await JSONResponse({"error": "The run does not exist or has not started yet."}, status_code=404)(scope, receive, send_)

            async def send_with_headers(message):
                if message["type"] == "http.response.start":
                    h = list(message.get("headers", []))
                    h += [(b"content-security-policy", CSP.encode()), (b"x-content-type-options", b"nosniff"),
                          (b"referrer-policy", b"no-referrer")]
                    message = {**message, "headers": h}
                await send_(message)

            return await self.inner(scope, receive, send_with_headers)

    return Guard(app)  # type: ignore[return-value]
