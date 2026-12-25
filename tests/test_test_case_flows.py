"""The test-case flows' shape per project: the Jira write-back and bug filing exist only with project.jira.write.
And round 1's answers gate: a plan with blocking questions waits for answers and is updated with them."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from myorch.core import inputs as fi
from myorch.core.expr import evaluate
from myorch.core.flow import Loop, Step, load_flow, render_template
from myorch.core.manifest import Manifest
from myorch.core.run import RunState, StartInstance
from myorch.flowfile import find_flow, flow_inputs, flow_named, read_flow_file

REPO = Path(__file__).resolve().parent.parent
VERIFY = REPO / "flows" / "test-case-verify.yaml"
PLAN = REPO / "flows" / "test-case-plan.yaml"
INPUTS = {"ticket": "1", "plan_run": "test-case-plan-00000000"}
PROJECT = {"name": "p", "repo": "o/r", "base": "master", "image": "img", "branch": "myorch/{{run.id}}",
           "jira": {"url": "https://jira.example.com", "key": "MD", "auth": "basic", "email": "qa@example.com"},
           "identity": {"account": "bot", "git_name": "bot", "git_email": "b@x"},
           "providers": {"github": "gh", "jira": "jira-read"}, "repo_docs": [], "conventions": ""}
WRITE_STEPS = ["writeback-base", "writeback-draft", "writeback-preview", "writeback-approval", "jira-write-description",
               "bug-translate", "bugs-approval", "jira-create-bugs"]


def verify(project: dict):
    return load_flow(read_flow_file(VERIFY, INPUTS, project))


def item(flow, item_id: str):
    return next(i for i in flow.steps if i.id == item_id)


def test_verified_entries_are_independent_and_keep_the_original_developer_and_static_review():
    flows = REPO / "flows"
    # The original entry is still there by name. (Not by role: find_flow takes the first qa file by name, and the
    # CK flows are named to sort CK1, CK3, CK4 first; nothing starts a qa flow by its role.)
    assert flow_named(flows, "test-case-plan", "p") == PLAN
    assert find_flow(flows, "development", "p") == flows / "ck2-development.yaml"
    project = {**PROJECT, "jira": {**PROJECT["jira"], "write": True}}
    ra, plan, check = [
        load_flow(read_flow_file(flow_named(flows, name, "p"), {}, project))
        for name in ("ck1-ra-verify", "ck3-test-case-plan", "ck4-test-case-verify")
    ]
    for flow in (ra, plan, check):
        assert not flow.then
        assert not any(step.profile == "ticket-write" for step in flow.all_steps())
        assert [s.id for s in flow.all_steps() if s.approval] == (["ra-release"] if flow is ra else [])
    assert item(plan, "baseline").observe_runs == "{{inputs.ra_run}}"
    assert item(plan, "plan").needs == ["baseline"]
    assert item(check, "round1").observe_runs == "{{inputs.plan_run}}"
    assert item(check, "evidence").needs == ["judge"]
    original = verify(project)
    for name in ("crosscheck", "prosecution", "defense", "collect", "judge"):
        assert item(check, name).prompt == item(original, name).prompt
        assert item(check, name).check == item(original, name).check
    assert item(check, "judge").prompt.strip() == "{{steps.briefs.outputs.judge}}"


@pytest.mark.parametrize("invalid,expected", [
    ("crosscheck", ["crosscheck"]),
    ("judge", ["crosscheck", "judge"]),
    ("", ["crosscheck", "judge", "evidence plan-sha " + "b" * 40 + " requirement-sha"]),
])
def test_ck4_evidence_step_cannot_skip_static_checks_on_approval(tmp_path, invalid, expected):
    flow = load_flow(read_flow_file(REPO / "flows/ck4-test-case-verify.yaml", {}, PROJECT))
    ctx = {"steps": {"round1": {"outputs": {"version": "plan-sha", "requirement": "requirement-sha"}},
                     "briefs": {"outputs": {"commit": "b" * 40}}}}
    script = render_template(item(flow, "evidence").prompt, ctx).replace("/sandbox/out/", f"{tmp_path}/")
    tools = tmp_path / "project/qa/bin"
    tools.mkdir(parents=True)
    (tools / "check.mjs").write_text("""
