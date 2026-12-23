"""Flow chaining on the real workflow: FlowWorkflow on a throwaway Temporal dev server with fake storage and
runner, the real follow-up activity (engines/temporal/chain.py), the real relay start and a real event log.
Two test flows follow each other (a -> b -> a -> ...): a cycle in the flow graph, which only the run-time
limits stop. Skipped without a Temporal dev server, like test_retry_session_workflow.py."""

from __future__ import annotations

import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

import myorch.engines.temporal.workflow as wfmod
from myorch.core.chain import ChainLimits, FollowUpRequest, follow_ups
from myorch.core.run import FollowUp
from myorch.engines.temporal import TASK_QUEUE
from myorch.engines.temporal import client as tc
from myorch.engines.temporal.activities import Activities
from myorch.engines.temporal.chain import FollowUpActivities
from myorch.engines.temporal.models import FlowInput
from myorch.engines.temporal.workflow import CHAIN_PATCH, FlowWorkflow
from myorch.flowfile import read_flow_file
from myorch.storage.events import EventLog
from test_retry_session_workflow import Runner, Store, WithoutPatch, client, replay  # noqa: F401

CYCLE = """
flow: {me}
inputs:
  ticket: {{type: ticket, prefix: "T-"}}
  parent: string
defaults: {{parent: ""}}
steps:
  - {{id: s, harness: script, profile: p, prompt: x}}
then:
  - flow: {other}
    inputs: {{ticket: "{{{{inputs.ticket}}}}", parent: "{{{{run.id}}}}"}}
    when: "{when}"
"""


def write_flows(config: Path, when: str = "run.status == 'succeeded'") -> None:
    (config / "flows").mkdir(parents=True, exist_ok=True)
    (config / "flows" / "a.yaml").write_text(CYCLE.format(me="a", other="b", when=when))
    (config / "flows" / "b.yaml").write_text(CYCLE.format(me="b", other="a", when=when))


async def run_chain(client, tmp_path: Path, limits: ChainLimits, when: str = "run.status == 'succeeded'", after=None):
    """Start a on ticket T-1 as alice and wait until the chain stops: returns the event log, the run ids in
    the order they started and their final states. `after(follow, runs, states)` runs before the worker stops."""
    write_flows(tmp_path, when)
    log = EventLog(tmp_path / "events.db")
    acts = Activities(Store(), Runner(), actions=None, events=log)
    follow = FollowUpActivities(client, Store(), tmp_path, tmp_path / "kb", log, limits=limits)
    with ThreadPoolExecutor(max_workers=8) as executor:
        async with Worker(client, task_queue=TASK_QUEUE, workflows=[FlowWorkflow], activities=[*acts.all(), *follow.all()],
                          activity_executor=executor, workflow_runner=UnsandboxedWorkflowRunner()):
            root = await tc.start_run(client, read_flow_file(tmp_path / "flows" / "a.yaml", {"ticket": "1"}), {"ticket": "1"},
                                      "alice", ["alice-gh"], labels=["extra"])
            runs = [root]
            for _ in range(400):  # each run asks for one follow-up: started (a new run) or blocked (the end)
                await tc.wait_result(client, runs[-1])
                outcome = None
                for _ in range(100):
                    outcome = next((e for e in log.read(run_id=runs[-1], limit=1000)
                                    if e.kind in ("chain_started", "chain_blocked")), None)
                    if outcome is not None or when == "false":
                        break
                    await asyncio.sleep(0.05)
                if outcome is None or outcome.kind == "chain_blocked":
                    break
                runs.append(outcome.data["next_run"])
            states = [await tc.wait_result(client, rid) for rid in runs]
            if after is not None:
                await after(follow, runs, states)
            histories = [await client.get_workflow_handle(rid).fetch_history() for rid in runs]
    for h in histories:
        await replay(h)
    return log, runs, states


