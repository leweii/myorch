"""Hand-over documents (flows/lib/handoff-read.yaml, handoff-deliver.yaml) and test-case-plan's cases-review gate:
the scripts against a local origin and a fake gh, the flow's shape per project, and both ways out of the gate."""
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from myorch.core.expr import evaluate
from myorch.core.flow import load_flow, render_template
from myorch.core.manifest import Manifest
from myorch.core.run import ApprovalRecord, RunState, StartInstance
from myorch.core.types import StepKey
from myorch.flowfile import read_flow_file
from myorch.project import Project, github_provider_profile
from myorch.runner.actions import ActionRequest, ActionRunner

ROOT = Path(__file__).resolve().parents[1]
PLAN = ROOT / "flows" / "test-case-plan.yaml"
HANDOFF = {"dir": "myorch", "read_from": "develop", "merge_into": "develop", "open_pr": True}
PROJECT = {"name": "p", "repo": "o/r", "base": "master", "image": "img", "branch": "myorch/{{run.id}}",
           "jira": {"url": "https://jira.example.com", "key": "MD", "auth": "basic", "email": "qa@example.com"},
           "identity": {"account": "bot", "git_name": "bot", "git_email": "b@x"},
           "providers": {"github": "gh", "jira": "jira-read"}, "repo_docs": [], "conventions": "",
           "flows": {"handoff": HANDOFF}}
OFF = {**PROJECT, "flows": {}}
DOC = "# MD-18862 测试用例\n\n| 项 | 内容 |\n|---|---|\n| Ticket | MD-18862 |\n\n## 用例\n\n- expect: 保存成功（需求 AC-1）\n"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def step_of(project: dict, step_id: str):
    flow = load_flow(read_flow_file(PLAN, {"ticket": "18862"}, project))
    return next(s for s in flow.all_steps() if s.id == step_id)


