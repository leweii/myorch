"""The relay over HTTP, for the web adapter (the console in the browser), mounted at /channel.

    GET  /channel/events?after=<seq>[&run=<id>]   Server-Sent Events: every event after <seq>, as it
                                                  is written (`id:` is the seq; reconnect with
                                                  Last-Event-ID or ?after= to continue without gaps)
    GET  /channel/events.json?after=&run=&limit=  the same events as one JSON list (no streaming)
    GET  /channel/output?run=<id>[&step=<instance>][&after=<seq>]
                                                  Server-Sent Events: the live output of running steps
                                                  (event `output`, data {seq, step, attempt, turn, text})
    GET  /channel/runs?limit=[&label=]            recent runs: run_started data + engine status + labels;
                                                  label (or q): only runs with that label, e.g. MD-18700
                                                  (any case), or whose id contains it; searches every run
    POST /channel/runs                            start {flow, project, inputs, message, labels?}
    POST /channel/runs/<id>/<command>             reply {step, text} · approve {step} · reject {step}
                                                  (header X-Myorch-Via: web | claude-code; claude-code may
                                                  not approve, reject or request changes)
                                                  · changes {step, text} · cancel {}
                                                  · resume {steps?} (a failed or cancelled run)
    GET  /channel/runs/<id>/files?dir=docs        file list in the run's workspace
    GET  /channel/runs/<id>/file?path=            one file
    GET  /channel/runs/<id>/steps/<instance>      a step's manifest, output files and log tail
    GET  /channel/runs/<id>/changes?base=         the change against origin/<base> and review material

Commands from the browser are made by the local user (`via: web`). Local only: the host must be
127.0.0.1 or localhost, and every POST needs the X-Myorch-UI header (no cross-site requests).
"""

from __future__ import annotations

import asyncio
import getpass
import json
import os
import re

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from myorch.channels.auth import acting_kind, acting_user
from myorch.channels.relay import NotAllowed, Relay


