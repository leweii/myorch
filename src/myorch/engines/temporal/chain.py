"""Start a run's follow-ups (`then:`, core/chain.py) from the worker, at the end of the run.

FlowWorkflow calls start_follow_up once per `then:` entry whose `when` held, after the run's run_finished is
published (a follow-up may name the run in a `type: run` input, which must have finished). The activity:

1. returns "started" when the follow-up's run already exists: its id is fixed by the parent and the entry
   (core/chain.py child_run_id), so a retried activity never starts a second one;
2. prepares it through the same relay as a person's start, including carried inputs and labels;
3. reserves quota for the final ticket immediately before submitting the frozen child input.

What it returns is recorded in the parent (RunState.follow_ups) and published as chain_started or
chain_blocked. A start the follow-up's own checks refuse (a missing input, an unknown flow) is blocked too.

Docs: https://leweii.github.io/myorch/#08-flow-syntax--follow-up-runs-then
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from temporalio import activity
from temporalio.api.enums.v1 import PendingActivityState
from temporalio.api.history.v1 import HistoryEvent
from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from myorch.core.chain import ChainLimits, FollowUpRequest, limits_from, run_ticket
from myorch.core.flow import load_flow
from myorch.core.run import FollowUp
from myorch.engines.temporal import TASK_QUEUE
from myorch.engines.temporal.models import FlowInput
from myorch.storage.chain import ChainQuota, Claim


class _SkipStart(Exception):
    def __init__(self, result: FollowUp):
        self.result = result


class _RunStart(NamedTuple):
    parent: str
    chain_id: str
    flow: str
    ticket: str
    at: float


class FollowUpActivities:
    """In the worker, like schedules.LaunchActivities: it has the config dir, the knowledge root and a client.
    `limits`: fixed limits (tests); None: core/chain.py defaults with the worker's environment overrides."""

    def __init__(self, client: Client, store, config_dir: Path, kb_root: Path, events,
                 limits: ChainLimits | None = None) -> None:
        self.client, self.store, self.config_dir, self.kb_root, self.events = client, store, config_dir, kb_root, events
        self.limits = limits or limits_from(os.environ)
        self.quota = ChainQuota(events)

    @activity.defn
    async def start_follow_up(self, req: FollowUpRequest) -> FollowUp:
        from myorch.channels.relay import Relay
        from myorch.flowfile import flow_named

        base = {"index": req.index, "resume": req.resume, "flow": req.flow, "depth": req.depth, "chain_id": req.chain_id}
        prior = self.quota.get(req.run_id)
        if prior and prior.state == "started":
            return FollowUp(**base, status="started", run_id=req.run_id, ticket=prior.ticket)
        at = await self._started_at(req.run_id)
        if at is not None:
            ticket = await self._confirm_existing(req.run_id, at)
            return FollowUp(**base, status="started", run_id=req.run_id, ticket=ticket)
        if prior:
            raise RuntimeError(f"start outcome unknown for {req.run_id}; quota held")
        claim: Claim | None = None
        sending = False

        def before_start(ticket: str) -> None:
            nonlocal claim, sending
            claim, reason, chain = self.quota.reserve(req, ticket, self.limits)
            if not claim:
                raise _SkipStart(FollowUp(**base, status="blocked", reason=reason, ticket=ticket, chain=chain))
            if claim.state == "started":
                raise _SkipStart(FollowUp(**base, status="started", run_id=req.run_id, ticket=ticket))
            self.quota.begin_send(claim)
            sending = True

        try:
            path = flow_named(self.config_dir / "flows", req.flow, req.project)
            relay = Relay(self.client, self.store, self.events, self.config_dir, self.kb_root)
            rid = await relay.start(path.name, req.project, dict(req.inputs), "", via="chain", account=req.initiator,
                                    source=f"chain:{req.parent_run}", labels=list(req.labels), run_id=req.run_id,
                                    aliases=list(req.initiator_aliases), parent_run=req.parent_run,
                                    chain_id=req.chain_id, depth=req.depth, before_start=before_start)
        except _SkipStart as skip:
            return skip.result
        except WorkflowAlreadyStartedError:
            rid = req.run_id
        except ValueError as e:  # the follow-up's own checks: inputs, the project's rules, knowledge sources
            if sending:
                raise
            return FollowUp(**base, status="blocked", reason=f"could not start: {e}")
        finally:
            if claim and not sending and claim.state == "reserved":
                self.quota.release(claim)
        assert claim and sending
        self.quota.confirm(claim, time.time())
        return FollowUp(**base, status="started", run_id=rid, ticket=claim.ticket)

    async def _confirm_existing(self, child: str, at: float) -> str:
        claim = self.quota.get(child)
        if claim and claim.state != "reserved" and not claim.unresolved:
            self.quota.confirm(claim, at)
            return claim.ticket
        handle = self.client.get_workflow_handle(child)
        first = await anext(aiter(handle.fetch_history_events(page_size=1)))
        facts = await self._run_input(first, child)
        if not facts or not facts.parent:
            raise ValueError(f"missing follow-up identity for {child}")
        self.quota.inherit_child(child, *facts)
        return facts.ticket

    async def _run_input(self, event: HistoryEvent, run_id: str, *, include_root: bool = True) -> _RunStart | None:
        payloads = event.workflow_execution_started_event_attributes.input.payloads
        inp, = await self.client.data_converter.decode(payloads, [FlowInput])
        at = event.event_time.ToDatetime(tzinfo=timezone.utc).timestamp()
        parent, chain_id = inp.parent_run, inp.chain_id
        if inp.resume and (mandate := inp.resume.mandate) and mandate.parent_run:
            # A resume is another execution of the same child, not a new start.
            parent, chain_id = mandate.parent_run, mandate.chain_id
            at = datetime.fromisoformat(mandate.requested_at).timestamp()
        if not parent and not include_root:
            return None
        if parent and not chain_id:
            raise ValueError(f"missing chain id for child of {parent}")
        flow = load_flow(inp.flow_yaml)
        ticket = run_ticket(flow.inputs, flow.resolved_inputs(inp.inputs), inp.labels)
        return _RunStart(parent, chain_id or run_id, flow.flow, ticket, at)

    async def _started_at(self, run_id: str) -> float | None:
        try:
            desc = await self.client.get_workflow_handle(run_id).describe()
            return desc.start_time.timestamp()
        except RPCError as e:
            if e.status == RPCStatusCode.NOT_FOUND:
                return None
            raise

    async def reconcile(self) -> None:
        for child, claim in self.quota.pending():
            if claim.state == "reserved":
                self.quota.release(claim)
            elif (at := await self._started_at(child)) is not None:
                await self._confirm_existing(child, at)
        await self._recover_ancestors()

    async def _recover_ancestors(self) -> None:
        pending = self.quota.missing_parents()
        seen: set[tuple[str, str]] = set()
        while pending:
            parent, chain_id = pending.pop()
            if (parent, chain_id) in seen:
                continue
            seen.add((parent, chain_id))
            if await self._started_at(parent) is None:
                continue
            handle = self.client.get_workflow_handle(parent)
            first = await anext(aiter(handle.fetch_history_events(page_size=1)))
            facts = await self._run_input(first, parent)
            if not facts or facts.chain_id != chain_id or bool(facts.parent) != (parent != chain_id):
                raise ValueError(f"conflicting parent history for {parent}")
            if facts.parent:
                # Charge the recovered non-root before closing the gap on its descendant.
                self.quota.inherit_child(parent, *facts)
                pending.append((facts.parent, chain_id))
            self.quota.restore_parent(parent, chain_id, facts.flow, facts.ticket)

    async def import_history(self) -> None:
        """Old workers could start a child without publishing chain_started. Run before polling."""
        if not self.quota.needs_import():
            return
        query = f"TaskQueue = '{TASK_QUEUE}' AND WorkflowType = 'FlowWorkflow'"
        starts: dict[str, _RunStart] = {}
        async for run in self.client.list_workflows(query):
            handle = self.client.get_workflow_handle(run.id, run_id=run.run_id)
            pending: dict[int, FollowUpRequest] = {}
            activity_ids: dict[int, str] = {}
            retried: set[int] = set()
            start_event = None
            has_follow_up = False
            async for event in handle.fetch_history_events():
                if event.HasField("workflow_execution_started_event_attributes"):
                    start_event = event
                scheduled = event.activity_task_scheduled_event_attributes
                if scheduled.activity_type.name == "start_follow_up":
                    has_follow_up = True
                    req, = await self.client.data_converter.decode(scheduled.input.payloads, [FollowUpRequest])
                    if not self.quota.get(req.run_id):
                        pending[event.event_id] = req
                        activity_ids[event.event_id] = scheduled.activity_id
                started = event.activity_task_started_event_attributes
                if started.scheduled_event_id in pending and started.attempt > 1:
                    retried.add(started.scheduled_event_id)
                completed = event.activity_task_completed_event_attributes
                if req := pending.get(completed.scheduled_event_id):
                    result, = await self.client.data_converter.decode(completed.result.payloads, [FollowUp])
                    if result.status == "started":
                        at = event.event_time.ToDatetime(tzinfo=timezone.utc).timestamp()
                        self.quota.inherit(req, result.ticket, at)
                    # A blocked retry cannot rule out a late start by the preceding attempt.
                    if result.status == "started" or completed.scheduled_event_id not in retried:
                        del pending[completed.scheduled_event_id]
            if start_event is None:
                raise ValueError(f"incomplete workflow history for {run.id}")
            if facts := await self._run_input(start_event, run.id, include_root=has_follow_up):
                previous = starts.get(run.id)
                if previous and previous[:-1] != facts[:-1]:
                    raise ValueError(f"conflicting executions for {run.id}")
                if not previous or previous.at > facts.at:
                    starts[run.id] = facts
            if not pending:
                continue
            # Temporal can buffer ActivityTaskStarted until completion. Distinguish an untouched
            # queued activity from one already picked up (including retries in backoff).
            desc = await handle.describe()
            untouched = {a.activity_id for a in desc.raw_description.pending_activities
                         if a.state == PendingActivityState.PENDING_ACTIVITY_STATE_SCHEDULED
                         and a.attempt <= 1 and not a.HasField("last_started_time") and not a.HasField("last_failure")}
            # An old activity lost its reply, or its parent has not processed it yet.
            for seq, req in pending.items():
                at = await self._started_at(req.run_id)
                if at is not None:
                    self.quota.inherit(req, "", None)
                    await self._confirm_existing(req.run_id, at)
                elif activity_ids[seq] not in untouched:
                    self.quota.inherit(req, "", None)
        # Apply frozen child facts last, independent of visibility order or missing parent histories.
        for run_id, facts in starts.items():
            if facts.parent:
                self.quota.inherit_child(run_id, *facts)
        for run_id, facts in starts.items():
            self.quota.restore_parent(run_id, facts.chain_id, facts.flow, facts.ticket)
        await self._recover_ancestors()
        self.quota.finish_import()

    def all(self) -> list:
        return [self.start_follow_up]
