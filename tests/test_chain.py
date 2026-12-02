"""Flow chaining without an engine (core/chain.py): `then:` validation, which follow-ups a finished run asks
for, the chain limits, and the events. The workflow side is in test_chain_workflow.py."""

from __future__ import annotations

import pytest

from myorch.core.chain import ChainLimits, FollowUpRequest, check, child_run_id, follow_ups, limits_from, run_ticket
from myorch.core.events import derive_events
from myorch.core.flow import Flow, load_flow
from myorch.core.manifest import Manifest
from myorch.core.run import FollowUp, Mandate, RunState
from myorch.flowfile import flow_named, read_flow_file

FLOW = """
flow: plan
inputs:
  ticket: {type: ticket, prefix: "T-"}
  note: string
defaults: {note: ""}
steps:
  - {id: s, harness: script, profile: p, prompt: x, outputs: {count: n}}
then:
  - flow: verify
    inputs: {ticket: "{{inputs.ticket}}", plan_run: "{{run.id}}", n: "{{steps.s.outputs.count}}"}
"""


def finished(flow: str = FLOW, status: str = "succeeded", outputs: dict | None = None, mandate: Mandate | None = None) -> RunState:
    state = RunState.create("plan-00000001", flow, {"ticket": "7"})
    inst = state.instances["s"]
    inst.status = "succeeded" if status != "failed" else "failed"
    inst.manifest = Manifest(step_id="s", outputs={"count": 3} if outputs is None else outputs)
    state.plan()
    if status == "cancelled":
        state.cancel()
    state.mandate = mandate or Mandate(initiator="alice", initiator_aliases=["alice-gh"], requested_at="", request={},
                                       flow={}, labels=["T-7", "extra"], chain_id="plan-00000001")
    return state


# ---- the flow file -------------------------------------------------------------------------------

def test_then_is_validated_at_submission():
    load_flow(FLOW)  # inputs, steps and run values all exist
    with pytest.raises(ValueError, match=r"\{\{inputs.nope\}\} names nothing"):
        load_flow(FLOW.replace("{{inputs.ticket}}", "{{inputs.nope}}"))
    with pytest.raises(ValueError, match=r"\{\{steps.gone.outputs.count\}\} names nothing"):
        load_flow(FLOW.replace("steps.s.outputs", "steps.gone.outputs"))
    with pytest.raises(ValueError, match=r"\{\{loop.round\}\} names nothing"):
        load_flow(FLOW.replace("{{run.id}}", "{{loop.round}}"))
    with pytest.raises(ValueError, match="unexpected|expected"):
        load_flow(FLOW + "    when: \"run.status ==\"\n")
    with pytest.raises(ValueError, match="not a flow name"):
        load_flow(FLOW.replace("flow: verify", "flow: ../verify"))
    flow = load_flow(FLOW.replace("{{run.id}}", "{{run.status}}") + "    when: \"run.status == 'failed'\"\n")
    assert flow.then[0].when == "run.status == 'failed'"


def test_a_follow_up_names_a_flow_the_project_can_run(tmp_path):
    (tmp_path / "plan.yaml").write_text(FLOW)
    with pytest.raises(ValueError, match="No flow named verify"):
        read_flow_file(tmp_path / "plan.yaml")
    (tmp_path / "verify.yaml").write_text("flow: verify\nprojects: [other]\nsteps: [{id: a, harness: script, profile: p}]\n")
    with pytest.raises(ValueError, match="No flow named verify for project blog"):
        read_flow_file(tmp_path / "plan.yaml", project={"name": "blog"})
    (tmp_path / "verify-any.yaml").write_text("flow: verify\nsteps: [{id: a, harness: script, profile: p}]\n")
    read_flow_file(tmp_path / "plan.yaml", project={"name": "blog"})
    assert flow_named(tmp_path, "verify", "other").name == "verify.yaml"  # one listing the project comes first
    assert flow_named(tmp_path, "verify", "blog").name == "verify-any.yaml"


# ---- what a finished run asks for ---------------------------------------------------------------

