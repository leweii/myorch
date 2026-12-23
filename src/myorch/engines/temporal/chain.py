"""Start a run's follow-ups (`then:`, core/chain.py) from the worker, at the end of the run.

FlowWorkflow calls start_follow_up once per `then:` entry whose `when` held, after the run's run_finished is
published (a follow-up may name the run in a `type: run` input, which must have finished). The activity:

1. resolves the follow-up's flow for the project (flowfile.flow_named) and the ticket it is about;
2. returns "started" when the follow-up's run already exists: its id is fixed by the parent and the entry
   (core/chain.py child_run_id), so a retried activity never starts a second one;
3. reserves the chain quota in events.db (storage/chain.py);
4. starts it the way a person's start does (channels/relay.py start: the newest project snapshot and the
   project's default knowledge, the flow's own input checks), as the parent's initiator, with the
   parent's labels and its place in the chain.

What it returns is recorded in the parent (RunState.follow_ups) and published as chain_started or
chain_blocked. A start the follow-up's own checks refuse (a missing input, an unknown flow) is blocked too.

Docs: https://leweii.github.io/myorch/#08-flow-syntax--follow-up-runs-then
"""

from __future__ import annotations

import os
import time
from datetime import timezone
from pathlib import Path

from temporalio import activity
from temporalio.api.enums.v1 import PendingActivityState
from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from myorch.core.chain import ChainLimits, FollowUpRequest, limits_from, run_ticket
from myorch.core.flow import load_flow
from myorch.core.run import FollowUp
from myorch.engines.temporal import TASK_QUEUE
from myorch.engines.temporal.models import FlowInput
from myorch.storage.chain import ChainQuota


class FollowUpActivities:
    """In the worker, like schedules.LaunchActivities: it has the config dir, the knowledge root and a client.
    `limits`: fixed limits (tests); None: core/chain.py defaults with the worker's environment overrides."""

    def __init__(self, client: Client, store, config_dir: Path, kb_root: Path, events,
                 limits: ChainLimits | None = None) -> None:
        self.client, self.store, self.config_dir, self.kb_root, self.events = client, store, config_dir, kb_root, events
        self.limits = limits or limits_from(os.environ)
        self.quota = ChainQuota(events)

    def _resolve(self, req: FollowUpRequest) -> tuple[Path, str]:
        from myorch.cli import _project_public
        from myorch.flowfile import flow_inputs, flow_named

        path = flow_named(self.config_dir / "flows", req.flow, req.project)
        ticket = run_ticket(flow_inputs(path, _project_public(self.kb_root, req.project)), req.inputs, req.labels)
        return path, ticket

    @activity.defn
    async def start_follow_up(self, req: FollowUpRequest) -> FollowUp:
        from myorch.channels.relay import Relay

        base = {"index": req.index, "resume": req.resume, "flow": req.flow, "depth": req.depth, "chain_id": req.chain_id}
        prior = self.quota.get(req.run_id)
        if prior and prior.state != "reserved":
            if prior.state == "sending":
                at = await self._started_at(req.run_id)
                if at is None:
                    raise RuntimeError(f"start outcome unknown for {req.run_id}; quota held")
                self.quota.confirm(prior, at)
            return FollowUp(**base, status="started", run_id=req.run_id, ticket=prior.ticket)
        try:
            path, ticket = self._resolve(req)
        except ValueError as e:
            return FollowUp(**base, status="blocked", reason=f"could not start: {e}")
        at = await self._started_at(req.run_id)
        if at is not None:
            self.quota.inherit(req, ticket, at)
            return FollowUp(**base, status="started", run_id=req.run_id, ticket=ticket)
        claim, reason, chain = self.quota.reserve(req, ticket, self.limits)
        if not claim:
            return FollowUp(**base, status="blocked", reason=reason, ticket=ticket, chain=chain)
        if claim.state == "started":
            return FollowUp(**base, status="started", run_id=req.run_id, ticket=ticket)
        sending = False

        def before_start() -> None:
            nonlocal sending
            self.quota.begin_send(claim)
            sending = True

        try:
            relay = Relay(self.client, self.store, self.events, self.config_dir, self.kb_root)
            rid = await relay.start(path.name, req.project, dict(req.inputs), "", via="chain", account=req.initiator,
                                    source=f"chain:{req.parent_run}", labels=list(req.labels), run_id=req.run_id,
                                    aliases=list(req.initiator_aliases), parent_run=req.parent_run,
                                    chain_id=req.chain_id, depth=req.depth, before_start=before_start)
        except WorkflowAlreadyStartedError:
            rid = req.run_id
        except ValueError as e:  # the follow-up's own checks: inputs, the project's rules, knowledge sources
            if sending:
                raise
            return FollowUp(**base, status="blocked", reason=f"could not start: {e}", ticket=ticket, chain=chain)
        finally:
            if not sending:
                self.quota.release(claim)
        self.quota.confirm(claim, time.time())
        return FollowUp(**base, status="started", run_id=rid, ticket=ticket)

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
                self.quota.confirm(claim, at)

    async def import_history(self) -> None:
        """Old workers could start a child without publishing chain_started. Run before polling."""
        if not self.quota.needs_import():
            return
        query = f"TaskQueue = '{TASK_QUEUE}' AND WorkflowType = 'FlowWorkflow'"
        async for run in self.client.list_workflows(query):
            handle = self.client.get_workflow_handle(run.id, run_id=run.run_id)
            pending: dict[int, FollowUpRequest] = {}
            activity_ids: dict[int, str] = {}
            retried: set[int] = set()
            async for event in handle.fetch_history_events():
                scheduled = event.activity_task_scheduled_event_attributes
                if scheduled.activity_type.name == "start_follow_up":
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
                    child = self.client.get_workflow_handle(req.run_id)
                    first = await anext(aiter(child.fetch_history_events(page_size=1)))
                    payloads = first.workflow_execution_started_event_attributes.input.payloads
                    inp, = await self.client.data_converter.decode(payloads, [FlowInput])
                    ticket = run_ticket(load_flow(inp.flow_yaml).inputs, inp.inputs, req.labels)
                    self.quota.inherit(req, ticket, at)
                elif activity_ids[seq] not in untouched:
                    _, ticket = self._resolve(req)
                    self.quota.inherit(req, ticket, None)
        self.quota.finish_import()

    def all(self) -> list:
        return [self.start_follow_up]