@pytest.mark.parametrize("limits, started, reason", [
    # a(root) -> b -> a -> b, then a third a in the chain: the root counts as the first a.
    (ChainLimits(), 3, "a already ran 2 time(s) on T-1 in this chain; the limit is 2"),
    (ChainLimits(max_depth=2, max_repeats=10), 2, "the limit is depth 2"),
    (ChainLimits(per_ticket_day=2, max_repeats=10), 2, "2 follow-up run(s) were started for T-1 in the last 24 hours"),
], ids=["repeats", "depth", "ticket-per-day"])
async def test_an_a_b_a_cycle_is_stopped_by_the_limits(client, tmp_path, limits, started, reason):
    log, runs, states = await run_chain(client, tmp_path, limits)
    assert len(runs) == started + 1
    assert [r.split("-")[0] for r in runs] == ["a", "b", "a", "b"][:started + 1]
    blocked = [e for e in log.read(limit=5000) if e.kind == "chain_blocked"]
    assert len(blocked) == 1 and blocked[0].run_id == runs[-1] and reason in blocked[0].data["reason"]
    assert blocked[0].data["chain"] == runs and blocked[0].data["chain_id"] == runs[0]
    assert len([e for e in log.read(limit=5000) if e.kind == "chain_started"]) == started
    # The blocked follow-up is recorded on its parent as well (the run page reads it from the events).
    assert [(f.status, f.flow) for f in states[-1].follow_ups] == [("blocked", "a" if started % 2 else "b")]


async def start_again(follow, runs, states):
    """The activity retried after it had started the follow-up: it finds the run and starts no second one."""
    [req] = follow_ups(states[0])
    assert req.run_id == runs[1]
    again = await follow.start_follow_up(req)
    assert (again.status, again.run_id) == ("started", runs[1])


async def test_follow_ups_inherit_the_initiator_labels_and_their_place_in_the_chain(client, tmp_path):
    log, runs, states = await run_chain(client, tmp_path, ChainLimits(), after=start_again)
    for depth, (rid, st) in enumerate(zip(runs, states)):
        m = st.mandate
        assert (m.initiator, m.initiator_aliases) == ("alice", ["alice-gh"])
        assert m.chain_id == runs[0] and m.depth == depth
        assert m.parent_run == (runs[depth - 1] if depth else "")
        assert m.labels[:2] == ["extra", "T-1"]
        assert m.source == ("" if depth == 0 else f"chain:{runs[depth - 1]}")
        assert st.inputs["ticket"] == "1"
        if depth:
            assert st.inputs["parent"] == runs[depth - 1]
            assert [(f.status, f.run_id) for f in states[depth - 1].follow_ups] == [("started", rid)]
    started = {e.run_id: e.data for e in log.read(limit=5000) if e.kind == "run_started"}
    assert [started[r]["depth"] for r in runs] == [0, 1, 2, 3]
    assert {started[r]["chain_id"] for r in runs} == {runs[0]}


async def test_when_false_starts_nothing(client, tmp_path):
    log, runs, states = await run_chain(client, tmp_path, ChainLimits(), when="false")
    assert len(runs) == 1 and states[0].status == "succeeded" and states[0].follow_ups == []
    assert not [e for e in log.read(limit=5000) if e.kind.startswith("chain_")]


async def test_failed_start_projection_cannot_admit_another_child(client, tmp_path, monkeypatch):
    write_flows(tmp_path)
    log = EventLog(tmp_path / "events.db")
    append = log.append
    failed = []

    def publish(run_id, events):
        if any(kind == "chain_started" for _, kind, _, _ in events):
            failed.append(run_id)
            raise ApplicationError("projection failed", non_retryable=True)
        return append(run_id, events)

    monkeypatch.setattr(log, "append", publish)
    acts = Activities(Store(), Runner(), actions=None, events=log)
    follow = FollowUpActivities(client, Store(), tmp_path, tmp_path / "kb", log, ChainLimits(per_ticket_day=1))
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with Worker(client, task_queue=TASK_QUEUE, workflows=[FlowWorkflow], activities=[*acts.all(), *follow.all()],
                          activity_executor=executor, workflow_runner=UnsandboxedWorkflowRunner()):
            root = await tc.start_run(client, read_flow_file(tmp_path / "flows" / "a.yaml", {"ticket": "1"}),
                                      {"ticket": "1"})
            state = await tc.wait_result(client, root)
            child = await tc.wait_result(client, state.follow_ups[0].run_id)
    assert failed == [root] and not log.read_kind("chain_started")
    assert child.follow_ups[0].status == "blocked" and "24 hours" in child.follow_ups[0].reason