def test_a_succeeded_run_asks_for_its_follow_up_with_rendered_inputs():
    [req] = follow_ups(finished())
    assert isinstance(req, FollowUpRequest)
    assert req.inputs == {"ticket": "7", "plan_run": "plan-00000001", "n": "3"}
    assert (req.flow, req.depth, req.chain_id, req.parent_run, req.parent_flow) == ("verify", 1, "plan-00000001", "plan-00000001", "plan")
    assert (req.initiator, req.initiator_aliases, req.labels) == ("alice", ["alice-gh"], ["T-7", "extra"])
    assert req.parent_ticket == "T-7"
    assert req.run_id == child_run_id("verify", "plan-00000001", 0, 0) and req.run_id.startswith("verify-")


def test_by_default_only_a_succeeded_run_has_follow_ups():
    assert follow_ups(finished(status="failed")) == []
    assert follow_ups(finished(status="cancelled")) == []
    on_failure = FLOW + "    when: \"run.status == 'failed'\"\n"
    assert follow_ups(finished(on_failure)) == []
    assert len(follow_ups(finished(on_failure, status="failed"))) == 1
    always = FLOW + "    when: \"true\"\n"
    assert follow_ups(finished(always, status="cancelled")) == []  # a person stopped it: nothing follows


def test_when_false_starts_nothing():
    assert follow_ups(finished(FLOW + "    when: \"steps.s.outputs.count > 5\"\n")) == []
    assert len(follow_ups(finished(FLOW + "    when: \"steps.s.outputs.count > 2\"\n"))) == 1


def test_inputs_that_do_not_render_block_the_follow_up():
    [blocked] = follow_ups(finished(outputs={}))  # the step gave no count
    assert isinstance(blocked, FollowUp) and blocked.status == "blocked" and "do not render" in blocked.reason


def test_a_follow_up_of_a_follow_up_goes_one_deeper_in_the_same_chain():
    m = Mandate(initiator="alice", requested_at="", request={}, flow={}, parent_run="x-1", chain_id="root-1", depth=2)
    [req] = follow_ups(finished(mandate=m))
    assert (req.chain_id, req.depth) == ("root-1", 3)
    old = Mandate(initiator="alice", requested_at="", request={}, flow={})  # written before chaining
    [req] = follow_ups(finished(mandate=old))
    assert (req.chain_id, req.depth) == ("plan-00000001", 1)


def test_run_ticket():
    declared = {"ticket": {"type": "ticket", "prefix": "MD-"}, "tickets": "string"}
    assert run_ticket(declared, {"ticket": "18700"}, ["MD-1"]) == "MD-18700"
    assert run_ticket(declared, {"ticket": "MD-18700"}, []) == "MD-18700"
    assert run_ticket(declared, {"ticket": ""}, ["extra", "MD-1"]) == "MD-1"
    assert run_ticket(declared, {}, ["extra"]) == ""


# ---- the limits ---------------------------------------------------------------------------------

def req(flow="a", parent="root", parent_flow="a", depth=1, chain="root", ticket="T-1") -> FollowUpRequest:
    return FollowUpRequest(index=0, resume=0, run_id="x", flow=flow, inputs={}, parent_run=parent, parent_flow=parent_flow,
                           parent_ticket=ticket, chain_id=chain, depth=depth, initiator="alice")


def hop(parent, child, flow, parent_flow, chain="root", ticket="T-1", at=1000.0):
    return (parent, at, {"chain_id": chain, "next_run": child, "flow": flow, "ticket": ticket,
                         "parent_flow": parent_flow, "parent_ticket": ticket})


