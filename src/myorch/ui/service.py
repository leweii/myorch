"""The console's view of runs, and what the user does there — all through the channel relay.

The console is the web adapter of the channel layer (docs/notes/2026-11-02-channel-layer.md):
- reads: the relay's events (a run is folded from them, ui/runview.py) and content (files, diff,
  logs, the run's flow snapshot); the engine's status of each run comes with relay.runs();
- writes: the relay's commands, made by the local user (`via: web`).
Runs started before the event-detail patch have only lifecycle events. For those, and only during
the migration, the console still reads the engine's state (Temporal query) — see `_engine_view`.

The console has no agent of its own: a run's conversation is the run. The user's first message is
the request (saved verbatim in the run's workspace by the relay); later messages go verbatim to the
step that is waiting for them. Approval and rejection notes, which the engine does not keep, are
kept in myorch-data/ui/runs/<run>.jsonl.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from myorch.attachments import (ATTACH_DIR, ATTACH_MARK, ATTACH_PATH, MAX_ATTACH, MAX_ATTACH_BYTES, attach_block,  # noqa: F401
                               check_images, derived_files, new_path, sniff_file, sniff_image)
from myorch.channels.auth import acting_user
from myorch.core import ra
from myorch.core.flow import role_of
from myorch.core.inputs import role_view

from myorch.core.flow import Flow, Loop, load_flow
from myorch.core.run import RunState
from myorch.engines.temporal.client import ReadUnavailable
from myorch.storage.base import run_dir, step_dir
from myorch.storage.events import LoggedEvent
from myorch.ui import runview

WAITING = ("waiting_input", "waiting_approval")
MAX_FILE_CHARS = 200_000
VIA = "web"  # the channel name of the console (channels.yaml identities)
SEARCH_LIMIT = 500  # a search in the run list returns at most this many runs (before the project filter)
SCHEDULE_RUNS = 10  # runs listed per schedule (of the recent runs the console reads)

RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def check_run_id(run_id: str) -> str:
    if not RUN_ID.match(run_id or ""):
        raise ValueError(f"invalid run id: {run_id!r}")
    return run_id


def _safe_rel(path: str) -> str:
    """A path inside a run's workspace: relative, no `..`."""
    p = path.strip().lstrip("/")
    if not p or any(part in ("..", "") for part in p.split("/")):
        raise ValueError(f"invalid path: {path!r}")
    return p


REQUEST_FILE = "docs/external/request.md"

# Images the console shows from a run's workspace (ticket screenshots, attachments). No SVG: it can
# carry script, and these files come from untrusted sources.
IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
MAX_IMAGE_BYTES = 10_000_000