async def test_default_ticket_limits_actual_children_and_survives_child_only_import(client, tmp_path, monkeypatch):
    flows = tmp_path / "flows"
    flows.mkdir()
    step = "steps:\n  - {id: s, harness: script, profile: p, prompt: x}\n"
    (flows / "a.yaml").write_text("flow: a\nthen: [{flow: b}]\n" + step)
    (flows / "b.yaml").write_text("flow: b\ninputs: {ticket: {type: ticket, prefix: MD-, default: 77}}\n" + step)
    log = EventLog(tmp_path / "events.db")
    acts = Activities(Store(), Runner(), actions=None, events=log)
    limits = ChainLimits(per_ticket_day=1)
    follow = FollowUpActivities(client, Store(), tmp_path, tmp_path / "kb", log, limits)
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with Worker(client, task_queue=TASK_QUEUE, workflows=[FlowWorkflow], activities=[*acts.all(), *follow.all()],
                          activity_executor=executor, workflow_runner=UnsandboxedWorkflowRunner()):
            roots = await asyncio.gather(*(tc.start_run(client, read_flow_file(flows / "a.yaml"), {}) for _ in range(2)))
            parents = await asyncio.gather(*(tc.wait_result(client, rid) for rid in roots))
            assert sorted(p.follow_ups[0].status for p in parents) == ["blocked", "started"]
            parent = next(p for p in parents if p.follow_ups[0].status == "started")
            child = parent.follow_ups[0].run_id
            state = await tc.wait_result(client, child)
            assert state.inputs["ticket"] == "77" and state.mandate.labels == ["MD-77"]
            assert follow.quota.get(child).ticket == "MD-77"
    for _ in range(100):
        visible = {r.id async for r in client.list_workflows()}
        if visible == {*roots, child}:
            break
        await asyncio.sleep(0.05)
    assert visible == {*roots, child}
    req, = follow_ups(parent)
    other = req.model_copy(update={"run_id": "b-99999999", "parent_run": "other", "chain_id": "other"})
    original = client.list_workflows

    async def only_child(query):
        async for run in original(query):
            if run.id == child:
                yield run

    for mode in ("child", "both", "stale"):
        db = EventLog(tmp_path / f"{mode}.db")
        if mode == "stale":
            db.append(parent.run_id, [("old", "chain_started", "", dict(
                next_run=child, chain_id=req.chain_id, flow="b", ticket="", parent_flow="a", parent_ticket=""))])
        with monkeypatch.context() as m:
            if mode == "child":
                m.setattr(client, "list_workflows", only_child)
            for scan in range(2):
                upgraded = FollowUpActivities(client, Store(), tmp_path, tmp_path / "kb", db, limits)
                if scan:
                    with db._db() as conn:
                        conn.execute("UPDATE chain_history_import SET complete=1")
                    assert upgraded.quota.needs_import()
                await upgraded.import_history()
                assert not upgraded.quota.needs_import()
                assert upgraded.quota.get(child).ticket == "MD-77"
                assert (await upgraded.start_follow_up(other)).status == "blocked"
                with db._db() as conn:
                    assert conn.execute("SELECT count(*) FROM chain_quota").fetchone() == (1,)


async def test_only_legacy_child_visible_resolves_defaults_from_frozen_yaml(client, tmp_path):
    write_flows(tmp_path)
    req = FollowUpRequest(index=0, resume=0, run_id="b-11111111", flow="b", inputs={"ticket": "1"},
                          parent_run="a-other", parent_flow="a", chain_id="a-other", depth=1, initiator="alice")
    old = FlowInput(flow_yaml="""
flow: b
inputs: {ticket: {type: ticket, prefix: T-, default: 1}}
steps:
  - {id: s, harness: script, profile: p, prompt: x}
""", parent_run="a-old", chain_id="a-old", depth=1, labels=["MD-88"])
    child = "b-00000000"
    await client.start_workflow(FlowWorkflow.run, old, id=child, task_queue=TASK_QUEUE)
    for _ in range(100):
        if child in [r.id async for r in client.list_workflows()]:
            break
        await asyncio.sleep(0.05)
    log = EventLog(tmp_path / "events.db")
    follow = FollowUpActivities(client, Store(), tmp_path, tmp_path / "kb", log, ChainLimits(per_ticket_day=1))
    await follow.import_history()
    assert follow.quota.get(child).ticket == "T-1"
    assert (await follow.start_follow_up(req)).status == "blocked"


