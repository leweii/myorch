"""The test-case flows' shape per project: the Jira write-back and bug filing exist only with project.jira.write."""
from pathlib import Path

from myorch.core.expr import evaluate
from myorch.core.flow import Loop, Step, load_flow
from myorch.flowfile import read_flow_file

REPO = Path(__file__).resolve().parent.parent
VERIFY = REPO / "flows" / "test-case-verify.yaml"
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