@pytest.fixture
def world(tmp_path):
    """origin with master and develop; a workspace with the approved document; a fake gh that records its calls."""
    origin, seed, ws = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "ws"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(tmp_path, "init", "-q", "-b", "master", str(seed))
    git(seed, "config", "user.name", "t"), git(seed, "config", "user.email", "t@t")
    (seed / "app.txt").write_text("app\n")
    git(seed, "add", "."), git(seed, "commit", "-qm", "init"), git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "-q", "origin", "master")
    git(seed, "checkout", "-qb", "develop")
    (seed / "dev.txt").write_text("dev\n")
    git(seed, "add", "."), git(seed, "commit", "-qm", "dev"), git(seed, "push", "-q", "origin", "develop")
    (ws / "docs" / "handoff" / "out").mkdir(parents=True)
    (ws / "docs" / "handoff" / "out" / "02-test-cases.md").write_text(DOC, encoding="utf-8")
    out, bin_, calls = tmp_path / "out", tmp_path / "bin", tmp_path / "calls.jsonl"
    out.mkdir(), bin_.mkdir()
    (bin_ / "gh").write_text(f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[2:]
body = sys.stdin.read() if "--input" in args else ""
open({str(calls)!r}, "a").write(json.dumps({{"args": args, "body": json.loads(body) if body else None}}) + "\\n")
path = args[0]
if "/pulls?" in path:
    print(open({str(tmp_path / 'open-prs.json')!r}).read() if __import__("os").path.exists({str(tmp_path / 'open-prs.json')!r}) else "[]")
elif path.endswith("/pulls"):
    print(json.dumps({{"html_url": "https://github.com/o/r/pull/9"}}))
elif path.endswith("/merges"):
    print(json.dumps({{"sha": "a" * 40}}))
""")
    (bin_ / "gh").chmod(0o755)
    env = {**os.environ, "MYORCH_WORKSPACE": str(ws), "MYORCH_PROJECT_BASE": "master", "MYORCH_PROJECT_REPO": "o/r",
           "MYORCH_OUT_DIR": str(out), "GITHUB_TOKEN": "x", "MYORCH_RUN_ID": "test-case-plan-1", "MYORCH_STEP": "deliver-cases",
           "MYORCH_INPUT_TICKET": "18862", "MYORCH_GIT_NAME": "bot", "MYORCH_GIT_EMAIL": "b@x",
           "PATH": f"{bin_}:{os.environ['PATH']}",
           # the scripts clone https://github.com/o/r.git: point it at the local origin
           "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{origin}.insteadOf", "GIT_CONFIG_VALUE_0": "https://github.com/o/r.git"}

    def run(step_id, project=PROJECT, approvals=None):
        ctx = {"approvals": approvals or {"cases-review": {"subject": "sha256:" + hashlib.sha256(DOC.encode()).hexdigest(),
                                                            "approvers": ["ann"]}}}
        script = render_template(step_of(project, step_id).prompt, ctx)
        (out / "manifest.json").unlink(missing_ok=True)
        res = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
        return res, json.loads((out / "manifest.json").read_text()) if res.returncode == 0 else None

    def gh_calls():
        return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
    return tmp_path, origin, ws, run, gh_calls


# ---- handoff-deliver: the naming rule, the approved document, only one file ------------------------------------------

def test_the_document_goes_to_its_own_branch_without_the_ticket_key(world):
    tmp_path, origin, ws, run, gh_calls = world
    res, m = run("deliver-cases")
    assert res.returncode == 0, res.stderr
    h = m["outputs"]["handoff"]
    assert h["path"] == "myorch/MD-18862/02-test-cases.md" and h["branch"] == "myorch-docs/18862-02-test-cases"
    assert h["title"] == "myorch docs 18862: 02 test cases" and m["outputs"]["pr_url"] == "https://github.com/o/r/pull/9"
    branch = "myorch-docs/18862-02-test-cases"
    # the branch, the commit subject and the PR title never name MD-18862 (test-case-verify finds implementations by it)
    subject = git(origin, "log", "-1", "--format=%s", branch)
    assert subject == "myorch docs 18862: 02 test cases"
    assert "md-18862" not in (branch + subject + git(origin, "log", "-1", "--format=%b", branch)).lower()
    assert git(origin, "diff", "--name-only", "master", branch) == "myorch/MD-18862/02-test-cases.md"
    assert git(origin, "show", f"{branch}:myorch/MD-18862/02-test-cases.md") + "\n" == DOC
    assert git(origin, "log", "-1", "--format=%an", branch) == "bot"
    calls = gh_calls()
    pr = next(c for c in calls if c["args"][0] == "repos/o/r/pulls")
    assert pr["body"]["title"] == "myorch docs 18862: 02 test cases" and "md-18862" not in pr["body"]["title"].lower()
    assert pr["body"]["head"] == branch and pr["body"]["base"] == "master"
    assert "MD-18862" in pr["body"]["body"] and "ann" in pr["body"]["body"]  # the key only in the body and the path
    merge = next(c for c in calls if c["args"][0] == "repos/o/r/merges")
    assert merge["body"]["base"] == "develop" and merge["body"]["head"] == h["commit"]
    assert merge["body"]["commit_message"] == f"Merge branch '{branch}' into develop"
    assert h["merged_into"] == {"branch": "develop", "commit": "a" * 40}
    assert git(origin, "rev-parse", "master") == git(tmp_path / "seed", "rev-parse", "master")  # master untouched


def test_a_second_delivery_continues_the_branch_and_reuses_the_pull_request(world):
    tmp_path, origin, ws, run, gh_calls = world
    first = run("deliver-cases")[1]["outputs"]["handoff"]["commit"]
    (tmp_path / "open-prs.json").write_text(json.dumps([{"html_url": "https://github.com/o/r/pull/9"}]))
    res, m = run("deliver-cases")  # a retry: same document
    assert res.returncode == 0, res.stderr
    assert m["outputs"]["handoff"]["commit"] == first and "(no change)" in m["summary"]
    # a later run of the flow: a new document on the same branch, one more commit
    doc2 = DOC + "- expect: 另一条（需求 AC-2）\n"
    (ws / "docs/handoff/out/02-test-cases.md").write_text(doc2, encoding="utf-8")
    approved = {"cases-review": {"subject": "sha256:" + hashlib.sha256(doc2.encode()).hexdigest(), "approvers": ["bob"]}}
    res, m = run("deliver-cases", approvals=approved)
    assert res.returncode == 0, res.stderr
    assert git(origin, "rev-parse", "myorch-docs/18862-02-test-cases~1") == first
    assert [c["args"][0] for c in gh_calls()].count("repos/o/r/pulls") == 1  # the open PR is reused, not opened again


def test_only_the_approved_document_is_delivered(world):
    tmp_path, origin, ws, run, gh_calls = world
    (ws / "docs/handoff/out/02-test-cases.md").write_text(DOC + "edited after the approval\n", encoding="utf-8")
    res, _ = run("deliver-cases")
    assert res.returncode != 0 and "is not the approved document" in res.stderr
    assert git(origin, "branch", "--list", "myorch-docs/*") == "" and gh_calls() == []


def test_a_document_left_with_only_redaction_notes_is_not_delivered(world):
    tmp_path, origin, ws, run, gh_calls = world
    doc = "(this line looked like a GitHub token and was removed)\n\n"
    (ws / "docs/handoff/out/02-test-cases.md").write_text(doc, encoding="utf-8")
    res, _ = run("deliver-cases", approvals={"cases-review": {"subject": "sha256:" + hashlib.sha256(doc.encode()).hexdigest(), "approvers": []}})
    assert res.returncode != 0 and "no content left" in res.stderr
    assert git(origin, "branch", "--list", "myorch-docs/*") == ""


def test_a_branch_that_holds_anything_else_is_not_pushed(world):
    tmp_path, origin, ws, run, gh_calls = world
    seed = tmp_path / "seed"
    git(seed, "checkout", "-qb", "myorch-docs/18862-02-test-cases", "master")
    (seed / "app.txt").write_text("someone else's change\n")
    git(seed, "commit", "-qam", "unrelated"), git(seed, "push", "-q", "origin", "myorch-docs/18862-02-test-cases")
    res, _ = run("deliver-cases")
    assert res.returncode != 0 and "not only myorch/MD-18862/02-test-cases.md" in res.stderr
    assert gh_calls() == []


class Store:
    def __init__(self, files):
        self.files = dict(files)

    def read_file(self, rel):
        return self.files.get(rel)

    def write_run_file(self, run_id, rel_path, text):
        self.files[f"runs/{run_id}/{rel_path}"] = text


def test_lines_that_look_like_secrets_are_removed_before_the_review_and_stay_out_of_the_repository(world):
    tmp_path, origin, ws, run, _ = world
    token = "ghp_" + "a1" * 18
    rel = "docs/handoff/out/02-test-cases.md"
    store = Store({f"runs/r1/{rel}": DOC + f"- 环境：git clone https://x:{token}@github.com/o/r\n"})
    step = step_of(PROJECT, "cases-redact")
    out = ActionRunner(store, tmp_path).run(ActionRequest(key=StepKey(run_id="r1", step_id="cases-redact", attempt=1),
                                                          step=step, context={}))
    clean = store.files[f"runs/r1/{rel}"]
    assert out.result.ok and out.manifest.outputs["redacted"] == 1 and token not in clean and "was removed" in clean
    digest = out.manifest.outputs["digest"]
    assert digest == "sha256:" + hashlib.sha256(clean.encode()).hexdigest()  # what cases-review shows as its subject
    (ws / rel).write_text(clean, encoding="utf-8")
    res, m = run("deliver-cases", approvals={"cases-review": {"subject": digest, "approvers": ["ann"]}})
    assert res.returncode == 0, res.stderr
    assert token not in git(origin, "show", "myorch-docs/18862-02-test-cases:myorch/MD-18862/02-test-cases.md")


def test_merging_into_master_is_refused_before_anything_is_pushed(world):
    tmp_path, origin, ws, run, gh_calls = world
    with pytest.raises(ValueError, match="never merges into the base branch"):
        Project.model_validate({**PROJECT, "name": "p", "flows": {"handoff": {**HANDOFF, "merge_into": "master"}}})
    # the script refuses too, whatever the flow passes
    step = step_of(PROJECT, "deliver-cases")
    script = render_template(step.prompt.replace('HANDOFF_MERGE_INTO="develop"', 'HANDOFF_MERGE_INTO="master"'),
                             {"approvals": {"cases-review": {"subject": "x", "approvers": []}}})
    res = subprocess.run(["bash", "-c", script], env={**os.environ, "MYORCH_PROJECT_BASE": "master"}, capture_output=True, text=True)
    assert res.returncode == 3 and "never merges into the base branch or master" in res.stderr
    assert git(origin, "branch", "--list", "myorch-docs/*") == ""


def test_the_github_profile_allows_merges_for_the_handoff_setting_only():
    def profile(flows):
        return github_provider_profile(Project.model_validate({**PROJECT, "flows": flows}))
    assert "/repos/o/r/merges" in profile({"handoff": HANDOFF})
    assert "/repos/o/r/merges" not in profile({"handoff": {**HANDOFF, "merge_into": ""}})
    with pytest.raises(ValueError, match="one top-level directory"):
        Project.model_validate({**PROJECT, "flows": {"handoff": {"dir": "a/b"}}})


# ---- handoff-read: a missing document is a note, not a failure ------------------------------------------------------

def test_without_an_ra_review_the_read_step_notes_it_and_goes_on(world):
    tmp_path, origin, ws, run, _ = world
    res, m = run("handoff")
    assert res.returncode == 0, res.stderr
    assert m["outputs"] == {"found": 0, "missing": ["01-ra-review.md"]}
    assert "MD-18862 has no 01-ra-review.md yet" in m["summary"] and "continuing without it" in m["summary"]
    assert not (ws / "docs/handoff/01-ra-review.md").exists()


def test_the_read_step_copies_only_the_documents_it_names_from_develop(world):
    tmp_path, origin, ws, run, _ = world
    seed = tmp_path / "seed"
    (seed / "myorch/MD-18862").mkdir(parents=True)
    (seed / "myorch/MD-18862/01-ra-review.md").write_text("# RA review\n验收点 AC-1\n", encoding="utf-8")
    (seed / "myorch/MD-18862/03-development.md").write_text("# what was built\n")
    git(seed, "add", "."), git(seed, "commit", "-qm", "docs"), git(seed, "push", "-q", "origin", "develop")
    res, m = run("handoff")
    assert res.returncode == 0, res.stderr
    assert m["outputs"] == {"found": 1, "missing": []} and m["files"] == ["docs/handoff/01-ra-review.md"]
    assert (ws / "docs/handoff/01-ra-review.md").read_text(encoding="utf-8") == "# RA review\n验收点 AC-1\n"
    assert sorted(p.name for p in (ws / "docs/handoff").iterdir()) == ["01-ra-review.md", "out"]  # never 03
    assert "on develop" in m["summary"]


# ---- test-case-plan: shape per project, and the cases-review gate ---------------------------------------------------

def plan_run(project=PROJECT, **inputs) -> RunState:
    inputs = {"ticket": "18862", **inputs}
    return RunState.create("r1", read_flow_file(PLAN, inputs, project), inputs, project=project)


def advance(state: RunState, outputs: dict[str, dict] | None = None) -> list[str]:
    """Every started step succeeds with the outputs given per step id; stops at a gate that needs someone."""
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


def open_gate(state: RunState, iid: str):
    state.instances[iid].status, state.instances[iid].approvals_needed = "waiting_approval", 1


NO_QUESTIONS = {"check-plan": {"scenarios": 20, "blocking_questions": 0, "questions": []},
                "cases-redact": {"files": 1, "redacted": 0, "digest": "sha256:" + "0" * 64}}


def test_without_hand_over_documents_the_flow_is_as_before():
    f = load_flow(read_flow_file(PLAN, {"ticket": "1"}, OFF))
    assert [i.id for i in f.steps] == ["requirement", "replay", "snapshot", "take-over", "briefs", "plan-loop", "plan-answers"]
    assert f.steps[4].needs == ["snapshot", "take-over"]


def test_with_hand_over_documents_the_run_reads_01_and_ends_with_the_review_and_the_delivery():
    f = load_flow(read_flow_file(PLAN, {"ticket": "1"}, PROJECT))
    ids = [i.id for i in f.steps]
    assert ids == ["requirement", "replay", "handoff", "snapshot", "take-over", "briefs", "plan-loop", "plan-answers",
                   "cases-doc", "cases-redact", "cases-review", "deliver-cases"]
    by = {i.id: i for i in f.steps}
    assert by["briefs"].needs == ["snapshot", "take-over", "handoff"]
    assert 'HANDOFF_DOCS="01-ra-review.md"' in by["handoff"].prompt  # 02 reads 01 only, never 03 or 04
    assert by["cases-redact"].action == "takeaway-redact" and by["cases-redact"].args == {"files": "docs/handoff/out/02-test-cases.md"}
    gate = by["cases-review"].approval
    assert gate.subject == "{{steps.cases-redact.outputs.digest}}" and gate.changes.loop == "plan-loop" and gate.questions is None
    assert '"{{approvals.cases-review.subject}}"' in by["deliver-cases"].prompt and by["deliver-cases"].profile == "dev-git"
    # only the delivery talks to GitHub after the gate; the agents keep their file tools
    loop = by["plan-loop"]
    assert [s.id for s in loop.steps] == ["apply-answers", "plan", "replan", "revise", "check-plan"]
    revise = loop.steps[3]
    assert revise.tools == ["Read", "Grep", "Glob", "Write", "Edit"] and revise.check.run.endswith("check.mjs revise /sandbox/workspace/docs/qa")
    replay = {"inputs": {"replay": "1"}}
    for sid in ("handoff", "cases-doc", "cases-redact", "deliver-cases"):
        assert not evaluate(by[sid].when, replay) and evaluate(by[sid].when, {"inputs": {"replay": ""}}), sid
    assert not evaluate(gate.when, replay)


def test_approving_the_cases_delivers_them():
    s = plan_run()
    ran = advance(s, NO_QUESTIONS)
    assert ran == ["requirement", "handoff", "snapshot", "briefs", "plan.r1", "check-plan.r1", "plan-answers", "cases-doc", "cases-redact"]
    assert s.approvals_required("cases-review") == 1 and s.status == "running"  # every live run stops here
    digest = NO_QUESTIONS["cases-redact"]["digest"]
    assert s.approval_subject("cases-review") == digest  # the gate binds to the redacted document's digest
    # approved (what the engine records when the gate is decided): the delivery runs with that subject
    s.approvals["cases-review"] = ApprovalRecord(subject=digest, approvers=["ann"], at="t1")
    s.instances["cases-review"].status = "succeeded"
    assert advance(s) == ["deliver-cases"]
    script = render_template(s.step_of("deliver-cases").prompt, s.context(s.instances["deliver-cases"]))
    assert f'HANDOFF_APPROVED="{digest}"' in script and "HANDOFF_APPROVED_BY=\"['ann']\"" in script
    s.plan()
    assert s.status == "succeeded"


def test_a_replay_neither_reads_nor_stops_nor_delivers():
    s = plan_run(replay="1")
    assert advance(s, NO_QUESTIONS) == ["replay", "snapshot", "briefs", "plan.r1", "check-plan.r1", "plan-answers", "cases-review"]
    assert all(s.instances[i].status == "skipped" for i in ("handoff", "cases-doc", "cases-redact", "deliver-cases"))
    s.plan()
    assert s.status == "succeeded"


def test_change_requests_at_the_review_go_back_to_the_planner_and_come_back_to_the_gate():
    s = plan_run()
    advance(s, NO_QUESTIONS)
    open_gate(s, "cases-review")
    assert s.request_changes("cases-review", "ann", "1.2 的预期写反了", "t1") == 2
    # round 2 is revise (QA's words), not replan (answers); then the questions gate and the review again
    ran = advance(s, {**NO_QUESTIONS, "apply-answers": {"answers": 1, "kind": "review"}})
    assert ran == ["apply-answers.r2", "revise.r2", "check-plan.r2", "plan-answers", "cases-doc", "cases-redact"]
    assert s.instances["replan.r2"].status == "skipped" and s.instances["deliver-cases"].status == "pending"
    assert s.approvals_required("cases-review") == 1
    # answers sent back by plan-answers still go to replan
    open_gate(s, "cases-review")
    s.request_changes("cases-review", "ann", "再改一次", "t2")
    ran = advance(s, {**NO_QUESTIONS, "apply-answers": {"answers": 2, "kind": "answers"}})
    assert ran[:2] == ["apply-answers.r3", "replan.r3"] and s.instances["revise.r3"].status == "skipped"
