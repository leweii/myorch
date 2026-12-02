"""Step.poll on the real workflow (FlowWorkflow on a throwaway Temporal dev server, fake storage and runner):
a script step that is not there yet runs again on a timer instead of failing, shows one question while it
waits (check now / go on / stop), and once `until` has passed, on_failed decides. Skipped without a Temporal
dev server, like test_retry_session_workflow.py."""

from __future__ import annotations

import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from temporalio.client import WorkflowFailureError
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from myorch.core.events import derive_events
from myorch.core.flow import Flow
from myorch.engines.temporal.activities import Activities
from myorch.engines.temporal.models import FlowInput, ReplyInput
from myorch.engines.temporal.workflow import FlowWorkflow
from test_retry_session_workflow import CRASHED, Runner, Store, client, replay  # noqa: F401

FLOW = """
flow: w
steps:
  - {id: wait, harness: script, profile: p, prompt: x, poll: {every: 1s, until: UNTIL}, limits: {retries: 3}}
  - {id: after, harness: script, profile: p, prompt: x, needs: [wait]}
"""


async def run_flow(client, runner, flow, during=None):
    queue = f"q-{uuid.uuid4().hex[:8]}"
    acts = Activities(Store(), runner, actions=None)
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with Worker(client, task_queue=queue, workflows=[FlowWorkflow], activities=acts.all(),
                          activity_executor=executor, workflow_runner=UnsandboxedWorkflowRunner()):
            h = await client.start_workflow(FlowWorkflow.run, FlowInput(flow_yaml=flow),
                                            id=f"t-{uuid.uuid4().hex[:8]}", task_queue=queue)
            if during is not None:
                await during(h)
            try:
                await h.result()
            except WorkflowFailureError:
                pass
            return await h.query(FlowWorkflow.status), await h.fetch_history()


def checks(runner) -> int:
    return sum(1 for r in runner.requests if r.key.step_id == "wait")


async def test_a_polling_step_checks_again_until_it_passes(client):
    runner = Runner(wait=[CRASHED, CRASHED])
    state, history = await run_flow(client, runner, FLOW.replace("UNTIL", "1m"))
    assert state.status == "succeeded" and checks(runner) == 3 and state.instances["wait"].poll_from is None
    await replay(history)


async def test_when_the_wait_is_over_on_failed_decides_and_retries_do_not_apply(client):
    runner = Runner(wait=[CRASHED] * 50)
    state, history = await run_flow(client, runner, FLOW.replace("UNTIL", "3s"))
    wait = state.instances["wait"]
    assert state.status == "failed" and wait.status == "failed" and "still not there after 3s" in wait.error
    assert 2 <= checks(runner) <= 6 and state.instances["after"].status == "blocked"
    await replay(history)


async def test_a_person_lets_it_go_on_while_it_waits(client):
    seen = {}

    async def go_on(h):
        for _ in range(100):
            s = await h.query(FlowWorkflow.status)
            w = s.instances["wait"] if s else None
            if w is not None and w.status == "waiting_input":
                seen["events"] = [e for e in derive_events(s) if e.kind == "question"]
                await h.signal(FlowWorkflow.reply, ReplyInput(step_id="wait", text="2"))
                return
            await asyncio.sleep(0.1)

    runner = Runner(wait=[CRASHED] * 50)
    state, history = await run_flow(client, runner, FLOW.replace("every: 1s", "every: 1h").replace("UNTIL", "7d"), go_on)
    wait = state.instances["wait"]
    assert state.status == "succeeded" and wait.status == "skipped" and "continued by the user" in wait.error
    assert checks(runner) == 1 and state.instances["after"].status == "succeeded"
    assert [e.key for e in seen["events"]] == ["ask:wait:poll1"]  # one question for the whole wait
    await replay(history)


def test_poll_is_for_script_steps():
    with pytest.raises(ValueError, match="poll is for script steps"):
        Flow.model_validate({"flow": "x", "steps": [{"id": "a", "harness": "claude-code", "profile": "p", "prompt": "x",
                                                     "poll": {"every": "1h"}}]})