def test_the_same_flow_and_ticket_runs_at_most_twice_in_a_chain():
    limits = ChainLimits()
    # root a -> b1 -> a2 -> b2: a third a is blocked; the root counts as the first a.
    history = [hop("root", "b1", "b", "a"), hop("b1", "a2", "a", "b"), hop("a2", "b2", "b", "a")]
    assert check(limits, req("b", "root", "a"), "T-1", [], 2000) == ("", ["root"])
    assert check(limits, req("a", "b1", "b", 2), "T-1", history[:1], 2000)[0] == ""
    reason, chain = check(limits, req("a", "b2", "b", 4), "T-1", history, 2000)
    assert "a already ran 2 time(s) on T-1 in this chain; the limit is 2" in reason
    assert chain == ["root", "b1", "a2", "b2"]
    assert check(limits, req("a", "b2", "b", 4), "T-2", history, 2000)[0] == ""  # another ticket
    other = [hop(p, c, f, pf, chain="other") for p, c, f, pf in [("root", "b1", "b", "a")]]
    assert check(limits, req("b", "root", "a"), "T-1", other, 2000)[0] == ""  # another chain


def test_the_depth_limit():
    limits = ChainLimits(max_depth=5)
    assert check(limits, req("f", depth=5), "", [], 0)[0] == ""
    reason, _ = check(limits, req("g", depth=6), "", [], 0)
    assert "depth 6" in reason and "the limit is depth 5" in reason and "MYORCH_CHAIN_MAX_DEPTH" in reason


def test_a_ticket_gets_at_most_n_follow_ups_in_24_hours_across_chains():
    limits = ChainLimits(per_ticket_day=6)
    now = 100000.0
    history = [hop(f"r{i}", f"c{i}", "b", "a", chain=f"chain{i}", at=now - 3600 * i) for i in range(6)]
    reason, _ = check(limits, req("b", chain="new", parent="new"), "T-1", history, now)
    assert "6 follow-up run(s) were started for T-1 in the last 24 hours; the limit is 6" in reason
    old = history[:5] + [hop("r9", "c9", "b", "a", chain="chain9", at=now - 86400 - 1)]  # one is older than a day
    assert check(limits, req("b", chain="new", parent="new"), "T-1", old, now)[0] == ""
    assert check(limits, req("b", chain="new", parent="new"), "", history, now)[0] == ""  # no ticket: no ticket limit


def test_limits_from_the_environment():
    assert limits_from({}) == ChainLimits(max_depth=5, max_repeats=2, per_ticket_day=6)
    assert limits_from({"MYORCH_CHAIN_MAX_DEPTH": "3", "MYORCH_CHAIN_PER_TICKET_DAY": " "}) == ChainLimits(max_depth=3)
    with pytest.raises(ValueError, match="MYORCH_CHAIN_MAX_REPEATS='two'"):
        limits_from({"MYORCH_CHAIN_MAX_REPEATS": "two"})
    with pytest.raises(ValueError, match="chain limits"):
        limits_from({"MYORCH_CHAIN_MAX_REPEATS": "0"})


# ---- events -------------------------------------------------------------------------------------

def test_follow_ups_are_published_after_run_finished():
    state = finished()
    state.follow_ups = [FollowUp(index=0, flow="verify", status="started", run_id="verify-1", ticket="T-7", depth=1,
                                 chain_id="plan-00000001"),
                        FollowUp(index=1, flow="other", status="blocked", reason="limit", depth=1, chain_id="plan-00000001",
                                 chain=["plan-00000001"])]
    events = derive_events(state, finished=True, detail=True)
    kinds = [e.kind for e in events]
    assert kinds[-3:] == ["run_finished", "chain_started", "chain_blocked"]
    started, blocked = events[-2:]
    assert started.key == "chain:0:0" and started.data["next_run"] == "verify-1"
    assert started.data.items() >= {"flow": "verify", "ticket": "T-7", "chain_id": "plan-00000001", "depth": 1,
                                    "parent_flow": "plan", "parent_ticket": "T-7"}.items()
    assert blocked.key == "chain:0:1" and blocked.data["reason"] == "limit" and blocked.data["chain"] == ["plan-00000001"]
    first = events[0]
    assert (first.data["parent_run"], first.data["chain_id"], first.data["depth"]) == ("", "plan-00000001", 0)


def test_flows_without_then_are_unchanged():
    assert Flow.model_validate({"flow": "x", "steps": [{"id": "a", "harness": "script", "profile": "p"}]}).then == []