def allowed_hosts(port: int) -> set[str]:
    """Host values the console and the relay accept: 127.0.0.1/localhost (DNS rebinding), plus
    MYORCH_UI_ALLOWED_HOSTS (host:port, comma-separated) when the console is reached by a LAN address.
    The console has no login: whoever reaches such an address can start and approve runs."""
    extra = {h.strip() for h in os.environ.get("MYORCH_UI_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return {f"127.0.0.1:{port}", f"localhost:{port}"} | extra


RUN_PATH = re.compile(r"^/runs/([^/]+)/")  # a run's own routes; /runs itself lists and starts
KEEPALIVE = 15.0  # seconds: an SSE comment line keeps proxies and the browser from closing the stream


# Who may send commands through this API, by the X-Myorch-Via header (default web: the console). An
# agent (claude-code: the local Claude Code channel, channels/claude_code.py) may start, reply and
# resume, never approve: the human gate stays with people.
VIAS = ("web", "claude-code")
HUMAN_ONLY = ("approve", "reject", "changes")


def labels_of(body: dict) -> list[str] | None:
    """`labels` of a start request: a list, or one comma-separated string."""
    raw = body.get("labels")
    if isinstance(raw, str):
        raw = raw.split(",")
    return [str(x) for x in raw if str(x).strip()] if isinstance(raw, list) else None


def create_channel_app(relay: Relay, port: int, user: str | None = None):
    default_account = user or getpass.getuser()  # without login (channels/auth.py); else the signed-in person

    def via_of(req: Request) -> str:
        v = req.headers.get("x-myorch-via", "web")
        if v not in VIAS:
            raise ValueError(f"unknown X-Myorch-Via {v!r}")
        return v

    def err(msg: str, code: int = 400) -> JSONResponse:
        return JSONResponse({"error": msg}, status_code=code)

    def who() -> str:
        """The person of this request (channels/auth.py), for what they may see (channels/people.py)."""
        return relay.person("web", acting_user(default_account))

    async def visible_only(source, person: str):
        """Only the events of runs the person sees: other projects' runs are not theirs to see."""
        async for e in source:
            if await relay.sees_run(e.run_id, person):
                yield e

    async def still_allowed(source, run: str, person: str, every: float = 5.0):
        """A stream that ends when the person loses the run (taken off its project, removed): checked
        every few seconds while it streams, not only when it opened."""
        import time

        checked = time.monotonic()
        async for chunk in source:
            if time.monotonic() - checked > every:
                if not await relay.sees_run(run, person) or (relay.directory is not None and not relay.directory.exists(person)):
                    return
                checked = time.monotonic()
            yield chunk

    async def body_of(req: Request) -> dict:
        try:
            b = await req.json()
        except ValueError:
            return {}
        return b if isinstance(b, dict) else {}

    def after_of(req: Request) -> int:
        raw = req.headers.get("last-event-id") or req.query_params.get("after") or "0"
        try:
            return max(0, int(raw))
        except ValueError:
            return 0

    def sse(source, kind_of):
        """Server-Sent Events from an async iterator of models with a `seq`, with keepalive comments."""
        async def gen():
            it = source.__aiter__()
            nxt = asyncio.ensure_future(it.__anext__())
            try:
                while True:
                    done, _ = await asyncio.wait({nxt}, timeout=KEEPALIVE)
                    if not done:
                        yield ": keepalive\n\n"
                        continue
                    try:
                        e = nxt.result()
                    except StopAsyncIteration:  # the source ended (e.g. access was taken away): close cleanly
                        return
                    nxt = asyncio.ensure_future(it.__anext__())
                    payload = json.dumps(e.model_dump(), ensure_ascii=False)
                    yield f"id: {e.seq}\nevent: {kind_of(e)}\ndata: {payload}\n\n"
            finally:
                nxt.cancel()

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"cache-control": "no-cache", "x-accel-buffering": "no"})

    async def events_stream(req: Request) -> Response:
        after, run = after_of(req), req.query_params.get("run") or None
        try:
            relay.events(after, run, limit=1)  # check the run id before the stream starts
        except ValueError as e:
            return err(str(e))
        person = who()
        if run and not await relay.sees_run(run, person):
            return err("No such run.", 404)
        return sse(visible_only(relay.follow(after, run), person), lambda e: e.kind)

    async def output_stream(req: Request) -> Response:
        q = req.query_params
        run, step = q.get("run") or "", q.get("step") or None
        try:
            relay.output(run, step, limit=1)  # check the run id before the stream starts
        except ValueError as e:
            return err(str(e))
        person = who()
        if not await relay.sees_run(run, person):
            return err("No such run.", 404)
        return sse(still_allowed(relay.follow_output(run, step, after_of(req)), run, person), lambda _c: "output")

    async def events_json(req: Request) -> Response:
        try:
            limit = min(2000, int(req.query_params.get("limit", "500")))
            evs = await asyncio.to_thread(relay.events, after_of(req), req.query_params.get("run") or None, limit)
        except ValueError as e:
            return err(str(e))
        person = who()
        return JSONResponse([e.model_dump() for e in evs if await relay.sees_run(e.run_id, person)])

    async def runs(req: Request) -> Response:
        if req.method == "POST":
            b = await body_of(req)
            try:
                via = via_of(req)
                run_id = await relay.start(str(b.get("flow") or ""), (str(b.get("project") or "") or None),
                                           dict(b.get("inputs") or {}), str(b.get("message") or ""),
                                           via=via, account=acting_user(default_account), source="console" if via == "web" else via,
                                           labels=labels_of(b))
            except NotAllowed as e:  # not one of their projects
                return err(str(e), 403)
            except (ValueError, FileNotFoundError) as e:
                return err(str(e))
            return JSONResponse({"run_id": run_id})
        q = req.query_params
        person = who()
        limit = min(500, int(q.get("limit", "60")))
        rows = await relay.runs(limit=500 if relay.directory is not None else limit, label=q.get("label") or q.get("q"))
        return JSONResponse([r for r in rows if relay.sees_project(person, r.get("project"))][:limit])  # filter, then cut

    async def command(req: Request) -> Response:
        rid, cmd = req.path_params["rid"], req.path_params["cmd"]
        b = await body_of(req)
        step, text = str(b.get("step") or ""), str(b.get("text") or "")
        try:
            via = via_of(req)
        except ValueError as e:
            return err(str(e))
        if via != "web" and cmd in HUMAN_ONLY:
            return err(f"Only a person can do {cmd}, in the console or in Slack; {via} cannot", 403)
        if acting_kind() == "token" and cmd in HUMAN_ONLY:  # a program holding a token, maybe an agent
            return err(f"A personal token cannot {cmd}: sign in to the console, or use Slack", 403)
        who = {"via": via, "account": acting_user(default_account)}
        try:
            if cmd == "reply":
                await relay.reply(rid, step, text, **who)
            elif cmd == "approve":
                await relay.approve(rid, step, **who)
            elif cmd == "reject":
                await relay.reject(rid, step, **who)
            elif cmd == "changes":
                await relay.request_changes(rid, step, text, **who)
            elif cmd == "cancel":
                await relay.cancel(rid, **who)
            elif cmd == "resume":
                steps = [str(s) for s in b.get("steps") or []]
                return JSONResponse({"ok": True, "reset": await relay.resume(rid, steps or None, **who)})
            else:
                return err(f"unknown command {cmd!r}", 404)
        except NotAllowed as e:  # not one of their projects, or a run that names its deciders
            return err(str(e), 403)
        except (ValueError, RuntimeError) as e:
            return err(str(e))
        return JSONResponse({"ok": True})

    async def files(req: Request) -> Response:
        try:
            return JSONResponse(await relay.list_files(req.path_params["rid"], req.query_params.get("dir", "docs")))
        except (ValueError, RuntimeError) as e:
            return err(str(e))

    async def file(req: Request) -> Response:
        path = req.query_params.get("path", "")
        try:
            text = await relay.read_file(req.path_params["rid"], path)
        except (ValueError, RuntimeError) as e:
            return err(str(e))
        if text is None:
            return err(f"No such file: {path}.", 404)
        return JSONResponse({"path": path, "text": text})

    async def step(req: Request) -> Response:
        try:
            return JSONResponse(await relay.step_files(req.path_params["rid"], req.path_params["iid"]))
        except (ValueError, RuntimeError) as e:
            return err(str(e))

    async def changes(req: Request) -> Response:
        base = req.query_params.get("base", "")
        if not base:
            return err("base is required (the project's base branch)")
        try:
            return JSONResponse(await relay.changes(req.path_params["rid"], base))
        except (ValueError, RuntimeError) as e:
            return err(str(e))

    app = Starlette(routes=[
        Route("/events", events_stream),
        Route("/events.json", events_json),
        Route("/output", output_stream),
        Route("/runs", runs, methods=["GET", "POST"]),
        Route("/runs/{rid}/files", files),
        Route("/runs/{rid}/file", file),
        Route("/runs/{rid}/steps/{iid}", step),
        Route("/runs/{rid}/changes", changes),
        Route("/runs/{rid}/{cmd}", command, methods=["POST"]),
    ])
    hosts = allowed_hosts(port)

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            if headers.get("host", "") not in hosts:
                return await PlainTextResponse("bad host", 403)(scope, receive, send)
            if scope.get("method", "GET") not in ("GET", "HEAD") and headers.get("x-myorch-ui") != "1":
                return await PlainTextResponse("missing X-Myorch-UI header", 403)(scope, receive, send)
            # A run's routes (/runs/<id>/...): only for someone who sees the run (channels/people.py).
            path = scope.get("path", "")
            root = scope.get("root_path", "")
            m = RUN_PATH.match(path[len(root):] if root and path.startswith(root) else path)  # already decoded
            if m:
                try:
                    seen = await relay.sees_run(m.group(1), who())
                except ValueError:  # not a run id at all
                    seen = False
                if not seen:
                    return await JSONResponse({"error": "No such run."}, status_code=404)(scope, receive, send)
        return await app(scope, receive, send)

    return guarded
