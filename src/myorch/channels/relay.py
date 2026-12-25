"""The channel relay: what every platform adapter (the console, GitHub, Slack, ...) uses.

The relay forwards in three directions. Its in-memory summaries rebuild from the event log.

    events    myorch-data/events.db (written by the worker) -> adapters, in seq order
    commands  adapters -> Temporal client (start / reply / approve / reject / request_changes / cancel),
              with the person behind the adapter's account filled in from channels.yaml identities
    content   a run's workspace (docs/, diff, logs, step outputs) -> adapters, read on demand, not copied

Everything about one platform (how to connect, whom to listen to, how to word things, delivery)
belongs to that platform's adapter. Design: docs/notes/2026-11-02-channel-layer.md.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import re
import secrets
import threading
from collections.abc import AsyncIterator, Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

from myorch.attachments import ATTACH_DIR
from myorch.channels.model import ChannelsConfig, load_config
from myorch.core import ra
from myorch.core.inputs import label_matches
from myorch.engines.temporal import client as tc
from myorch.flowfile import renamed_flow
from myorch.runs import flow_inputs_of, inherited_labels, label_index, referenced_runs, run_labels, started_lookup
from myorch.storage.base import run_dir, step_dir
from myorch.storage.events import ACTIVITY_KINDS, EventLog, LoggedEvent, OutputChunk

class NotAllowed(ValueError):
    """The person may not act on this run: not one of their projects, or (without sign-in) not its
    initiator or one of the project's approvers (RunState.deciders)."""


# Words in an input value that could name a run (every run id has a dash: <flow>-<id>); each one that is
# a known run is checked (check_run_refs), whatever the id's exact shape.
RUN_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._]*-[A-Za-z0-9._-]*[A-Za-z0-9]")
RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
log = logging.getLogger(__name__)
REQUEST_FILE = "docs/external/request.md"
FOLLOW_INTERVAL = 0.5  # seconds between event-log reads while an adapter follows the log
SEARCH_ENGINE_RUNS = 5000  # a search looks up the engine status of this many newest runs
ARCHIVE_START = 2**63 - 1  # exclusive upper bound for SQLite event sequence numbers
RunCursor = bytes | int | None  # Temporal token, archive sequence, or first page
# The engine status of a run Temporal no longer keeps, from its run_finished event.
ENDED_STATUS = {"succeeded": "COMPLETED", "rejected": "COMPLETED", "failed": "FAILED", "cancelled": "CANCELED"}


def check_run_id(run_id: str) -> str:
    if not RUN_ID.match(run_id or ""):
        raise ValueError(f"invalid run id: {run_id!r}")
    return run_id


def safe_rel(path: str) -> str:
    """A path inside a run's workspace: relative, no `..`."""
    p = (path or "").strip().lstrip("/")
    if not p or any(part in ("..", "") for part in p.split("/")):
        raise ValueError(f"invalid path: {path!r}")
    return p


def request_file(message: str, person: str, via: str) -> str:
    return (f"# Original request (from {via}, initiator {person})\n\n"
            "Below is the initiator's original text. The `task` input is only a one-line summary; this text takes precedence.\n\n"
            f"{message.strip()}\n")