@pytest.mark.parametrize("version,old_ticket", [(1, ""), (2, "MD-10")])
async def test_upgrade_holds_old_sender_until_late_child_input_is_known(client, tmp_path, version, old_ticket):
    write_flows(tmp_path)
    yaml = """
flow: b
inputs: {ticket: {type: ticket, prefix: MD-, default: 77, labels: false}}
steps:
  - {id: s, harness: script, profile: p, prompt: x}
"""
    (tmp_path / "flows/b.yaml").write_text(yaml)
    log = EventLog(tmp_path / "events.db")
    limits = ChainLimits(per_ticket_day=1)
    old = FollowUpActivities(client, Store(), tmp_path, tmp_path / "kb", log, limits)
    req = FollowUpRequest(index=0, resume=0, run_id="b-11111111", flow="b", inputs={}, parent_run="a-old",
                          parent_flow="a", chain_id="a-old", depth=1, initiator="alice")
    claim, _, _ = old.quota.reserve(req, old_ticket, limits)
    old.quota.begin_send(claim)
    # Reproduce the completed old scan and on-disk sending row, including v1's absent flag.
    with log._db() as db:
        db.execute("UPDATE chain_quota SET data=json_remove(data,'$.ticket_version')")
        if version == 1:
            db.execute("UPDATE chain_quota SET data=json_remove(data,'$.unresolved')")
        db.execute("INSERT INTO chain_history_import VALUES (?)", (version,))
    follow = FollowUpActivities(client, Store(), tmp_path, tmp_path / "kb", log, limits)
    await follow.import_history()
    await follow.reconcile()
    other = req.model_copy(update={"run_id": "b-22222222", "chain_id": "a-other", "parent_run": "a-other"})
    follow.quota.confirm(claim, 1)  # an old reply is not evidence of its final ticket
    assert follow.quota.get(req.run_id).unresolved
    assert (await follow.start_follow_up(other)).status == "blocked"
    assert await follow._started_at(other.run_id) is None
    await client.start_workflow(FlowWorkflow.run, FlowInput(flow_yaml=yaml, parent_run=req.parent_run,
                                chain_id=req.chain_id, depth=1, labels=["MD-10"]), id=req.run_id, task_queue=TASK_QUEUE)
    await follow.reconcile()
    recovered = follow.quota.get(req.run_id)
    assert (recovered.state, recovered.ticket, recovered.unresolved) == ("started", "MD-77", False)
    assert "24 hours" in (await follow.start_follow_up(other)).reason
    assert await follow._started_at(other.run_id) is None
    different = other.model_copy(update={"run_id": "b-33333333", "inputs": {"ticket": "78"}})
    assert (await follow.start_follow_up(different)).status == "started"


async def test_child_only_chain_waits_for_root_then_counts_it(client, tmp_path):
    write_flows(tmp_path)
    root, child = "a-11111111", "b-22222222"
    inputs = {"ticket": "1"}
    await tc.start_run(client, read_flow_file(tmp_path / "flows/b.yaml", inputs), inputs,
                       run_id=child, parent_run=root, chain_id=root, depth=1)
    for _ in range(100):
        if child in [r.id async for r in client.list_workflows()]:
            break
        await asyncio.sleep(0.05)
    log = EventLog(tmp_path / "events.db")
    follow = FollowUpActivities(client, Store(), tmp_path, tmp_path / "kb", log, ChainLimits(max_repeats=1))
    await follow.import_history()
    await follow.reconcile()
    back = FollowUpRequest(index=0, resume=0, run_id="a-33333333", flow="a", inputs=inputs, parent_run=child,
                           parent_flow="b", parent_ticket="T-1", chain_id=root, depth=2, initiator="alice")
    assert "incomplete chain" in (await follow.start_follow_up(back)).reason
    assert await follow._started_at(back.run_id) is None
    unrelated = back.model_copy(update={"run_id": "a-55555555", "chain_id": "other", "parent_run": "other", "depth": 1})
    assert (await follow.start_follow_up(unrelated)).status == "started"
    await tc.start_run(client, read_flow_file(tmp_path / "flows/a.yaml", inputs), inputs, run_id=root)
    await follow.reconcile()
    assert "a already ran 1" in (await follow.start_follow_up(back)).reason
    assert await follow._started_at(back.run_id) is None
    different = back.model_copy(update={"run_id": "a-44444444", "inputs": {"ticket": "2"}})
    assert (await follow.start_follow_up(different)).status == "started"


