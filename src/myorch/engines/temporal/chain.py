"""Start a run's follow-ups (`then:`, core/chain.py) from the worker, at the end of the run.

FlowWorkflow calls start_follow_up once per `then:` entry whose `when` held, after the run's run_finished is
published (a follow-up may name the run in a `type: run` input, which must have finished). The activity:

1. resolves the follow-up's flow for the project (flowfile.flow_named) and the ticket it is about;
2. returns "started" when the follow-up's run already exists: its id is fixed by the parent and the entry
   (core/chain.py child_run_id), so a retried activity never starts a second one;
3. checks the chain limits against the chain_started events in the event log (core/chain.py check);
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
from pathlib import Path

from temporalio import activity
from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from myorch.core.chain import ChainLimits, FollowUpRequest, check, limits_from, run_ticket
from myorch.core.run import FollowUp


class FollowUpActivities:
    """In the worker, like schedules.LaunchActivities: it has the config dir, the knowledge root and a client.
    `limits`: fixed limits (tests); None: core/chain.py defaults with the worker's environment overrides."""

    def __init__(self, client: Client, store, config_dir: Path, kb_root: Path, events,
                 limits: ChainLimits | None = None) -> None:
        self.client, self.store, self.config_dir, self.kb_root, self.events = client, store, config_dir, kb_root, events
        self.limits = limits

    @activity.defn
    async def start_follow_up(self, req: FollowUpRequest) -> FollowUp:
        from myorch.channels.relay import Relay
        from myorch.cli import _project_public
        from myorch.flowfile import flow_inputs, flow_named

        base = {"index": req.index, "resume": req.resume, "flow": req.flow, "depth": req.depth, "chain_id": req.chain_id}
        try:
            path = flow_named(self.config_dir / "flows", req.flow, req.project)
        except ValueError as e:
            return FollowUp(**base, status="blocked", reason=f"could not start: {e}")
        ticket = run_ticket(flow_inputs(path, _project_public(self.kb_root, req.project)), req.inputs, req.labels)
        if await self._exists(req.run_id):  # an earlier attempt of this activity started it
            return FollowUp(**base, status="started", run_id=req.run_id, ticket=ticket)
        started = [(e.run_id, e.at, e.data) for e in self.events.read_kind("chain_started")]
        reason, chain = check(self.limits or limits_from(os.environ), req, ticket, started, time.time())
        if reason:
            activity.logger.info("follow-up %s of %s blocked: %s", req.flow, req.parent_run, reason)
            return FollowUp(**base, status="blocked", reason=reason, ticket=ticket, chain=chain)
        relay = Relay(self.client, self.store, self.events, self.config_dir, self.kb_root)
        try:
            rid = await relay.start(path.name, req.project, dict(req.inputs), "", via="chain", account=req.initiator,
                                    source=f"chain:{req.parent_run}", labels=list(req.labels), run_id=req.run_id,
                                    aliases=list(req.initiator_aliases), parent_run=req.parent_run,
                                    chain_id=req.chain_id, depth=req.depth)
        except WorkflowAlreadyStartedError:
            rid = req.run_id
        except ValueError as e:  # the follow-up's own checks: inputs, the project's rules, knowledge sources
            return FollowUp(**base, status="blocked", reason=f"could not start: {e}", ticket=ticket, chain=chain)
        return FollowUp(**base, status="started", run_id=rid, ticket=ticket)

    async def _exists(self, run_id: str) -> bool:
        try:
            await self.client.get_workflow_handle(run_id).describe()
            return True
        except RPCError as e:
            if e.status == RPCStatusCode.NOT_FOUND:
                return False
            raise

    def all(self) -> list:
        return [self.start_follow_up]