import fs from 'node:fs';
const [, , step, dir] = process.argv;
fs.appendFileSync(`${dir}/log`, `${step}\\n`);
if (step === process.env.INVALID) process.exit(1);
""")
    (tools / "verified.py").write_text("""
import os, sys
with open(os.environ['MYORCH_WORKSPACE'] + '/docs/qa/log', 'a') as log:
    print(*sys.argv[1:], file=log)
print('{"status":"ok","outputs":{"verdict":"BLOCKED","proceed":false}}')
""")
    docs = tmp_path / "docs/qa"
    docs.mkdir(parents=True)
    (docs / "approval.json").write_text('{"approved":true}')
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                            env={**os.environ, "MYORCH_WORKSPACE": str(tmp_path), "INVALID": invalid})
    assert (docs / "log").read_text().splitlines() == expected
    manifest = tmp_path / "manifest.json"
    if invalid:
        assert result.returncode != 0 and not manifest.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads(manifest.read_text())["outputs"] == {"verdict": "BLOCKED", "proceed": False}


@pytest.mark.parametrize("name,missing", [
    ("ck1-ra-verify", "ticket"),
    ("ck3-test-case-plan", "ra_run"),
    ("ck4-test-case-verify", "plan_run"),
])
def test_verified_entry_requires_its_source_but_not_execution_evidence(name, missing):
    declared = flow_inputs(REPO / "flows" / f"{name}.yaml", PROJECT)
    values = {k: "1" for k in declared if k != "evidence"}
    fi.check(declared, values)
    del values[missing]
    with pytest.raises(ValueError, match=declared[missing]["label"]):
        fi.check(declared, values)


def test_without_jira_write_the_flow_is_round_two_and_the_outcome():
    f = verify(PROJECT)
    ids = [i.id for i in f.steps]
    assert not set(WRITE_STEPS) & set(ids)
    assert ids[-3:] == ["feedback-loop", "pm-answers", "outcome"]
    assert item(f, "outcome").needs == ["pm-answers"]  # inherits the needs of the removed write steps
    assert "ticket-write" not in {getattr(i, "profile", None) for i in f.steps}


def test_with_jira_write_the_write_steps_come_after_round_two():
    f = verify({**PROJECT, "jira": {**PROJECT["jira"], "write": True}})
    ids = [i.id for i in f.steps]
    assert ids[ids.index("pm-answers") + 1:] == WRITE_STEPS + ["outcome"]
    assert item(f, "bug-translate").needs == ["pm-answers"]  # the drafts after the PM's answers updated them
    assert item(f, "outcome").needs == ["jira-write-description", "jira-create-bugs"]
    # the description write-back starts from what the PM answers gate saved, after it
    assert item(f, "writeback-base").needs == ["pm-answers"]
    assert all("steps.writeback-base.outputs.answered > 0" in item(f, s).when
               for s in ("writeback-draft", "writeback-preview", "writeback-approval", "jira-write-description"))
    # only the two deterministic write scripts get the write profile; the agents get no tools but Write
    writers = sorted(i.id for i in f.steps if isinstance(i, Step) and i.profile == "ticket-write")
    assert writers == ["jira-create-bugs", "jira-write-description"]
    assert all(i.harness == "script" for i in f.steps if isinstance(i, Step) and i.profile == "ticket-write")
    loop = item(f, "bug-translate")
    assert isinstance(loop, Loop) and [s.id for s in loop.steps] == ["bugs-brief", "bugs-translate", "bugs-preview"]
    agents = [item(f, "writeback-draft"), loop.steps[1]]
    assert all(a.harness == "claude-code" and a.tools == ["Write"] and a.knowledge is False for a in agents)
    assert not loop.steps[0].shared and item(f, "outcome").shared == ["qa"]
    # the approvals: the bugs' sends change requests back into the translation loop; each write is for its subject
    assert item(f, "bugs-approval").approval.changes.loop == "bug-translate"
    assert "{{approvals.bugs-approval.subject}}" in item(f, "jira-create-bugs").prompt
    # writes never retried by the platform
    assert item(f, "writeback-approval").approval.changes is None
    assert "{{approvals.writeback-approval.subject}}" in item(f, "jira-write-description").prompt
    assert all(item(f, s).limits.retries == 0 for s in ("jira-write-description", "jira-create-bugs"))


def test_a_replay_never_writes():
    f = verify({**PROJECT, "jira": {**PROJECT["jira"], "write": True}})
    replay = {"inputs": {"replay": "1"}, "steps": {"check-feedback": {"outputs": {"bug_drafts": 2, "pm_questions": 2}},
                                                   "pm-answers": {"outputs": {"answered": 2}},
                                                   "writeback-base": {"outputs": {"answered": 2}},
                                                   "bugs-preview": {"outputs": {"bugs": 2}}}}
    live = {**replay, "inputs": {"replay": ""}}
    for step_id in WRITE_STEPS:
        when = item(f, step_id).when
        assert when and not evaluate(when, replay) and evaluate(when, live), step_id
    gate = item(f, "pm-answers").approval  # the PM answers gate never opens in a replay
    assert not evaluate(gate.when, replay) and evaluate(gate.when, live)


# ---- test-case-plan: the plan-answers gate -------------------------------------------------------------------

QUESTIONS = [
    {"id": "Q1", "text": "排除 dormant：两个来源（A）还是只有 line build（B）？", "blocking": True,
     "refs": {"来源": "scope.md:85", "选项": "A / B", "plan 默认": "A：两个来源都不返回", "影响的用例": "5.1"}, "detail": "**plan 默认**：A", "answer": ""},
    {"id": "Q2", "text": "Wonder Café 的 concept id？", "blocking": True, "refs": {"来源": "scope.md:86"}, "answer": ""},
]


def plan_run(**inputs) -> RunState:
    inputs = {"ticket": "1", **inputs}
    return RunState.create("r1", read_flow_file(PLAN, inputs, PROJECT), inputs, project=PROJECT)


def advance(state: RunState, outputs: dict[str, dict] | None = None) -> list[str]:
    """Run the flow as far as it goes without a person: every started step succeeds, with the outputs given per step
    id. Returns the instances that ran, in order. Stops at a gate that needs someone (left pending)."""
    ran: list[str] = []
    while True:
        todo = [a.instance_id for a in state.plan() if isinstance(a, StartInstance)]
        todo = [i for i in todo if not (state.step_of(i).approval and state.approvals_required(i) > 0)]
        if not todo:
            return ran
        for iid in todo:
            inst = state.instances[iid]
            inst.status = "succeeded"
            inst.manifest = Manifest(step_id=iid, outputs=(outputs or {}).get(inst.step_id, {}))
            ran.append(iid)


def checked(blocking: list[dict]) -> dict[str, dict]:
    return {"check-plan": {"scenarios": 20, "blocking_questions": len(blocking), "questions": blocking}}


def test_plan_without_blocking_questions_never_stops_at_the_gate():
    s = plan_run()
    assert advance(s, checked([])) == ["requirement", "snapshot", "briefs", "plan.r1", "check-plan.r1", "plan-answers"]
    assert s.instances["replay"].status == s.instances["take-over"].status == "skipped"
    assert s.instances["apply-answers.r1"].status == "skipped" and "replan.r1" in s.instances and s.instances["replan.r1"].status == "skipped"
    assert s.approvals_required("plan-answers") == 0 and s.questions == {}
    s.plan()
    assert s.status == "succeeded"


def test_blocking_questions_wait_for_answers_and_the_answers_update_the_plan():
    s = plan_run()
    assert advance(s, checked(QUESTIONS))[-1] == "check-plan.r1"
    assert s.approvals_required("plan-answers") == 1 and s.status == "running"  # the run is not finished
    s.open_questions("plan-answers")  # what the engine does when the gate opens
    s.instances["plan-answers"].status, s.instances["plan-answers"].approvals_needed = "waiting_approval", 1
    assert [(q.id, q.refs["来源"]) for q in s.questions["plan-answers"]] == [("Q1", "scope.md:85"), ("Q2", "scope.md:86")]
    assert s.questions["plan-answers"][0].refs["plan 默认"] == "A：两个来源都不返回"

    s.record_answer("plan-answers", "Q1", "采用 plan 默认", "ann", "t1")
    assert s.answer_sheet("plan-answers") == [
        {"id": "Q1", "question": QUESTIONS[0]["text"], "answer": "采用 plan 默认", "by": "ann", "at": "t1"}]
    assert s.request_changes("plan-answers", "ann", "Apply the answers to Q1", "t2") == 2
    # round 2: the answers are applied and replan updates the plan; plan itself does not run again
    assert advance(s, checked(QUESTIONS[1:])) == ["apply-answers.r2", "replan.r2", "check-plan.r2"]
    assert s.instances["plan.r2"].status == "skipped" and s.instances["plan.r1"].status == "succeeded"
    assert s.approvals_required("plan-answers") == 1  # Q2 still blocks: the gate asks again
    s.open_questions("plan-answers")
    s.instances["plan-answers"].status, s.instances["plan-answers"].approvals_needed = "waiting_approval", 1
    assert [q.id for q in s.questions["plan-answers"]] == ["Q2"]
    assert s.answers["plan-answers"]["Q1"].answer == "采用 plan 默认"  # kept across the visits

    s.record_answer("plan-answers", "Q2", "QA: 0890e963", "ann", "t3")
    assert [a["id"] for a in s.answer_sheet("plan-answers")] == ["Q2", "Q1"]  # every answer goes back again
    assert s.request_changes("plan-answers", "ann", "Apply the answers to Q2, Q1", "t4") == 3
    assert advance(s, checked([])) == ["apply-answers.r3", "replan.r3", "check-plan.r3", "plan-answers"]
    s.plan()
    assert s.status == "succeeded"  # nothing blocks any more: the gate does not open again


def test_plan_run_takes_over_an_earlier_plan_without_planning_again():
    s = plan_run(plan_run="test-case-plan-00000000")
    assert advance(s, checked(QUESTIONS)) == ["take-over", "briefs", "check-plan.r1"]
    assert all(s.instances[i].status == "skipped" for i in ("requirement", "replay", "snapshot", "plan.r1"))
    assert s.approvals_required("plan-answers") == 1
    f = load_flow(read_flow_file(PLAN, {"ticket": "1"}, PROJECT))
    take = item(f, "take-over")
    assert take.observe_runs == "{{inputs.plan_run}}" and take.harness == "script"
    assert f.inputs["plan_run"]["type"] == "run" and f.inputs["plan_run"]["carry"] == ["ticket"] and f.defaults["plan_run"] == ""


def test_plan_gate_shape_and_no_gate_in_a_replay():
    f = load_flow(read_flow_file(PLAN, {"ticket": "1"}, PROJECT))
    assert [i.id for i in f.steps] == ["requirement", "replay", "snapshot", "take-over", "briefs", "plan-loop", "plan-answers"]
    loop, gate = item(f, "plan-loop"), item(f, "plan-answers").approval
    assert isinstance(loop, Loop) and [s.id for s in loop.steps] == ["apply-answers", "plan", "replan", "revise", "check-plan"]
    assert gate.changes.loop == "plan-loop" and gate.questions.source == "steps.check-plan.outputs.questions"
    assert gate.questions.answers == "docs/qa/phase1/answers.json" and gate.remind_after is None and gate.timeout is None
    # the two planner steps: file tools only, the pack's check with one repair; nothing in the flow can write to Jira
    plan, replan = loop.steps[1], loop.steps[2]
    assert all(a.harness == "claude-code" and a.tools == ["Read", "Grep", "Glob", "Write", "Edit"] and a.knowledge is False for a in (plan, replan))
    assert plan.check.run.endswith("check.mjs plan /sandbox/workspace/docs/qa") and replan.check.run.endswith("check.mjs replan /sandbox/workspace/docs/qa")
    assert "ticket-write" not in {s.profile for s in f.all_steps()}
    blocked = {"steps": {"check-plan": {"outputs": {"blocking_questions": 2}}}}
    assert evaluate(gate.when, {**blocked, "inputs": {"replay": ""}}) and not evaluate(gate.when, {**blocked, "inputs": {"replay": "1"}})
    s = plan_run(replay="1")
    assert advance(s, checked(QUESTIONS)) == ["replay", "snapshot", "briefs", "plan.r1", "check-plan.r1", "plan-answers"]
    s.plan()
    assert s.status == "succeeded"