@pytest.mark.parametrize("staged", [False, True], ids=["all-at-once", "one-hop-at-a-time"])
async def test_leaf_only_import_recovers_every_ancestor_once(client, tmp_path, monkeypatch, staged):
    write_flows(tmp_path)
    log = EventLog(tmp_path / "events.db")
    limits = ChainLimits(max_repeats=1, per_ticket_day=1)
    root, middle, leaf = "a-11111111", "b-22222222", "c-33333333"

    async def expose(run, parent, depth, ticket):
        yaml = CYCLE.format(me=run[0], other="a", when="false")
        await tc.start_run(client, yaml, {"ticket": ticket}, run_id=run, parent_run=parent, chain_id=root, depth=depth)

    async def restart():
        worker = FollowUpActivities(client, Store(), tmp_path, tmp_path / "kb", log, limits)
        await worker.import_history()
        await worker.reconcile()
        return worker

    await expose(leaf, middle, 2, "3")
    for _ in range(100):
        if leaf in [r.id async for r in client.list_workflows()]:
            break
        await asyncio.sleep(0.05)
    original = client.list_workflows

    async def leaf_only(query):
        # Even after recovery the visibility index lags: only direct ancestor reads can fill the gaps.
        async for run in original(query):
            if run.id == leaf:
                yield run

    monkeypatch.setattr(client, "list_workflows", leaf_only)
    next_hop = FollowUpRequest(index=0, resume=0, run_id="a-44444444", flow="a", inputs={"ticket": "4"},
                               parent_run=leaf, parent_flow="c", parent_ticket="T-3", chain_id=root,
                               depth=3, initiator="alice")
    other = next_hop.model_copy(update={"run_id": "a-55555555", "chain_id": "other", "parent_run": "other",
                                        "inputs": {"ticket": "2"}, "depth": 1})
    worker = await restart()
    assert worker.quota.needs_import() and worker.quota.get(middle) is None
    assert (await worker.start_follow_up(other)).status == "blocked"
    assert (await worker.start_follow_up(next_hop)).status == "blocked"
    assert await worker._started_at(other.run_id) is None
    if not staged:
        # v3 could persist just the copied fields and a completion marker, without b's own charge.
        worker.quota.restore_parent(middle, root, "b", "T-2")
        with log._db() as db:
            db.execute("INSERT INTO chain_history_import VALUES (3)")
        worker = await restart()
        assert worker.quota.needs_import()
        assert (await worker.start_follow_up(other)).status == "blocked"
    await expose(middle, root, 1, "2")
    if staged:
        worker = await restart()
        assert worker.quota.needs_import() and worker.quota.get(middle).ticket == "T-2"
        assert "24 hours" in (await worker.start_follow_up(other)).reason
        assert (await worker.start_follow_up(next_hop)).status == "blocked"
    await expose(root, "", 0, "1")
    for _ in range(3):
        worker = await restart()
        assert not worker.quota.needs_import()
        assert worker.quota.get(root) is None
        assert "24 hours" in (await worker.start_follow_up(other)).reason
        with log._db() as db:
            assert db.execute("SELECT child,ticket FROM chain_quota ORDER BY child").fetchall() == [
                (middle, "T-2"), (leaf, "T-3")]
    assert await worker._started_at(other.run_id) is None
    assert (await worker.start_follow_up(next_hop)).status == "started"
    assert await worker._started_at(next_hop.run_id) is not None