class Relay:
    def __init__(self, client, store, events: EventLog, config_dir: Path, kb_root: Path,
                 cfg: ChannelsConfig | None = None, directory=None) -> None:
        self.client = client
        self.store = store
        self.events_log = events
        self._summary_lock = threading.Lock()
        self._summary_seq = 0
        self._summary = ({}, {}, {})
        self.config_dir = config_dir
        self.kb_root = kb_root
        self._cfg = cfg or load_config(config_dir / "channels.yaml")
        # channels/people.py: the admin page's people and their projects (myorch serve); None: everyone
        # in channels.yaml sees everything (tests, a relay without sign-in).
        self.directory = directory
        self._projects: dict[str, str] = {}  # run id -> its project ("" none); a run's project never changes

    @property
    def cfg(self) -> ChannelsConfig:
        return self.directory.config() if self.directory is not None else self._cfg

    @cfg.setter
    def cfg(self, value: ChannelsConfig) -> None:
        self._cfg = value

    # ---- what a person sees (channels/people.py) ------------------------------------------

    async def started(self, run_id: str) -> dict[str, Any] | None:
        return await asyncio.to_thread(started_lookup(self.events_log), check_run_id(run_id))

    async def project_of(self, run_id: str, *, recorded_only: bool = False) -> str | None:
        """The run's project ("" for none); None when the run is not known (yet)."""
        if run_id in self._projects:
            return self._projects[run_id]
        started = await self.started(run_id)
        project = (started or {}).get("project")
        if started is None:  # just started, run_started not written yet: the engine knows
            if recorded_only:
                return None
            try:
                state = await tc.get_status(self.client, run_id)
            except Exception:  # no such run
                return None
            if state is None:
                return None
            project = (state.project or {}).get("name")
        self._projects[run_id] = project or ""
        return self._projects[run_id]

    def sees_project(self, person: str, project: str | None) -> bool:
        return self.directory is None or self.directory.visible(person, project or None)

    async def sees_run(self, run_id: str, person: str, *, recorded_only: bool = False) -> bool:
        """Whether the person may see the run at all: its project is one of theirs (admins: every run)."""
        if self.directory is None or self.directory.visible_projects(person) is None:
            return True
        project = await self.project_of(run_id, recorded_only=recorded_only)
        return project is not None and self.directory.visible(person, project or None)

    # ---- who ---------------------------------------------------------------------------

    def person(self, via: str, account: str) -> str:
        """The person behind an account on a platform (channels.yaml identities; else the account)."""
        if account in self.cfg.identities:
            return account
        person = self.cfg.person(via, account)
        return person if person in self.cfg.identities else self.cfg.resolve(account)  # a former name

    # ---- events: myorch -> adapters ---------------------------------------------------

    def events(self, after: int = 0, run_id: str | None = None, limit: int = 500) -> list[LoggedEvent]:
        return self.events_log.read(after=after, run_id=check_run_id(run_id) if run_id else None, limit=limit)

    async def follow(self, after: int = 0, run_id: str | None = None) -> AsyncIterator[LoggedEvent]:
        """Every event after `after`, as the worker writes them. A reader that reconnects with the last
        seq it saw continues without gaps or repeats."""
        while True:
            batch = await asyncio.to_thread(self.events, after, run_id)
            for e in batch:
                after = e.seq
                yield e
            if not batch:
                await asyncio.sleep(FOLLOW_INTERVAL)

    # ---- live output of running steps -------------------------------------------------

    def output(self, run_id: str, step: str | None = None, after: int = 0, limit: int = 500) -> list[OutputChunk]:
        return self.events_log.read_output(check_run_id(run_id), step or None, after, limit)

    async def follow_output(self, run_id: str, step: str | None = None, after: int = 0) -> AsyncIterator[OutputChunk]:
        """A run's (or one step's) live output after `after`, as the worker writes it."""
        while True:
            batch = await asyncio.to_thread(self.output, run_id, step, after)
            for c in batch:
                after = c.seq
                yield c
            if not batch:
                await asyncio.sleep(FOLLOW_INTERVAL)

    async def running_ids(self) -> set[str]:
        query = (f"TaskQueue = '{tc.TASK_QUEUE}' AND WorkflowType = 'FlowWorkflow' "
                 "AND ExecutionStatus = 'Running'")
        return {wf.id async for wf in self.client.list_workflows(query)}

    def _run_summaries(self, ids: list[str], label: str | None) -> list[dict[str, Any]]:
        events = self.events_log.run_events(ids, ("run_started", "run_finished", "run_resumed", "pr_opened"))
        starts = {rid: next((e.data for e in evs if e.kind == "run_started"), {}) for rid, evs in events.items()}
        refs = {ref for rid, d in starts.items() for ref in referenced_runs(rid, d.get("inputs") or {})} - starts.keys()
        if refs:
            starts.update({rid: evs[0].data for rid, evs in self.events_log.run_events(list(refs), ("run_started",)).items() if evs})
        # Resolve a project-specific declaration once per batch, never across edits.
        declared = lru_cache(maxsize=None)(flow_inputs_of(self.config_dir / "flows", self.kb_root))
        rows = []
        for rid, evs in events.items():
            d = starts[rid]
            labels = run_labels(rid, d, starts.get, declared)
            if label and not label_matches(label, rid, labels):
                continue
            row = {k: d[k] for k in ("flow", "role", "project", "initiator", "requested_at", "inputs") if k in d}
            row.update(run_id=rid, labels=labels, status="UNKNOWN")
            for e in evs:
                if e.kind == "run_finished":
                    row["status"] = ENDED_STATUS.get(e.data.get("status"), "UNKNOWN")
                elif e.kind == "run_resumed":
                    row["status"] = "UNKNOWN"
                elif e.kind == "pr_opened" and e.data.get("url"):
                    row["pr_url"] = e.data["url"]
            rows.append(row)
        return rows

    async def run_batch(self, start: RunCursor, size: int, running: bool,
                        label: str | None) -> tuple[list[dict[str, Any]], dict[str, int], RunCursor]:
        """Temporal's native order, then starts no longer in visibility, in reverse log order.
        Return raw positions alongside hits so a filtered page can stop inside either batch."""
        if isinstance(start, int):
            starts = await asyncio.to_thread(self.events_log.starts_before, start, size)
            positions = {rid: seq for seq, rid in starts}
            rows = await asyncio.to_thread(self._run_summaries, list(positions), label)
            retained = await tc.latest_runs(self.client, [r["run_id"] for r in rows])
            return ([r for r in rows if r["run_id"] not in retained], positions,
                    starts[-1][0] if len(starts) == size else None)

        batch, token = await tc.run_batch(self.client, start, size, running)
        current, positions = {}, {}
        for i, wf in enumerate(batch, 1):
            if wf.id in current:
                continue
            current[wf.id] = wf
            positions[wf.id] = i
        rows = await asyncio.to_thread(self._run_summaries, list(current), label)
        # Only matching IDs need a cross-page check for a newer execution.
        if not running and start is not None and rows:
            latest = await tc.latest_runs(self.client, [r["run_id"] for r in rows])
            rows = [r for r in rows if (rid := r["run_id"]) not in latest or latest[rid].run_id == current[rid].run_id]
        for row in rows:
            wf = current[row["run_id"]]
            row["status"] = wf.status.name if wf.status else "UNKNOWN"
        return rows, positions, token if token or running else ARCHIVE_START

    async def run_boundary(self, start: RunCursor, position: int, running: bool, rid: str) -> RunCursor:
        if isinstance(start, int):
            return position
        # Visibility tokens only mark batch ends. Ask for just the consumed prefix once.
        prefix, token = await tc.run_batch(self.client, start, position, running)
        if not prefix or prefix[-1].id != rid:
            raise ValueError("The run list changed while paging. Please retry.")
        return token if token or running else ARCHIVE_START

    async def run_status(self, run_id: str) -> str | None:
        wf = (await tc.latest_runs(self.client, [check_run_id(run_id)])).get(run_id)
        return wf.status.name if wf and wf.status else None

    async def waiting_events(self, alerts: set[str], active: set[str]) -> dict[str, list[LoggedEvent]]:
        ids = (set(await asyncio.to_thread(self.events_log.wait_candidates)) | alerts) - active
        latest = await tc.latest_runs(self.client, sorted(ids))
        return await self.activity_events(sorted(active | {rid for rid, w in latest.items()
                                                            if w.status and w.status.name == "RUNNING"}))

    async def activity_events(self, ids: list[str]) -> dict[str, list[LoggedEvent]]:
        return await asyncio.to_thread(self.events_log.run_events, ids, ACTIVITY_KINDS)

    async def runs(self, limit: int = 60, label: str | None = None, *, include_active: bool = False) -> list[dict[str, Any]]:
        """Recent runs: what each run_started event said, with the engine's status and the run's labels
        (myorch/runs.py). The status comes from Temporal because a run terminated from outside (temporal
        workflow terminate) never writes run_finished. Runs Temporal no longer keeps (closed longer ago
        than the namespace's retention, 24h with start-dev) follow, newest first, with the status of
        their run_finished event: without them the list is empty after a quiet day.
        `label`: only runs with this label (any case), or whose id contains it. The whole log is searched
        before `limit` applies."""
        started, ended, prs = await asyncio.to_thread(self._started_events)
        declared = lru_cache(maxsize=None)(flow_inputs_of(self.config_dir / "flows", self.kb_root))
        labels = await asyncio.to_thread(label_index, started, declared)

        def row(rid: str, status: str) -> dict[str, Any]:
            return {"run_id": rid, "status": status, **started.get(rid, {}), "labels": labels.get(rid, []),
                    **({"pr_url": prs[rid]} if rid in prs else {})}

        search = bool((label or "").strip())

        def wanted(rid: str) -> bool:
            return not search or label_matches(label, rid, labels.get(rid, []))

        live = await tc.list_runs(self.client, SEARCH_ENGINE_RUNS if search else limit)
        known = {rid for rid, _ in live}
        rows = [row(rid, status) for rid, status in live if wanted(rid)]
        gone = (rid for rid in reversed(started) if rid not in known and wanted(rid))
        rows += [row(rid, ENDED_STATUS.get(ended.get(rid, ""), "UNKNOWN"))
                 for rid in itertools.islice(gone, max(0, limit - len(rows)))]
        rows = rows[:limit]
        if include_active and len(live) >= limit:
            missing = await self.running_ids() - known
            rows.extend(row(rid, "RUNNING") for rid in sorted(missing))
        return rows

    def run_labels(self, run_id: str) -> list[str]:
        """One run's labels, from its run_started and those of the runs its inputs name."""
        lookup = started_lookup(self.events_log)
        started = lookup(check_run_id(run_id))
        if started is None:
            return []
        return run_labels(run_id, started, lookup, flow_inputs_of(self.config_dir / "flows", self.kb_root))

    def _started_events(self) -> tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, str]]:
        """run id -> run_started data (oldest first), run id -> the status of its last run_finished, and
        run id -> the pull request it opened (pr_opened, from a step's pr_url output)."""
        with self._summary_lock:
            return self._refresh_summary()

    def _refresh_summary(self):
        started, ended, prs = self._summary
        after = self._summary_seq
        while True:
            batch = self.events_log.read(after=after, limit=2000)
            if not batch:
                self._summary_seq = after
                return started.copy(), ended.copy(), prs.copy()
            for e in batch:
                if e.kind == "run_started":
                    started.setdefault(e.run_id, e.data)
                elif e.kind == "run_finished":
                    ended[e.run_id] = str(e.data.get("status") or "")
                elif e.kind == "run_resumed":
                    ended.pop(e.run_id, None)
                elif e.kind == "pr_opened" and e.data.get("url"):
                    prs[e.run_id] = str(e.data["url"])
            after = batch[-1].seq

    # ---- commands: adapters -> myorch -------------------------------------------------

    def flow_path(self, flow: str) -> Path:
        name = flow.removeprefix("flows/").removesuffix(".yaml")
        if "/" in name or not name:
            raise ValueError(f"unknown flow {flow!r}")
        p = self.config_dir / "flows" / f"{name}.yaml"
        if not p.is_file():
            p = renamed_flow(self.config_dir / "flows", name) or p  # an old name (development)
        if not p.is_file():
            raise ValueError(f"unknown flow {flow!r}")
        return p

    async def check_run_refs(self, values: dict[str, Any], project: str | None, person: str) -> None:
        """Runs named in a start's inputs (learn's and postmortem's runs, eval's case, from_run, ...) get
        mounted or read into the new run: each must be visible to the person and in the run's project
        (a run without a project, which only admins start, may name any). Unknown ids are left to the
        flow's own checks; refused ones read as unknown, so nothing tells another project's runs exist."""
        if self.directory is None:
            return
        for value in values.values():
            for rid in dict.fromkeys(RUN_REF.findall(str(value or ""))):
                try:
                    owner = await self.project_of(rid)
                except ValueError:  # not a run id
                    continue
                if owner is None:
                    if await asyncio.to_thread(self.events_log.read, 0, rid, 1):  # a run, project unknown: refused
                        raise NotAllowed(f"No such run: {rid}")
                    continue  # not a run
                if not await self.sees_run(rid, person) or (project and owner != project):
                    raise NotAllowed(f"No such run: {rid}")

    def language_of(self, person: str) -> str:
        """The language a person chose on their profile page ("": not chosen, or no profiles here)."""
        if self.directory is None:
            return ""
        try:
            return str(self.directory.store.profile(person).get("language") or "")
        except Exception:  # noqa: BLE001 - a start never fails for a preference
            return ""

    async def start(self, flow: str, project: str | None, inputs: dict[str, Any], message: str, *,
                    via: str, account: str, source: str = "", knowledge: list[str] | None = None,
                    labels: list[str] | None = None, attachments: dict[str, bytes] | None = None,
                    run_id: str | None = None, aliases: list[str] | None = None,
                    parent_run: str = "", chain_id: str = "", depth: int = 0,
                    before_start: Callable[[str], None] | None = None) -> str:
        """Start a run. The message is the request: saved verbatim in the run, and it fills the flow's
        message input (core/inputs.py) unless the caller gave one.
        `knowledge`: the knowledge sources to mount (None: the project's defaults), fixed to their
        newest snapshots now (myorch/knowledge.py).
        `labels`: what the run is found by, besides the tickets in its inputs and the labels of the runs
        its inputs name (added here and in tc.start_run).
        `attachments`: files (images, see attachments.py) put in the run's workspace before its first
        step, by path; the message names them. The run's id is chosen here so they can be written first.
        A follow-up run (`then:`, engines/temporal/chain.py) gives its own `run_id`, the parent's initiator
        `aliases` and its place in the chain (`parent_run`, `chain_id`, `depth`)."""
        from myorch import knowledge as kb

        from myorch.cli import (_auto_runs, _continue_files, _continue_from, _flow_doc, _flow_inputs, _learn_files,
                                _load_project, _normalize_inputs, _project_public, _run_records)
        from myorch.core import inputs as fi
        from myorch.flowfile import flow_meta, read_flow_file

        person = self.person(via, account)
        if not self.sees_project(person, project):
            raise NotAllowed(f"{person} cannot start runs in {project or 'no project'}: "
                             + ("it is not one of their projects." if project else "only admins start runs without a project."))
        path = self.flow_path(flow)
        meta = flow_meta(path)
        if self.directory is not None and meta.get("role") == "eval" and self.directory.visible_projects(person) is not None:
            raise NotAllowed("Only admins run evals: eval cases span projects.")
        await self.check_run_refs(inputs, project, person)
        if meta["projects"] and project not in meta["projects"]:
            raise ValueError(f"Flow {meta['flow']} is only for projects {', '.join(meta['projects'])}")
        inputs = {str(k): str(v) for k, v in (inputs or {}).items() if str(v).strip()}
        declared, text = _flow_inputs(path, _project_public(self.kb_root, project)), (message or "").strip()
        _normalize_inputs(declared, inputs)
        fi.fill_from_message(declared, inputs, text)
        if inputs.get("runs") == "auto" or ("runs" in declared and "runs" not in inputs):
            inputs["runs"] = _auto_runs(await _run_records(self.client, self.store), project, meta["role"])
        if any(inputs.get(n) for n in fi.run_inputs(declared)):
            await asyncio.to_thread(_continue_from, self.events_log, inputs, project, declared)
        fi.check(declared, inputs, _flow_doc(path).get("require_one_of"))
        pub = _load_project(self.kb_root, project, inputs, path)
        if self.directory is not None and project and pub is not None:  # a project the page has not seen yet
            self.directory.seed_members({project: list(pub.get("approvers") or [])})
        if pub and pub.get("approvers"):  # people, as in channels.yaml: a pack may name their GitHub accounts
            pub = {**pub, "approvers": sorted({self.person("github", str(a)) for a in pub["approvers"]})}
        if pub and self.directory is not None and self.directory.managed:
            # Sign-in on: anyone who sees the project decides the run (decider() checks who sees it).
            from myorch.project import MEMBERS_DECIDE

            pub = {**pub, "deciders": MEMBERS_DECIDE}
        elif self.directory is None:  # a relay without the people directory (schedules): the same rule
            from myorch.project import members_decide

            pub = members_decide(pub)
        if pub is not None and (lang := self.language_of(person)):
            # The initiator's language (their profile), fixed at start like the rest of the project: agents
            # write their questions and summaries in it (core/prompt.py).
            pub = {**pub, "initiator_language": lang}
        flow_yaml = read_flow_file(path, inputs, pub)
        files = {REQUEST_FILE: request_file(text, person, via)} if text else {}
        if meta["role"] == "learn":
            files.update(await asyncio.to_thread(_learn_files, self.events_log, inputs, Path(self.events_log.path).parent,
                                                 project))
        if any(inputs.get(n) for n in fi.run_inputs(declared)):  # continuing a run: what people said to it
            files.update(await asyncio.to_thread(_continue_files, self.events_log, inputs, declared,
                                                 Path(self.events_log.path).parent))
        for note in await asyncio.to_thread(kb.refresh, self.store, self.kb_root, project, knowledge):
            log.info("%s", note)  # a git source that could not be refreshed runs on its last snapshot
        refs = await asyncio.to_thread(kb.resolve, self.store, self.kb_root, project, knowledge)
        await self.check_run_refs(inputs, project, person)  # again: inputs filled in meanwhile (continue, auto runs)
        labels = [*(labels or []), *await asyncio.to_thread(inherited_labels, self.events_log, inputs,
                                                             flow_inputs_of(self.config_dir / "flows", self.kb_root))]
        run_id = run_id or (f"{meta['flow']}-{secrets.token_hex(4)}" if attachments else None)
        for rel, data in (attachments or {}).items():  # last: nothing is written for a start that was refused above
            await asyncio.to_thread(self.store.write_run_file, run_id, rel, data)
        return await tc.start_run(self.client, flow_yaml, inputs, person,
                                  self.cfg.aliases(person) if aliases is None else list(aliases), pub, run_id=run_id,
                                  source=source or via, files=files, knowledge=refs, labels=labels,
                                  parent_run=parent_run, chain_id=chain_id, depth=depth, before_start=before_start)

    async def reply(self, run_id: str, step: str, text: str, *, via: str, account: str) -> None:
        if not (text or "").strip():
            raise ValueError("The reply cannot be empty.")
        await self.decider(run_id, via=via, account=account)
        await tc.reply(self.client, run_id, step, text)

    async def write_attachment(self, run_id: str, data: bytes, ext: str) -> str:
        """Save an image the user attached to a message into the run's workspace; returns its path there.
        Done by the process that has the volume, not through the workflow: the bytes would exceed what
        a signal or an activity input may carry."""
        rel = f"{ATTACH_DIR}/{secrets.token_hex(8)}.{ext}"
        await asyncio.to_thread(self.store.write_run_file, check_run_id(run_id), rel, data)
        return rel

    async def write_attachments(self, run_id: str, files: dict[str, bytes]) -> None:
        """Save a file attached to a message, and what was made from it, into the run's docs/attachments/
        (paths chosen by the caller, attachments.py new_path)."""
        rid = check_run_id(run_id)
        for rel, data in files.items():
            if not re.fullmatch(rf"{ATTACH_DIR}/[0-9a-f]{{16}}(?:-sheet\d+)?\.[a-z]{{2,5}}", rel):
                raise ValueError(f"Not an attachment path: {rel}")
            await asyncio.to_thread(self.store.write_run_file, rid, rel, data)

    async def decider(self, run_id: str, *, via: str, account: str) -> str:
        """The person behind the account, if they may act on the run (answer, approve, reject, send back,
        cancel, re-run): they see its project, and the run lets them decide (RunState.deciders: with
        sign-in anyone who sees the project; without, its initiator and the project's approvers); else
        NotAllowed. The engine checks approvals again (workflow signals)."""
        person = self.person(via, account)
        if not await self.sees_run(check_run_id(run_id), person):
            raise NotAllowed(f"{person} may not act on this run: it is not in one of their projects.")
        try:
            state = await tc.get_status(self.client, check_run_id(run_id))
        except ValueError:
            raise
        except Exception as e:  # no such run in Temporal, or its state cannot be read
            raise ValueError(f"Cannot read run {run_id}: {str(e).splitlines()[0][:200] if str(e) else type(e).__name__}") from e
        if state is not None and not state.may_decide(person):
            former = (self.cfg.identities.get(person) or {}).get("former", "")
            if former and state.may_decide(former):  # a renamed person's older run records the old name
                return former
            who = ", ".join(sorted(state.deciders() or []))
            raise NotAllowed(f"{person} may not act on this run: only {who} may (its initiator and the project's approvers).")
        return person

    async def approve(self, run_id: str, step: str, *, via: str, account: str) -> None:
        await tc.approve(self.client, run_id, step, await self.decider(run_id, via=via, account=account))

    async def decide_ra(self, run_id: str, body: dict, *, via: str, account: str) -> None:
        person = await self.decider(run_id, via=via, account=account)
        if body.get("viewer") != account:
            raise NotAllowed("Signed-in user changed. Reload the review.")
        fields = {k: v for k, v in body.items() if k != "viewer"}
        if "by" in fields:
            raise NotAllowed("The server supplies the reviewer identity")
        cmd = ra.Command.model_validate({**fields, "by": person})
        if cmd.binding.run != run_id:
            raise ValueError("RA review belongs to another run")
        await tc.decide_ra(self.client, cmd)

    async def reject(self, run_id: str, step: str, *, via: str, account: str) -> None:
        await tc.reject(self.client, run_id, step, await self.decider(run_id, via=via, account=account))

    async def request_changes(self, run_id: str, step: str, text: str, *, via: str, account: str) -> None:
        await tc.request_changes(self.client, run_id, step, await self.decider(run_id, via=via, account=account), text)

    async def answer(self, run_id: str, step: str, question: str, text: str, *, via: str, account: str) -> None:
        """Save the answer to one question at a gate with approval.questions."""
        await tc.answer(self.client, run_id, step, question, await self.decider(run_id, via=via, account=account), text)

    async def cancel(self, run_id: str, *, via: str, account: str) -> None:
        await self.decider(run_id, via=via, account=account)
        await tc.cancel(self.client, run_id)

    async def resume(self, run_id: str, steps: list[str] | None, *, via: str, account: str) -> list[str]:
        """Continue a failed or cancelled run from its failed steps (all of them, or `steps`)."""
        return await tc.resume_run(self.client, run_id, steps, await self.decider(run_id, via=via, account=account))

    # ---- content: myorch -> adapters --------------------------------------------------

    async def list_files(self, run_id: str, rel: str = "docs", depth: int = 4) -> list[str]:
        base = f"{run_dir(check_run_id(run_id))}/{safe_rel(rel)}"
        return await asyncio.to_thread(self.store.list_files, base, depth)

    async def read_file(self, run_id: str, rel: str) -> str | None:
        return await asyncio.to_thread(self.store.read_file, f"{run_dir(check_run_id(run_id))}/{safe_rel(rel)}")

    async def read_texts(self, run_id: str, paths: list[str]) -> list[str | None]:
        root = run_dir(check_run_id(run_id))
        return await asyncio.to_thread(self.store.read_texts, [f"{root}/{safe_rel(p)}" for p in paths])

    async def read_bytes(self, run_id: str, rel: str, max_bytes: int) -> bytes | None:
        return await asyncio.to_thread(self.store.read_bytes, f"{run_dir(check_run_id(run_id))}/{safe_rel(rel)}", max_bytes)

    async def step_files(self, run_id: str, instance: str, log_bytes: int = 30000) -> dict[str, Any]:
        rid = check_run_id(run_id)
        manifest, outputs, log = await asyncio.gather(
            asyncio.to_thread(self.store.read_manifest, rid, instance),
            asyncio.to_thread(self.store.list_outputs, rid, instance),
            asyncio.to_thread(self.store.read_log_tail, rid, instance, log_bytes))
        return {"instance": instance, "dir": step_dir(rid, instance),
                "manifest": manifest.model_dump() if manifest else None, "files": outputs, "log": log}

    async def changes(self, run_id: str, base: str) -> dict[str, str]:
        """The run's change against origin/<base> and its review material (path -> text)."""
        return await asyncio.to_thread(self.store.review_bundle, check_run_id(run_id), base)