def image_type(path: str) -> str | None:
    """The media type of an image path the console shows, or None."""
    name = path.rsplit("/", 1)[-1].lower()
    return IMAGE_TYPES.get(name.rsplit(".", 1)[-1]) if "." in name else None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Service:
    def __init__(self, relay, config: Path, kb_root: Path, user: str, log_dir: Path | None = None, directory=None) -> None:
        self.relay = relay
        self.directory = directory  # channels/people.py: who sees which project; None: everyone sees all
        self.config = config
        self.kb_root = kb_root
        self.default_user = user  # without login (channels/auth.py) every request acts as this person
        self.log_dir = log_dir
        self._requests: dict[str, str | None] = {}  # run id -> request.md text (it never changes)
        self._event_locks = [asyncio.Lock() for _ in range(64)]
        self._events: dict[str, list[LoggedEvent]] = {}  # run id -> its events so far (appended by seq)
        self._snapshots: dict[str, tuple[Flow, list[dict[str, Any]]]] = {}
        self._runs: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._records: tuple[float, dict[str, Any]] = (0.0, {})
        self._cursor_key = secrets.token_bytes(32)
        self.volume_error: str | None = None  # set while the artifact volume cannot be read
        self._detail_slots = asyncio.Semaphore(4)
        self._details: dict[str, asyncio.Task] = {}
        self._engine_lock = asyncio.Lock()
        self._catalog: dict[str, tuple[float, list[dict[str, Any]]]] = {}  # project -> knowledge catalog

    @property
    def user(self) -> str:
        """Who the current request acts as: the signed-in person (channels/auth.py), else the host's user."""
        return acting_user(self.default_user)

    def sees(self, project: str | None) -> bool:
        """Whether the person of this request sees the project's runs (no project: admins only)."""
        return self.directory is None or self.directory.visible(self.user, project or None)

    def is_admin(self) -> bool:
        return self.directory is None or self.directory.is_admin(self.user)

    def visible_projects(self) -> set[str] | None:
        """The projects this request's person sees; None: all."""
        return None if self.directory is None else self.directory.visible_projects(self.user)

    def visible_knowledge(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Knowledge sources a person may know of: global ones (unless limited to others' projects), their
        projects' templates' and their projects' own; lists of projects trimmed to theirs."""
        seen = self.visible_projects()
        if seen is None:
            return rows
        from myorch import project as projects

        templates = set()
        for p in seen:
            try:
                templates.add(projects.load_project(self.kb_root, p).extends or "")
            except Exception:  # a broken pack
                continue
        out = []
        for r in rows:
            if r.get("project") and r["project"] not in seen:
                continue
            if r.get("projects") and not set(r["projects"]) & seen:
                continue
            if r.get("level") == "template" and not any(t and f"_templates/{t}/" in str(r.get("file") or "") for t in templates):
                continue
            out.append({**r, **({"projects": [p for p in r["projects"] if p in seen]} if r.get("projects") else {}),
                        "default_in": [p for p in r.get("default_in") or [] if p in seen]})
        return out

    @staticmethod
    def deciders(view: dict[str, Any]) -> set[str] | None:
        """Who may act on a run (RunState.deciders), as its run_started recorded. None: anyone (a run
        started before the rule, or without a known initiator), as the engine treats it."""
        d = (view.get("mandate") or {}).get("deciders")
        return set(d) if isinstance(d, list) else None

    def my_names(self) -> set[str]:
        """The names runs record this person by: theirs, and a former one (an older run records that)."""
        former = (self.relay.cfg.identities.get(self.user) or {}).get("former", "") if hasattr(self.relay, "cfg") else ""
        return {n for n in (self.user, former) if n}

    def can_act(self, view: dict[str, Any]) -> bool:
        d = self.deciders(view)
        return d is None or bool(self.my_names() & d)

    # ---- reading through the relay ------------------------------------------------------

    async def events(self, run_id: str) -> list[LoggedEvent]:
        """The run's events, read incrementally: only those after the last seq seen are fetched."""
        async with self._event_locks[hash(run_id) % len(self._event_locks)]:
            return await self._read_events(check_run_id(run_id))

    async def _read_events(self, run_id: str) -> list[LoggedEvent]:
        have = self._events.pop(run_id, [])
        while True:
            batch = await asyncio.to_thread(self.relay.events, have[-1].seq if have else 0, run_id, 2000)
            have += batch
            if len(batch) < 2000:
                self._events[run_id] = have
                if len(self._events) > 256:
                    self._events.pop(next(iter(self._events)))
                return have.copy()

    async def _snapshot(self, run_id: str) -> tuple[Flow, list[dict[str, Any]]]:
        """Read the immutable flow, mandate and original request in one volume helper."""
        if run_id not in self._snapshots:
            text, mandate, request = await self.relay.read_texts(
                run_id, [runview.FLOW_FILE, ".myorch/mandate.json", REQUEST_FILE])
            if not text:
                raise ReadUnavailable("The run's flow snapshot is unavailable. Please retry shortly.")
            flow = await asyncio.to_thread(load_flow, text)
            try:
                knowledge = list((json.loads(mandate) if mandate else {}).get("knowledge") or [])
            except json.JSONDecodeError:
                logging.getLogger(__name__).warning("Ignoring unreadable mandate metadata for %s", run_id)
                knowledge = []
            self._requests[run_id] = request
            self._snapshots[run_id] = flow, knowledge
        return self._snapshots[run_id]

    async def engine_runs(self, max_age: float = 2.0) -> list[dict[str, Any]]:
        """relay.runs(): run_started data with the engine's status of each run (briefly cached)."""
        async with self._engine_lock:
            at, cached = self._runs
            if time.monotonic() - at > max_age:
                cached = await self.relay.runs(500 if self.directory is not None else 200, include_active=True)
                self._runs = (time.monotonic(), cached)
            return cached

    async def _legacy_records(self, ids: list[str]) -> dict[str, Any]:
        """Mandates of runs whose run_started does not say who started them (before the event-detail
        patch), read from the volume. Migration only; cached for a minute."""
        from myorch.cli import _run_records

        at, cached = self._records
        if time.monotonic() - at > 60:
            self._records = (time.monotonic(), {})
            cached = self._records[1]
        missing = [check_run_id(rid) for rid in ids if rid not in cached]
        if missing:
            try:
                records = await _run_records(self.relay.client, self.relay.store, missing)
                cached.update(dict.fromkeys(missing))
                cached.update({r.run_id: r for r in records})
                self.volume_error = None
            except RuntimeError as e:  # Docker is down
                self.volume_error = str(e).splitlines()[0][:300]
        return cached

    # ---- runs ---------------------------------------------------------------------------

    async def run_page(self, *, limit: int = 20, cursor: str = "", project: str | None = None,
                       label: str | None = None, mine: bool = False, scope: str = "all", alerts=(),
                       choices: bool = False) -> dict[str, Any]:
        if not 1 <= limit <= 100 or scope not in ("running", "all"):
            raise ValueError("Expected limit 1-100 and scope running or all.")
        running = scope == "running"
        binding = json.dumps([self.user, project, label, mine, scope, limit, choices]).encode()

        def sign(raw: bytes) -> bytes:
            return hmac.digest(self._cursor_key, binding + raw, "sha256")

        start = None
        if cursor:
            try:
                buf = base64.b64decode(cursor, altchars=b"-_", validate=True)
                raw = buf[32:]
                if not hmac.compare_digest(sign(raw), buf[:32]):
                    raise ValueError
                start = int(raw[1:]) if raw.startswith(b"L") else raw[1:]
            except ValueError:
                raise ValueError("Invalid or expired run cursor.") from None

        rows, boundary = [], None
        size = limit
        while True:
            batch, positions, after = await self.relay.run_batch(start, size, running, label)
            hits = await self._rows(batch, project, limit + 1 - len(rows), mine)
            rows.extend(hits)
            if len(rows) > limit:
                if boundary is None:
                    rid = rows[limit - 1]["run_id"]
                    boundary = await self.relay.run_boundary(start, positions[rid], running, rid)
                rows.pop()
                break
            if after is None:
                boundary = None
                break
            if len(rows) == limit and boundary is None:
                boundary = after
            start = after
            size = 100 if len(hits) < size else max(1, limit - len(rows))

        next_cursor = None
        if boundary is not None:
            raw = b"L" + str(boundary).encode() if isinstance(boundary, int) else b"T" + boundary
            next_cursor = base64.urlsafe_b64encode(sign(raw) + raw).decode()

        if choices:
            return {"runs": rows, "next_cursor": next_cursor}
        active = {r["run_id"] for r in rows if r["status"] == "RUNNING"}
        pending = await self.relay.waiting_events({a["run_id"] for a in alerts}, active)
        live, inbox, progress = {}, [], {}
        for rid, evs in pending.items():
            activity = runview.activity(evs)
            d = activity["mandate"]
            if not self.sees(d.get("project")) or (project and project != d.get("project")):
                continue
            progress[rid] = activity["progress"]
            live[rid] = {"run_id": rid, "project": d.get("project"), "flow": d.get("flow")}
            if self.can_act(activity):
                inbox.extend({**w, **live[rid]} for w in activity["waiting"])
        for r in rows:
            r.pop("inputs", None)
            if r["run_id"] in progress:
                r["progress"] = progress[r["run_id"]]
        return {"runs": rows, "next_cursor": next_cursor, "inbox": inbox, "volume_error": self.volume_error,
                "_live": live}

    async def runs(self, limit: int = 40, project: str | None = None, label: str | None = None,
                   mine: bool = False) -> dict[str, Any]:
        """Recent runs, plus everything that waits for the user across running runs.
        `label`: a search (relay.runs): every run with that label or whose id contains it, not only recent
        ones. `mine`: only the runs this person started. The inbox covers all active runs: neither
        hides what waits for the user."""
        engine = await self.engine_runs()
        recent = await self._rows(engine, project, limit)
        if label:
            rows = await self._rows(await self.relay.runs(SEARCH_LIMIT, label=label), project, limit, mine)
        else:
            rows = await self._rows(engine, project, limit, mine) if mine else recent
        active = [r for r in engine if r["status"] == "RUNNING"]
        pending = {r["run_id"] for r in await self._rows(active, project, len(active))}
        running = sorted(pending | {r["run_id"] for r in rows if r["status"] == "RUNNING"})
        events = await self.relay.activity_events(running) if running else {}
        inbox, prog = [], {}
        for rid, evs in events.items():
            v = runview.activity(evs)
            prog[rid] = v["progress"]
            # Only what this person may act on waits on them (the run page shows the same).
            if rid in pending and self.can_act(v):
                inbox += [{**w, "run_id": rid, "project": v["mandate"].get("project"),
                           "flow": v["mandate"].get("flow")} for w in v["waiting"]]
        return {"runs": [{**r, **({"progress": prog[r["run_id"]]} if r["run_id"] in prog else {})} for r in rows],
                "inbox": inbox, "volume_error": self.volume_error}

    async def _rows(self, rows: list[dict[str, Any]], project: str | None, limit: int,
                    mine: bool = False) -> list[dict[str, Any]]:
        """relay.runs() rows for the run list: the Mandate fills in what an old run_started lacks; the project
        and the started-by-me filters; flow and role always set."""
        if any(not r.get("initiator") for r in rows):
            legacy = await self._legacy_records([r["run_id"] for r in rows if not r.get("initiator")])
            for r in rows:
                rec = legacy.get(r["run_id"])
                if rec is not None:
                    for k in ("flow", "project", "initiator", "requested_at", "source", "pr_url"):
                        if not r.get(k):
                            r[k] = getattr(rec, k)
        names = self.my_names() if mine else set()
        rows = [{**r, "flow": r.get("flow") or r["run_id"].rsplit("-", 1)[0]} for r in rows
                if (not project or r.get("project") == project) and self.sees(r.get("project"))
                and (not mine or r.get("initiator") in names)][:limit]  # filter, then cut
        reviews = [r for r in rows if r["flow"] == ra.FLOW]
        if reviews:
            phases = await asyncio.to_thread(self.relay.events_log.ra_phases, [r["run_id"] for r in reviews])
            for row in reviews:
                row["ra_phase"] = phases.get(row["run_id"], "legacy")
        return [{**r, "role": role_of(r["flow"], r.get("role"))} for r in rows]

    async def run_labels(self, run_id: str) -> list[str]:
        """The run's labels: from the run list when it is there, else read for this run alone."""
        row = next((r for r in self._runs[1] if r["run_id"] == run_id), None)
        if row is not None and "labels" in row:
            return list(row["labels"])
        try:
            return await asyncio.to_thread(self.relay.run_labels, run_id)
        except (RuntimeError, ValueError):
            return []

    async def run_detail(self, run_id: str) -> dict[str, Any] | None:
        """Share only the run state; the route adds each viewer's permissions and conversation."""
        check_run_id(run_id)
        task = self._details.get(run_id)
        if task is None:
            task = asyncio.create_task(self._read_detail(run_id))
            self._details[run_id] = task
            task.add_done_callback(lambda _: self._details.pop(run_id, None))
        view = await asyncio.shield(task)
        return view.copy() if view is not None else None

    async def _read_detail(self, run_id: str) -> dict[str, Any] | None:
        async with self._detail_slots:
            evs = await self.events(run_id)
            if not any(e.kind == "run_started" for e in evs):
                # A queued workflow cannot answer a consistent query until its first workflow task.
                status = await self.relay.run_status(run_id)
                if status == "RUNNING":
                    raise ReadUnavailable("Waiting for the first run events. Please retry shortly.")
                if status:
                    raise ReadUnavailable("This run has no recorded start event. Its details are unavailable.")
                return None
            if not runview.has_detail(evs):
                return await self._engine_view(run_id)
            lifecycle = next((e.kind for e in reversed(evs) if e.kind in ("run_finished", "run_resumed")), None)
            try:
                if lifecycle == "run_finished":
                    status = None
                    f, knowledge = await self._snapshot(run_id)
                else:
                    (f, knowledge), status = await asyncio.gather(self._snapshot(run_id), self.relay.run_status(run_id))
            except ReadUnavailable:
                raise
            except (RuntimeError, ValueError) as e:
                raise ReadUnavailable("Cannot read this run's snapshot. Please retry shortly.") from e
            return {"run_id": run_id, **runview.fold(f, evs, status), "knowledge": knowledge}

    async def ra_detail(self, run_id: str, view: dict) -> dict:
        from myorch.engines.temporal import client as tc
        from temporalio.exceptions import TemporalError
        from temporalio.service import RPCError

        if view["status"] != "running":
            events = await self.events(run_id)
            end = next((e for e in reversed(events) if e.kind in ("run_finished", "run_resumed")), None)
            if end and end.kind == "run_finished" and "ra" in end.data:
                return {**end.data["ra"]}
        if not any(t["id"] == ra.GATE for t in view["tree"]):
            return {"phase": "legacy"}
        try:
            state = await asyncio.wait_for(tc.get_status(self.relay.client, check_run_id(run_id)), timeout=3)
        except (TemporalError, RPCError, TimeoutError):
            return {"phase": "unavailable"}
        if not state or state.run_id != run_id or state.flow.flow != ra.FLOW:
            return {"phase": "unavailable"}
        return ra.detail(state)

    # ---- migration: runs without detail events --------------------------------------------

    async def _engine_view(self, run_id: str) -> dict[str, Any] | None:
        """The engine's state of a run started before the event-detail patch. Remove once those runs
        are gone (docs/notes/2026-11-02-channel-layer.md, Migration)."""
        from myorch.engines.temporal import client as tc

        st = await tc.query_detail(self.relay.client, run_id)
        return self.describe(st) if st is not None else None

    @staticmethod
    def _waiting(st: RunState) -> list[dict[str, Any]]:
        out = []
        for inst in st.instances.values():
            if inst.status == "waiting_input" and inst.question:
                out.append({"step": inst.id, "kind": "question", "text": inst.question.question, "options": inst.question.options})
            elif inst.status == "waiting_approval":
                missing = st.approval_missing(inst.id, set(inst.approvals))
                out.append({"step": inst.id, "kind": "approval", "text": missing or f"{inst.approvals_needed} approval(s) needed",
                            "approvals": inst.approvals})
        for lp in st.loops.values():
            if lp.status == "waiting_input" and lp.question:
                out.append({"step": lp.id, "kind": "loop", "text": lp.question.question, "options": lp.question.options})
        return out

    def describe(self, st: RunState) -> dict[str, Any]:
        """The engine's state in the shape of runview.fold()."""

        def inst_view(inst) -> dict[str, Any]:
            m, r = inst.manifest, inst.result
            return {
                "id": inst.id, "step": inst.step_id, "status": inst.status, "round": inst.round,
                "replica": inst.replica, "attempts": inst.attempts, "turns": inst.turns,
                "model": r.model if r else None, "exit_code": r.exit_code if r else None,
                "summary": m.summary if m else "", "outputs": m.outputs if m else {},
                "files": [f.model_dump() for f in m.files] if m else [], "notes": m.notes if m else "",
                "manifest_status": m.status if m else None,
                "question": inst.question.model_dump() if inst.question else None,
                "approvals_needed": inst.approvals_needed, "approvals": inst.approvals,
                "error": inst.error or (r.error if r and r.error else None),
            }

        tree = []
        for item in st.flow.steps:
            if isinstance(item, Loop):
                lp = st.loops[item.id]
                rounds: dict[int, list] = {}
                for inst in st.instances.values():
                    if inst.loop_id == item.id:
                        rounds.setdefault(inst.round, []).append(inst_view(inst))
                tree.append({"kind": "loop", "id": item.id, "status": lp.status, "round": lp.round,
                             "max_rounds": lp.max_rounds, "until": item.until, "error": lp.error,
                             "needs": item.needs, "when": getattr(item, "when", None),
                             "question": lp.question.model_dump() if lp.question else None,
                             "steps": [{"id": s.id, **runview.step_meta(s)} for s in item.steps],
                             "stages": stages([(s.id, s.needs) for s in item.steps]),
                             "rounds": [{"round": k, "instances": v} for k, v in sorted(rounds.items())]})
            else:
                insts = [inst_view(i) for i in st.instances.values() if i.step_id == item.id and not i.loop_id]
                tree.append({"kind": "step", "id": item.id, "instances": insts, **runview.step_meta(item)})
        top = stages([(t["id"], t["needs"]) for t in tree])
        for t in tree:
            t["stage"] = top[t["id"]]
        m = st.mandate
        return {
            "run_id": st.run_id, "flow": st.flow.flow, "status": st.status, "inputs": st.inputs,
            "project": (st.project or {}).get("name"), "mandate": m.model_dump() if m else None,
            "tree": tree, "waiting": self._waiting(st) if st.status == "running" else [], "said": None,
            "base": (st.project or {}).get("base"), "source": "engine",
            "knowledge": [k.model_dump() for k in (m.knowledge if m else [])],
            "follow_ups": [{"status": f.status, "flow": f.flow, "next_run": f.run_id, "reason": f.reason, "depth": f.depth}
                           for f in st.follow_ups],
        }

    # ---- schedules ----------------------------------------------------------------------

    async def schedules(self) -> list[dict[str, Any]]:
        """Temporal schedules made with `myorch schedule add` (engines/temporal/schedules.py), each with the
        runs it started: run_started carries source schedule:<name>."""
        from myorch.engines.temporal import schedules as sch

        rows = await sch.list_schedules(self.relay.client)
        if not rows:
            return rows
        started: dict[str, list[dict[str, Any]]] = {}
        for r in await self.engine_runs():  # newest first
            src = r.get("source") or ""
            if src.startswith("schedule:"):
                started.setdefault(src.removeprefix("schedule:"), []).append(
                    {k: r.get(k) for k in ("run_id", "status", "requested_at", "pr_url")})
        return [{**s, "runs": started.get(s["name"], [])[:SCHEDULE_RUNS]} for s in rows]

    async def schedule_action(self, name: str, op: str) -> None:
        """pause | resume | trigger. Creating and deleting stay on the command line (myorch schedule)."""
        from myorch.engines.temporal import schedules as sch

        if op in ("pause", "resume"):
            await sch.pause(self.relay.client, name, op == "pause")
        elif op == "trigger":
            await sch.trigger(self.relay.client, name)
        else:
            raise ValueError(f"unknown schedule action {op!r}")

    # ---- knowledge ----------------------------------------------------------------------

    async def knowledge_catalog(self, project: str | None) -> list[dict[str, Any]]:
        """Registered sources (for a project: the ones it may use), briefly cached: each one
        costs a look at the volume."""
        from myorch import knowledge as kb

        key = project or ""
        at, rows = self._catalog.get(key, (0.0, []))
        if time.monotonic() - at > 20:
            rows = await asyncio.to_thread(kb.catalog, self.relay.store, self.kb_root, project)
            self._catalog[key] = (time.monotonic(), rows)
        return self.visible_knowledge(rows)

    async def knowledge_all(self) -> list[dict[str, Any]]:
        """Every registered source, shared and per project, for the Flows sheet. A project-level row
        carries `project` (where it is registered, so it can be edited there)."""
        from myorch import knowledge as kb
        from myorch import project as projects

        def rows() -> list[dict[str, Any]]:
            out = kb.catalog(self.relay.store, self.kb_root, None)
            seen = {r["file"] for r in out}
            for p in projects.list_projects(self.kb_root):
                try:
                    for r in kb.catalog(self.relay.store, self.kb_root, p):
                        if r["file"] not in seen:
                            seen.add(r["file"])
                            out.append({**r, "project": p if r["level"] == "project" else None})
                except Exception:  # a broken pack is reported by the project list
                    continue
            return out
        # Shared sources are for everyone; a project's own only for those who see the project.
        return self.visible_knowledge(await asyncio.to_thread(rows))

    async def knowledge_edit(self, op: str, name: str, project: str | None, data: dict[str, Any] | None = None,
                             replace: bool = False) -> dict[str, Any]:
        """Register, check or remove a knowledge source (myorch/knowledge.py); the registry is a git
        repository, so every change is a commit."""
        from myorch import knowledge as kb

        if op == "check":
            return await asyncio.to_thread(kb.check, self.kb_root, name, project, data or {})
        self._catalog.clear()
        if op == "register":
            return await asyncio.to_thread(kb.register, self.kb_root, name, project, data or {}, self.user, replace)
        if op == "remove":
            return await asyncio.to_thread(kb.unregister, self.kb_root, name, project, self.user)
        raise ValueError(f"unknown operation {op!r}")

    async def step_knowledge_use(self, run_id: str, instance: str) -> dict[str, Any]:
        """What the step did with the run's knowledge, from the agent's session record
        (.claude/<instance>/projects/**/*.jsonl): MCP queries with their answers, and the files it
        read under /sandbox/workspace/knowledge/."""
        check_run_id(run_id)
        check_run_id(instance)
        base = f".claude/{instance}"
        try:
            files = [f for f in await self.relay.list_files(run_id, base, 6) if f.endswith(".jsonl")]
        except (RuntimeError, ValueError):
            files = []
        calls: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for rel in sorted(files):
            text = await self.relay.read_file(run_id, f"{base}/{rel}") or ""
            for line in text.splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                content = ((rec.get("message") or {}).get("content")) if isinstance(rec, dict) else None
                if not isinstance(content, list):
                    continue
                for c in content:
                    if not isinstance(c, dict):
                        continue
                    if c.get("type") == "tool_use":
                        name, inp = str(c.get("name") or ""), c.get("input") or {}
                        target = next((str(inp.get(k)) for k in ("file_path", "path", "pattern") if inp.get(k)), "")
                        if name.startswith("mcp__") or "/sandbox/workspace/knowledge/" in json.dumps(inp, ensure_ascii=False):
                            calls[c.get("id") or f"{len(order)}"] = {"tool": name, "input": inp, "target": target,
                                                                     "at": rec.get("timestamp"), "result": ""}
                            order.append(c.get("id") or f"{len(order) - 1}")
                    elif c.get("type") == "tool_result" and c.get("tool_use_id") in calls:
                        res = c.get("content")
                        if isinstance(res, list):
                            res = "\n".join(str(x.get("text", "")) for x in res if isinstance(x, dict))
                        calls[c["tool_use_id"]]["result"] = str(res or "")[:6000]
        items = [calls[i] for i in order if i in calls]
        return {"queries": [i for i in items if i["tool"].startswith("mcp__")],
                "reads": [i for i in items if not i["tool"].startswith("mcp__")], "transcripts": len(files)}

    # ---- content ------------------------------------------------------------------------

    async def read_file(self, run_id: str, path: str) -> str | None:
        text = await self.relay.read_file(run_id, _safe_rel(path))
        if text is not None and len(text) > MAX_FILE_CHARS:
            text = text[:MAX_FILE_CHARS] + f"\n\n[truncated: the file has more than {MAX_FILE_CHARS} characters]"
        return text

    async def read_image(self, run_id: str, path: str) -> tuple[bytes, str] | None:
        """An image file of the run as (bytes, media type); None when there is no such file."""
        kind = image_type(path)
        if not kind:
            raise ValueError(f"Only images can be previewed ({', '.join(IMAGE_TYPES)}): {path}")
        data = await self.relay.read_bytes(run_id, _safe_rel(path), MAX_IMAGE_BYTES)
        if data is not None and len(data) > MAX_IMAGE_BYTES:
            raise ValueError(f"The image is larger than {MAX_IMAGE_BYTES // 1_000_000} MB and cannot be previewed: {path}")
        return None if data is None else (data, kind)

    async def read_attachment(self, run_id: str, path: str) -> bytes | None:
        """A file attached to a message (docs/attachments/), for download."""
        if not ATTACH_PATH.fullmatch(path):
            raise ValueError(f"Not an attachment: {path}")
        return await self.relay.read_bytes(check_run_id(run_id), path, MAX_ATTACH_BYTES)

    async def list_files(self, run_id: str, sub: str = "docs", depth: int = 4) -> list[str]:
        files = await self.relay.list_files(run_id, _safe_rel(sub), depth)
        return [f"{sub}/{f}".replace("//", "/") for f in files]

    async def step_files(self, run_id: str, instance: str) -> dict[str, Any]:
        f = await self.relay.step_files(check_run_id(run_id), check_run_id(instance))
        rel = step_dir(run_id, instance).removeprefix(run_dir(run_id) + "/")
        return {"out_dir": f"{rel}/out", "outputs": f.get("files") or [], "log": f.get("log") or ""}

    async def _base(self, run_id: str, view: dict[str, Any] | None = None) -> str:
        """The branch the run's change is compared against: its project's base."""
        view = view or await self.run_detail(run_id)
        if view and view.get("base"):
            return view["base"]
        name = (view or {}).get("project")
        if name:
            from myorch import project as projects

            try:
                return projects.load_project(self.kb_root, name).base or "main"
            except Exception:  # pack gone or broken: compare against main
                pass
        return "main"

    @staticmethod
    def _start(view: dict[str, Any] | None) -> str:
        """The commit a run that started from another branch (from_branch) began at; "" for other runs."""
        for t in (view or {}).get("tree") or []:
            if t.get("kind") == "step" and t.get("id") == "checkout-branch":
                for i in t.get("instances") or []:
                    start = str((i.get("outputs") or {}).get("start") or "")
                    if re.fullmatch(r"[0-9a-f]{40}", start):
                        return start
        return ""

    async def changes(self, run_id: str, against: str | None = None) -> dict[str, Any]:
        """What the run changed and what review concluded. The diff is against the project's base; for a run
        started from another branch (from_branch) the default is the commit it started from, so the branch's
        earlier commits do not drown the run's own. against="base" gives the whole pull request."""
        check_run_id(run_id)
        view = await self.run_detail(run_id)
        base = await self._base(run_id, view)
        start = self._start(view)
        mode = "start" if start and against != "base" else "base"
        bundle = await self.relay.changes(run_id, start if mode == "start" else base)
        raw = bundle.get("git/diff", "")
        stat, _, diff = raw.partition("\ndiff --git ")
        diff = ("diff --git " + diff) if diff else ""
        files = []
        for chunk in re.split(r"(?m)^diff --git ", diff)[1:]:
            head = chunk.splitlines()[0] if chunk else ""
            m = re.match(r"a/(.+?) b/(.+)$", head)
            path = m.group(2) if m else head
            added = sum(1 for ln in chunk.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
            removed = sum(1 for ln in chunk.splitlines() if ln.startswith("-") and not ln.startswith("---"))
            files.append({"path": path, "added": added, "removed": removed, "diff": "diff --git " + chunk[:MAX_FILE_CHARS]})
        rounds = sorted((int(m.group(1)), k) for k in bundle
                        if (m := re.fullmatch(r"docs/review/round-(\d+)/verified\.json", k)))
        findings, summary, rnd = [], "", None
        if rounds:
            rnd, key = rounds[-1]
            try:
                findings = json.loads(bundle[key] or "[]")
            except ValueError:
                findings = []
            summary = bundle.get(f"docs/review/round-{rnd}/summary.md", "")
        no_repo = "not a git repository" in raw or "unknown revision" in raw
        return {"base": base, "mode": mode, "has_start": bool(start), "start": start[:12],
                "stat": stat.strip() if not no_repo else "", "files": files if not no_repo else [],
                "log": bundle.get("git/log", "") if not no_repo else "", "no_diff_reason": raw.strip()[:300] if no_repo else "",
                "review_round": rnd, "findings": findings if isinstance(findings, list) else [], "summary": summary,
                "risk": bundle.get("docs/risk.md", "")}

    # ---- catalog: flows and projects (definitions, read in this process) -------------------

    def flows(self) -> list[dict[str, Any]]:
        """Every flow, with its inputs as written and as each project sees them (inputs_for: some
        inputs apply to some projects only, a ticket's prefix comes from the project)."""
        from myorch import project as projects
        from myorch.core.fragment import resolve_inputs

        public: dict[str, dict[str, Any]] = {}
        for name in projects.list_projects(self.kb_root):
            if not self.sees(name):  # others' projects: not their inputs, not even their names
                continue
            try:
                public[name] = projects.load_project(self.kb_root, name).public()
            except Exception:  # noqa: BLE001 - a broken pack is reported by projects()
                continue

        def inputs_for(doc: dict[str, Any]) -> dict[str, Any]:
            res = {}
            for name, pub in public.items():
                try:
                    res[name] = resolve_inputs(doc.get("inputs") or {}, pub)
                except ValueError:
                    continue
            return res

        out = []
        for p in sorted((self.config / "flows").glob("*.yaml")):
            text = p.read_text()
            doc = yaml.safe_load(text) or {}
            comment = []
            for line in text.splitlines():
                if not line.startswith("#"):
                    break
                comment.append(line.lstrip("# ").rstrip())
            role = role_of(str(doc.get("flow", p.stem)), doc.get("role"))
            view = role_view(role, doc)  # label, hint, order, default: the console decides nothing by name
            description = "\n".join(comment).strip()
            out.append({"file": f"flows/{p.name}", "flow": doc.get("flow", p.stem), "role": role,
                        "projects": list(doc.get("projects") or []), "inputs": doc.get("inputs") or {},
                        "inputs_for": inputs_for(doc),
                        "defaults": doc.get("defaults") or {}, "require_one_of": doc.get("require_one_of") or [],
                        "uses_project": "{{project." in text, "description": description,
                        **view, "hint": view["hint"] or description.split("\n")[0]})
        return sorted(out, key=lambda f: (f["order"], f["flow"]))

    def projects(self) -> list[dict[str, Any]]:
        from myorch import project as projects

        try:
            synced: set[str] | None = set(self.relay.store.project_list())
        except RuntimeError:  # Docker is down: sync state unknown
            synced = None
        out = []
        for name in projects.list_projects(self.kb_root):
            if not self.sees(name):  # not one of this person's projects
                continue
            try:
                p = projects.load_project(self.kb_root, name)
            except Exception as e:  # a broken pack should not hide the others
                out.append({"name": name, "error": str(e)})
                continue
            out.append({"name": name, "repo": p.repo, "base": p.base, "extends": p.extends,
                        "required_inputs": p.required_inputs, "synced": (name in synced) if synced is not None else None,
                        "identity": p.identity.account, "image": p.image, "approvers": p.approvers,
                        "knowledge": p.knowledge, "skills": p.skills, "providers": {k: v for k, v in p.providers.items() if v}})
        return out

    def templates(self) -> list[str]:
        from myorch import project as projects

        return projects.list_templates(self.kb_root)

    async def create_project(self, data: dict[str, Any]) -> dict[str, Any]:
        """A new pack from the console's form (project.create_project), committed to myorch-knowledge;
        optionally snapshotted. A sync that fails does not undo the pack: it is reported with it."""
        from myorch import project as projects

        text = lambda k: str(data.get(k) or "").strip() or None  # noqa: E731
        r = await asyncio.to_thread(projects.create_project, self.kb_root, text("repo") or "", text("name"), text("template"),
                                    text("base") or "main", text("account"), commit_by=self.user)
        if data.get("sync"):
            try:
                r["files"], r["version"] = await asyncio.to_thread(projects.snapshot, self.relay.store, self.kb_root, r["name"])
                r["next"] = [x for x in r["next"] if not x.startswith("uv run myorch project sync")]
            except (RuntimeError, ValueError, OSError) as e:
                r["sync_error"] = str(e)
        return r

    # ---- commands, through the relay (only called after the user confirmed) ----------------

    async def start(self, flow: str, project: str | None, inputs: dict[str, Any], message: str = "",
                    knowledge: list[str] | None = None, labels: list[str] | None = None,
                    images: list[bytes] | None = None, files: list[dict] | None = None) -> str:
        """Start a run. Attachments go with the request: they are saved in the new run's workspace before
        its first step, the request names them with their placeholders (attachments.py), and the agents
        open them from there. `files`: [{data, name, label}]; `images`: bytes only (older clients)."""
        items = [{"data": d, "name": "", "label": ""} for d in images or []] + list(files or [])
        if len(items) > MAX_ATTACH:
            raise ValueError(f"Attach at most {MAX_ATTACH} files.")
        saved: dict[str, bytes] = {}
        entries = []
        for it in items:
            path = new_path(sniff_file(it["data"], it.get("name", "")))
            extra = derived_files(path, it["data"])
            saved.update({path: it["data"], **extra})
            entries.append({"path": path, "name": it.get("name", ""), "label": it.get("label", ""), "derived": list(extra)})
        if entries:
            message = (message.strip() or "(Attachments only.)") + attach_block(entries)
        run_id = await self.relay.start(flow, project, inputs, message, via=VIA, account=self.user, source="console",
                                        knowledge=knowledge, labels=labels, attachments=saved)
        self._runs = (0.0, [])
        self.log(run_id, {"kind": "request", "text": message.strip(), "inputs": inputs})
        return run_id

    async def attach(self, run_id: str, data: bytes, name: str = "") -> dict[str, Any]:
        """Save a file the user pasted or dropped into the reply box (and what is made from it, e.g. CSV
        sheets of a workbook); the reply names it afterwards."""
        ext = sniff_file(data, name)
        view = await self.run_detail(check_run_id(run_id))
        if view is None:
            raise ValueError(f"No such run: {run_id}")
        if not self.can_act(view):  # only someone who may reply attaches images to the reply
            from myorch.channels.relay import NotAllowed

            raise NotAllowed(f"{self.user} may not act on this run: only {', '.join(sorted(self.deciders(view) or []))} may.")
        path = new_path(ext)
        extra = derived_files(path, data)
        await self.relay.write_attachments(run_id, {path: data, **extra})
        return {"path": path, "bytes": len(data), "derived": list(extra)}

    async def reply(self, run_id: str, step: str, text: str, files: list | None = None) -> None:
        """Answer a waiting step. `files`: attachments uploaded with attach(), as {path, name, label}
        (label: the placeholder the text uses), or plain paths (older clients)."""
        view = await self.run_detail(check_run_id(run_id))
        w = next((w for w in (view or {}).get("waiting") or [] if w["step"] == step), None)
        files = [{"path": str(f)} if isinstance(f, str) else
                 {"path": str(f.get("path") or ""), "name": str(f.get("name") or "")[:200], "label": str(f.get("label") or "")[:160]}
                 for f in files or []]
        if files:
            paths = [f["path"] for f in files]
            if len(paths) > MAX_ATTACH or len(set(paths)) != len(paths) or not all(ATTACH_PATH.fullmatch(p) for p in paths):
                raise ValueError(f"Attach up to {MAX_ATTACH} files, each one uploaded to this run.")
            if w is not None and w["kind"] != "question":
                raise ValueError("Attachments go with an answer to a question, not with a decision on a loop.")
            have = sorted(f.rsplit("/", 1)[-1] for f in await self.relay.list_files(run_id, ATTACH_DIR, 1))
            missing = [p for p in paths if p.rsplit("/", 1)[-1] not in have]
            if missing:
                raise ValueError(f"These files are not in the run: {', '.join(missing)}")
            for f in files:  # what attach() made from it: <stem>-sheet<n>.csv
                stem = f["path"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
                f["derived"] = sorted((f"{ATTACH_DIR}/{h}" for h in have if re.fullmatch(rf"{stem}-sheet\d+\.csv", h)),
                                      key=lambda p: int(re.search(r"sheet(\d+)", p).group(1)))
            text = (text.strip() or "(Attachments only.)") + attach_block(files)
        await self.relay.reply(run_id, step, text, via=VIA, account=self.user)  # refuses unless the step waits
        self.log(run_id, {"kind": "reply", "step": step, "text": text,
                          "question": w["text"] if w else "", "options": w.get("options", []) if w else []})

    async def approve(self, run_id: str, step: str, comment: str = "") -> None:
        await self.relay.approve(check_run_id(run_id), step, via=VIA, account=self.user)
        self.log(run_id, {"kind": "approve", "step": step, "text": comment})

    async def reject(self, run_id: str, step: str, comment: str = "") -> None:
        await self.relay.reject(check_run_id(run_id), step, via=VIA, account=self.user)
        self.log(run_id, {"kind": "reject", "step": step, "text": comment})

    can_request_changes = True  # the relay always has it

    async def request_changes(self, run_id: str, step: str, text: str) -> None:
        await self.relay.request_changes(check_run_id(run_id), step, text, via=VIA, account=self.user)
        self.log(run_id, {"kind": "changes", "step": step, "text": text})

    async def answer(self, run_id: str, step: str, question: str, text: str) -> None:
        """One question's answer at a gate with approval.questions; the run's events carry it back."""
        await self.relay.answer(check_run_id(run_id), step, question, text, via=VIA, account=self.user)

    async def resume(self, run_id: str, steps: list[str] | None = None) -> list[str]:
        """Continue a failed or cancelled run from its failed steps (relay.resume)."""
        reset = await self.relay.resume(check_run_id(run_id), steps, via=VIA, account=self.user)
        self._runs = (0.0, [])
        self.log(run_id, {"kind": "resume", "steps": steps or [], "text": ", ".join(reset)})
        return reset

    async def cancel(self, run_id: str) -> None:
        await self.relay.cancel(check_run_id(run_id), via=VIA, account=self.user)
        self.log(run_id, {"kind": "cancel"})

    # ---- the run's conversation -----------------------------------------------------------

    def log(self, run_id: str, entry: dict[str, Any]) -> None:
        if self.log_dir is None:
            return
        self.log_dir.mkdir(parents=True, exist_ok=True)
        with open(self.log_dir / f"{check_run_id(run_id)}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": _now(), "by": self.user, **entry}, ensure_ascii=False) + "\n")

    def read_log(self, run_id: str) -> list[dict[str, Any]]:
        p = self.log_dir / f"{check_run_id(run_id)}.jsonl" if self.log_dir else None
        if p is None or not p.is_file():
            return []
        out = []
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    async def request_text(self, run_id: str) -> str | None:
        if run_id in self._requests:
            return self._requests[run_id]
        async with self._detail_slots, self._event_locks[hash(run_id) % len(self._event_locks)]:
            if run_id not in self._requests:
                try:
                    self._requests[run_id] = await self.relay.read_file(run_id, REQUEST_FILE)
                except RuntimeError:  # Docker down: try again next time
                    return None
            return self._requests[run_id]

    def _said(self, log: list[dict[str, Any]], detail: dict[str, Any]) -> list[dict[str, Any]]:
        """What people said to the run, in order. From the engine's events when the run has them
        (replies and change requests from any channel, the CLI too), plus the console's own notes
        (approval comments, cancel); approvals made elsewhere show from the gate's approvers."""
        if detail.get("said") is None:  # engine view (migration): the console's log is all there is
            return [e for e in log if e.get("step") or e.get("kind") in ("cancel", "resume")]
        out = list(detail["said"])  # resumes come from the run's own events (run_resumed)
        out += [e for e in log if e.get("kind") in ("approve", "reject", "cancel")]
        noted = {(e["step"], e.get("by")) for e in log if e.get("kind") == "approve"}
        for t in detail["tree"]:
            for i in (t["instances"] if t["kind"] == "step" else []):
                for who in i.get("approvals") or []:
                    if (i["id"], who) not in noted and who != self.user:
                        out.append({"kind": "approve", "step": i["id"], "text": "", "by": who, "at": None})
                if i.get("rejected_by") and not any(e.get("kind") == "reject" and e.get("step") == i["id"] for e in log):
                    out.append({"kind": "reject", "step": i["id"], "text": "", "by": i["rejected_by"], "at": None})
        return out

    async def conversation(self, run_id: str, detail: dict[str, Any]) -> dict[str, Any]:
        """The run as a conversation: the request, each step's progress, questions and the replies,
        approvals, the PR and the end. Plus where the user's next message would go."""
        log = await asyncio.to_thread(self.read_log, run_id)
        said: dict[str, list] = {}
        for e in self._said(log, detail):
            said.setdefault(e.get("step") or "", []).append(e)
        items: list[dict[str, Any]] = []
        req = next((e for e in log if e.get("kind") == "request" and e.get("text")), None)
        m = detail.get("mandate") or {}
        if req:
            items.append({"kind": "request", "text": req["text"], "by": req.get("by"), "at": req.get("at")})
        else:
            text = await self.request_text(run_id)
            if text:  # started elsewhere (CLI, a channel) with the original request saved
                # relay.request_file writes "# <heading>\n\n<preamble>\n\n<message>": keep the message only.
                # Matched on the "# " heading, not its words, so files written in either language work.
                text = text.split("\n\n", 2)[-1] if text.startswith("# ") else text
            items.append({"kind": "request", "by": m.get("initiator"), "at": m.get("requested_at"),
                          "text": text or "\n".join(f"{k}: {v}" for k, v in (detail.get("inputs") or {}).items() if v)})

        def said_items(sid: str) -> None:
            for e in said.get(sid, []):
                if e["kind"] == "reply":
                    items.append({"kind": "question", "step": sid, "text": e.get("question", ""),
                                  "options": e.get("options", []), "answered": True})
                items.append({"kind": "said", "step": sid, "what": e["kind"], "text": e.get("text", ""),
                              "by": e.get("by"), "at": e.get("at")})

        def step_items(sid: str, insts: list[dict], meta: dict, round_: int = 0) -> None:
            live = [i for i in insts if i["status"] not in ("pending",)]
            if not live:
                return
            keys = ("id", "status", "model", "summary", "error", "replica")
            # A step that asked and was answered shows its card first, then the conversation, then what it
            # concluded: the card's summary is the step's final one, so on top it would read before the question.
            asked = any(e["kind"] == "reply" for i in live for e in said.get(i["id"], []))
            if asked:
                items.append({"kind": "step", "step": sid, "round": round_, "exec": meta.get("exec"),
                              "instances": [{k: (None if k in ("summary", "error") else i.get(k)) for k in keys} for i in live]})
                for i in live:
                    said_items(i["id"])
                    if i["status"] == "waiting_input" and i.get("question"):
                        items.append({"kind": "question", "step": i["id"], "text": i["question"]["question"],
                                      "options": i["question"]["options"], "answered": False})
                if any(i.get("summary") or i.get("error") for i in live):
                    items.append({"kind": "step_result", "step": sid, "round": round_, "exec": meta.get("exec"),
                                  "instances": [{k: i.get(k) for k in keys} for i in live]})
            else:
                items.append({"kind": "step", "step": sid, "round": round_, "exec": meta.get("exec"),
                              "instances": [{k: i.get(k) for k in keys} for i in live]})
            for i in live:
                if not asked:
                    said_items(i["id"])
                    if i["status"] == "waiting_input" and i.get("question"):
                        items.append({"kind": "question", "step": i["id"], "text": i["question"]["question"],
                                      "options": i["question"]["options"], "answered": False})
                if i["status"] == "waiting_approval":
                    items.append({"kind": "approval", "step": i["id"], "needed": i["approvals_needed"],
                                  "approvals": i["approvals"],
                                  "missing": next((w["text"] for w in detail["waiting"] if w["step"] == i["id"]), ""),
                                  # approval.questions: answered one by one on the page, then sent back or approved
                                  **({"questions": i["questions"], "answers": i.get("answers") or {}} if i.get("questions") else {})})
                pr = (i.get("outputs") or {}).get("pr_url")
                if pr:
                    items.append({"kind": "pr", "step": i["id"], "url": pr})

        for t in detail["tree"]:
            if t["kind"] == "step":
                step_items(t["id"], t["instances"], t)
            else:
                for r in t["rounds"]:
                    for sm in t["steps"]:
                        step_items(sm["id"], [i for i in r["instances"] if i["step"] == sm["id"]], sm, r["round"])
                said_items(t["id"])
                if t["status"] == "waiting_input" and t.get("question"):
                    items.append({"kind": "question", "step": t["id"], "text": t["question"]["question"],
                                  "options": t["question"]["options"], "answered": False})
        for e in said.get("", []):  # cancel: not tied to a step
            items.append({"kind": "said", "step": "", "what": e["kind"], "text": e.get("text", ""), "by": e.get("by"), "at": e.get("at")})
        if detail["status"] != "running":
            items.append({"kind": "end", "status": detail["status"]})
        return {"items": items, "target": self._target(detail)}

    @staticmethod
    def _target(detail: dict[str, Any]) -> dict[str, Any]:
        """Where the next message goes: the earliest question, else an approval, else nowhere."""
        waiting = detail.get("waiting") or []
        for w in waiting:
            if w["kind"] in ("question", "loop"):
                return {"mode": "reply", "step": w["step"], "kind": w["kind"], "question": w["text"], "options": w.get("options", []),
                        "others": [x["step"] for x in waiting if x is not w]}
        for w in waiting:
            if w["kind"] == "approval":
                return {"mode": "approve", "step": w["step"], "missing": w["text"], "questions": bool(w.get("questions"))}
        if detail["status"] == "running":
            running = [i["id"] for t in detail["tree"]
                       for i in (t["instances"] if t["kind"] == "step" else [x for r in t["rounds"] for x in r["instances"]])
                       if i["status"] == "running"]
            return {"mode": "busy", "running": running}
        return {"mode": "done", "status": detail["status"]}


def stages(items: list[tuple[str, list[str]]]) -> dict[str, int]:
    """Execution order among siblings: 0 for items that need no sibling, else one more than the
    latest sibling they need. Items with the same stage can run in parallel. Needs outside the
    container (a loop step needing a top-level step) do not count."""
    needs = dict(items)
    out: dict[str, int] = {}

    def stage(i: str, seen: frozenset = frozenset()) -> int:
        if i in out:
            return out[i]
        deps = [n for n in needs.get(i, []) if n in needs and n not in seen]
        out[i] = 1 + max((stage(n, seen | {i}) for n in deps), default=-1)
        return out[i]

    for i, _ in items:
        stage(i)
    return out