@pytest.mark.parametrize("late", [False, True])
async def test_cutover_inherits_unpublished_child_and_replays_legacy_activity(client, tmp_path, late):
    write_flows(tmp_path)
    log = EventLog(tmp_path / "old.db")
    acts = Activities(Store(), Runner(), actions=None, events=log)
    launched, finish = asyncio.Event(), asyncio.Event()
    requests = []

    @activity.defn(name="start_follow_up")
    async def legacy(req: FollowUpRequest) -> FollowUp:
        requests.append(req)
        if req.depth == 1:
            if late:
                launched.set()
                await finish.wait()
            await tc.start_run(client, read_flow_file(tmp_path / "flows" / "b.yaml", req.inputs), req.inputs,
                               run_id=req.run_id, parent_run=req.parent_run, chain_id=req.chain_id, depth=req.depth)
            launched.set()
            await finish.wait()
        return FollowUp(index=req.index, resume=req.resume, flow=req.flow, depth=req.depth, chain_id=req.chain_id,
                        status="started" if req.depth == 1 else "blocked", run_id=req.run_id, ticket="T-1")

    def upgraded(name):
        return FollowUpActivities(client, Store(), tmp_path, tmp_path / "kb", EventLog(tmp_path / name),
                                  limits=ChainLimits(per_ticket_day=1))

    with ThreadPoolExecutor(max_workers=4) as executor:
        async with Worker(client, task_queue=TASK_QUEUE, workflows=[FlowWorkflow], activities=[*acts.all(), legacy],
                          activity_executor=executor, workflow_runner=UnsandboxedWorkflowRunner()):
            root = await tc.start_run(client, read_flow_file(tmp_path / "flows" / "a.yaml", {"ticket": "1"}),
                                      {"ticket": "1"})
            try:
                await asyncio.wait_for(launched.wait(), 15)
                during = upgraded("during.db")
                await during.import_history()
                assert during.quota.get(requests[0].run_id).state == ("sending" if late else "started")
                other = requests[0].model_copy(update={"run_id": "b-99999999", "chain_id": "another"})
                assert (await during.start_follow_up(other)).status == "blocked"
            finally:
                finish.set()
            await tc.wait_result(client, root)
            await tc.wait_result(client, requests[0].run_id)
            await during.reconcile()
            assert during.quota.get(requests[0].run_id).state == "started"
            history = await client.get_workflow_handle(root).fetch_history()
    after = upgraded("after.db")
    await after.import_history()
    assert after.quota.get(requests[0].run_id).ticket == "T-1"
    assert not after.quota.needs_import()
    await replay(history)


async def test_a_run_recorded_before_chaining_replays(client, tmp_path, monkeypatch):
    """A history from before the change has no start_follow_up at the end: it ends the old way and still
    replays with the new code (which then also starts nothing)."""
    monkeypatch.setattr(wfmod, "workflow", WithoutPatch(wfmod.workflow, CHAIN_PATCH))
    write_flows(tmp_path)
    log = EventLog(tmp_path / "events.db")
    queue = f"q-{uuid.uuid4().hex[:8]}"
    acts = Activities(Store(), Runner(), actions=None, events=log)
    with ThreadPoolExecutor(max_workers=4) as executor:
        async with Worker(client, task_queue=queue, workflows=[FlowWorkflow], activities=acts.all(),
                          activity_executor=executor, workflow_runner=UnsandboxedWorkflowRunner()):
            h = await client.start_workflow(
                FlowWorkflow.run, FlowInput(flow_yaml=read_flow_file(tmp_path / "flows" / "a.yaml", {"ticket": "1"}),
                                            inputs={"ticket": "1"}),
                id=f"a-{uuid.uuid4().hex[:8]}", task_queue=queue)
            state = await h.result()
            history = await h.fetch_history()
    assert state.status == "succeeded" and state.follow_ups == []
    assert not [e for e in log.read(limit=5000) if e.kind.startswith("chain_")]
    monkeypatch.undo()
    await replay(history)
