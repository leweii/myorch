"""Hand-over documents (flows/lib/handoff-read.yaml, handoff-deliver.yaml) and test-case-plan's cases-review gate:
the scripts against a local origin whose master and develop have diverged and a fake gh that merges for real in it,
the flow's shape per project, the scripts that route a send-back, and both ways out of the gate."""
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
PATH = "myorch/MD-18862/02-test-cases.md"
BRANCH = "myorch-docs/18862-02-test-cases"

# What GitHub does with POST /merges and POST /pulls, done for real in the bare origin: a merge commit on base (201),
# nothing when base has head (204), "Merge conflict (HTTP 409)" when the trees conflict; a PR needs commits base lacks.
# A file fail-<merges|pulls> in the test's dir makes that call fail with its content.
FAKE_GH = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
ORIGIN, DIR = {origin!r}, {dir!r}
args = sys.argv[2:]
body = json.loads(sys.stdin.read()) if "--input" in args else None
open(os.path.join(DIR, "calls.jsonl"), "a").write(json.dumps({{"args": args, "body": body}}) + "\n")
path = args[0]
def git(*a):
    return subprocess.run(["git", "--git-dir", ORIGIN, *a], capture_output=True, text=True,
                          env={{**os.environ, "GIT_AUTHOR_NAME": "gh", "GIT_AUTHOR_EMAIL": "gh@x", "GIT_COMMITTER_NAME": "gh", "GIT_COMMITTER_EMAIL": "gh@x"}})
def fail_if(what):
    f = os.path.join(DIR, f"fail-{{what}}")
    if os.path.exists(f):
        sys.stderr.write(open(f).read()); sys.exit(1)
prs = os.path.join(DIR, "open-prs.json")
if "/pulls?" in path:
    print(open(prs).read() if os.path.exists(prs) else "[]")
elif path.endswith("/pulls"):
    fail_if("pulls")
    if not git("rev-list", f"refs/heads/{{body['base']}}..refs/heads/{{body['head']}}").stdout.strip():
        sys.stderr.write("gh: Validation Failed (HTTP 422)\nNo commits between"); sys.exit(1)
    pr = {{"html_url": "https://github.com/o/r/pull/9", "head": body["head"], "body": body["body"]}}
    json.dump([pr], open(prs, "w"))
    print(json.dumps(pr))
elif path.endswith("/merges"):
    fail_if("merges")
    base = git("rev-parse", f"refs/heads/{{body['base']}}").stdout.strip()
    if git("merge-base", "--is-ancestor", body["head"], base).returncode == 0:
        sys.exit(0)
    r = git("merge-tree", "--write-tree", base, body["head"])
    if r.returncode != 0:
        print(json.dumps({{"message": "Merge conflict"}})); sys.stderr.write("gh: Merge conflict (HTTP 409)"); sys.exit(1)
    tree = r.stdout.split()[0]
    sha = git("commit-tree", tree, "-p", base, "-p", body["head"], "-m", body["commit_message"]).stdout.strip()
    git("update-ref", f"refs/heads/{{body['base']}}", sha, base)
    print(json.dumps({{"sha": sha}}))
'''


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def step_of(project: dict, step_id: str):
    flow = load_flow(read_flow_file(PLAN, {"ticket": "18862"}, project))
    return next(s for s in flow.all_steps() if s.id == step_id)


def approved(doc: str = DOC, approvers=("ann",)):
    return {"cases-review": {"subject": "sha256:" + hashlib.sha256(doc.encode()).hexdigest(), "approvers": list(approvers)}}


class World:
    def __init__(self, tmp_path: Path):
        self.tmp, self.origin, self.seed, self.ws = tmp_path, tmp_path / "origin.git", tmp_path / "seed", tmp_path / "ws"

    def push(self, branch, files: dict[str, str], message):
        """A commit on origin's branch with these files, made in the seed clone."""
        git(self.seed, "fetch", "-q", "origin")
        git(self.seed, "checkout", "-q", "-B", branch, f"origin/{branch}")
        for rel, text in files.items():
            (self.seed / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.seed / rel).write_text(text, encoding="utf-8")
        git(self.seed, "add", "."), git(self.seed, "commit", "-qm", message), git(self.seed, "push", "-q", "origin", branch)

    def rev(self, ref):
        return git(self.origin, "rev-parse", ref)

    def changed(self, a, b):
        return git(self.origin, "diff", "--name-only", a, b).splitlines()

    def branches(self):
        return git(self.origin, "branch", "--list", "myorch-docs/*")

    def calls(self):
        f = self.tmp / "calls.jsonl"
        return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []

    def wrap_gh(self, before_merges: str):
        """bin/gh runs this shell snippet first on POST /merges (it may exit), then the fake."""
        gh, real = self.tmp / "bin" / "gh", self.tmp / "bin" / "gh-real"
        gh.rename(real)
        gh.write_text(f'#!/bin/bash\ncase "$*" in *repos/o/r/merges*) {before_merges} ;; esac\nexec "{real}" "$@"\n')
        gh.chmod(0o755)

    def unwrap_gh(self):
        (self.tmp / "bin" / "gh-real").replace(self.tmp / "bin" / "gh")

    def write_doc(self, text):
        (self.ws / "docs/handoff/out/02-test-cases.md").write_text(text, encoding="utf-8")

    def run(self, step_id, project=PROJECT, approvals=None, **env):
        script = render_template(step_of(project, step_id).prompt, {"approvals": approvals or approved()})
        (self.out / "manifest.json").unlink(missing_ok=True)
        res = subprocess.run(["bash", "-c", script], env={**self.env, **env}, capture_output=True, text=True, cwd=self.tmp)
        return res, json.loads((self.out / "manifest.json").read_text()) if res.returncode == 0 else None


@pytest.fixture
def world(tmp_path):
    """origin with master and develop that have diverged both ways (develop has dev.txt; master has hotfix.txt, a code
    change develop does not have yet, as between two of the team's merges of master into develop); a workspace with the
    approved document; a fake gh that records its calls and merges for real."""
    w = World(tmp_path)
    git(tmp_path, "init", "-q", "--bare", str(w.origin))
    git(tmp_path, "init", "-q", "-b", "master", str(w.seed))
    git(w.seed, "config", "user.name", "t"), git(w.seed, "config", "user.email", "t@t")
    (w.seed / "app.txt").write_text("app\n")
    git(w.seed, "add", "."), git(w.seed, "commit", "-qm", "init"), git(w.seed, "remote", "add", "origin", str(w.origin))
    git(w.seed, "push", "-q", "origin", "master"), git(w.seed, "push", "-q", "origin", "master:develop")
    w.push("develop", {"dev.txt": "dev\n"}, "dev")
    w.push("master", {"hotfix.txt": "a fix on master only\n"}, "MD-1 a hotfix (#5)")
    (w.ws / "docs" / "handoff" / "out").mkdir(parents=True)
    w.write_doc(DOC)
    w.out, bin_ = tmp_path / "out", tmp_path / "bin"
    w.out.mkdir(), bin_.mkdir()
    (bin_ / "gh").write_text(FAKE_GH.format(origin=str(w.origin), dir=str(tmp_path)))
    (bin_ / "gh").chmod(0o755)
    w.env = {**os.environ, "MYORCH_WORKSPACE": str(w.ws), "MYORCH_PROJECT_BASE": "master", "MYORCH_PROJECT_REPO": "o/r",
             "MYORCH_OUT_DIR": str(w.out), "GITHUB_TOKEN": "x", "MYORCH_RUN_ID": "test-case-plan-1", "MYORCH_STEP": "deliver-cases",
             "MYORCH_INPUT_TICKET": "18862", "MYORCH_GIT_NAME": "bot", "MYORCH_GIT_EMAIL": "b@x",
             "PATH": f"{bin_}:{os.environ['PATH']}",
             # the scripts clone https://github.com/o/r.git: point it at the local origin
             "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{w.origin}.insteadOf", "GIT_CONFIG_VALUE_0": "https://github.com/o/r.git"}
    return w


# ---- handoff-deliver: only the document reaches develop and master, in the right order -------------------------------

def test_the_document_reaches_develop_alone_and_master_only_through_a_pr(world):
    master, develop = world.rev("master"), world.rev("develop")
    start = git(world.origin, "merge-base", "master", "develop")
    res, m = world.run("deliver-cases")
    assert res.returncode == 0, res.stderr
    h = m["outputs"]["handoff"]
    assert h["path"] == PATH and h["branch"] == BRANCH and h["title"] == "myorch docs 18862: 02 test cases"
    # the branch starts where master and develop last met, so it holds neither master's hotfix nor develop's dev.txt
    assert world.rev(f"{BRANCH}~1") == start and world.changed(start, BRANCH) == [PATH]
    # the merge into develop, done for real: develop gains the document and nothing else (no hotfix.txt from master)
    assert world.changed(develop, "develop") == [PATH] and world.rev("develop^1") == develop
    assert git(world.origin, "show", f"develop:{PATH}") + "\n" == DOC
    assert h["merged_into"] == {"branch": "develop", "commit": world.rev("develop")}
    assert git(world.origin, "log", "-1", "--format=%s", "develop") == f"Merge branch '{BRANCH}' into develop"
    # the PR into master would change only the document, and master itself is untouched
    assert git(world.origin, "diff", "--name-only", f"master...{BRANCH}") == PATH
    assert world.rev("master") == master
    # develop first, then the PR, whose body says what happened
    calls = world.calls()
    assert [c["args"][0] for c in calls if "--method" in c["args"]] == ["repos/o/r/merges", "repos/o/r/pulls"]
    pr = calls[-1]["body"]
    assert pr["head"] == BRANCH and pr["base"] == "master" and pr["title"] == "myorch docs 18862: 02 test cases"
    assert f"myorch merged this branch into `develop` ({world.rev('develop')[:12]})" in pr["body"] and "ann" in pr["body"]
    assert m["outputs"]["pr_url"] == "https://github.com/o/r/pull/9"
    # the naming rule: the key only in the path and the PR's body
    subject = git(world.origin, "log", "-1", "--format=%s%n%b", BRANCH)
    assert "md-18862" not in (BRANCH + subject + pr["title"]).lower() and "MD-18862" in pr["body"]
    assert git(world.origin, "log", "-1", "--format=%an", BRANCH) == "bot"


def test_a_branch_from_masters_tip_is_refused_before_anything_is_pushed(world):
    # an earlier delivery made the branch from master's tip (how the first version did it): merging it into develop
    # would carry hotfix.txt along
    git(world.seed, "fetch", "-q", "origin")
    git(world.seed, "checkout", "-q", "-B", BRANCH, "origin/master")
    (world.seed / "myorch/MD-18862").mkdir(parents=True)
    (world.seed / PATH).write_text("an older version\n")
    git(world.seed, "add", "."), git(world.seed, "commit", "-qm", "myorch docs 18862: 02 test cases"), git(world.seed, "push", "-q", "origin", BRANCH)
    before, develop = world.rev(BRANCH), world.rev("develop")
    res, _ = world.run("deliver-cases")
    assert res.returncode != 0 and f"would bring more than {PATH} into develop" in res.stderr and "changes hotfix.txt" in res.stderr
    assert "Nothing was pushed, merged or opened" in res.stderr
    assert world.rev(BRANCH) == before and world.rev("develop") == develop and world.calls() == []


def test_a_branch_someone_updated_with_master_is_refused(world):
    assert world.run("deliver-cases")[0].returncode == 0
    # "Update branch" on the PR: master merged into the document's branch
    git(world.seed, "fetch", "-q", "origin")
    git(world.seed, "checkout", "-q", "-B", BRANCH, f"origin/{BRANCH}")
    git(world.seed, "merge", "-q", "--no-edit", "origin/master"), git(world.seed, "push", "-q", "origin", BRANCH)
    doc2 = DOC + "- expect: 另一条（需求 AC-2）\n"
    world.write_doc(doc2)
    develop = world.rev("develop")
    res, _ = world.run("deliver-cases", approvals=approved(doc2))
    assert res.returncode != 0 and "is a merge commit" in res.stderr and "Nothing was pushed, merged or opened" in res.stderr
    assert world.rev("develop") == develop and not git(world.origin, "ls-tree", "develop", "hotfix.txt")


def test_a_branch_rebased_onto_develop_is_refused_for_master(world):
    # someone rebased the document's branch onto develop (no merge commit): its PR would carry dev.txt into master
    git(world.seed, "fetch", "-q", "origin")
    git(world.seed, "checkout", "-q", "-B", BRANCH, "origin/develop")
    (world.seed / "myorch/MD-18862").mkdir(parents=True)
    (world.seed / PATH).write_text("an older version\n")
    git(world.seed, "add", "."), git(world.seed, "commit", "-qm", "myorch docs 18862: 02 test cases"), git(world.seed, "push", "-q", "origin", BRANCH)
    before = world.rev(BRANCH)
    res, _ = world.run("deliver-cases")
    assert res.returncode != 0 and f"would bring more than {PATH} into master" in res.stderr and "changes dev.txt" in res.stderr
    assert world.rev(BRANCH) == before and world.calls() == []


def test_a_branch_that_holds_anything_else_is_not_pushed(world):
    git(world.seed, "fetch", "-q", "origin")
    start = git(world.origin, "merge-base", "master", "develop")
    git(world.seed, "checkout", "-q", "-B", BRANCH, start)
    (world.seed / "app.txt").write_text("someone else's change\n")
    git(world.seed, "commit", "-qam", "unrelated"), git(world.seed, "push", "-q", "origin", BRANCH)
    res, _ = world.run("deliver-cases")
    assert res.returncode != 0 and "changes app.txt" in res.stderr and world.calls() == []


def test_a_second_delivery_continues_the_branch_and_reuses_the_pull_request(world):
    first = world.run("deliver-cases")[1]["outputs"]["handoff"]["commit"]
    develop = world.rev("develop")
    res, m = world.run("deliver-cases")  # a retry: same document, develop has it, the PR is open
    assert res.returncode == 0, res.stderr
    assert m["outputs"]["handoff"]["commit"] == first and "(no change)" in m["summary"] and "already on develop" in m["summary"]
    assert m["outputs"]["handoff"]["merged_into"] is None and world.rev("develop") == develop
    # a later run of the flow: a new document on the same branch, one more commit, merged into develop again
    doc2 = DOC + "- expect: 另一条（需求 AC-2）\n"
    world.write_doc(doc2)
    res, m = world.run("deliver-cases", approvals=approved(doc2, ["bob"]))
    assert res.returncode == 0, res.stderr
    assert world.rev(f"{BRANCH}~1") == first and world.changed(develop, "develop") == [PATH]
    assert git(world.origin, "show", f"develop:{PATH}") + "\n" == doc2
    posts = [c["args"][0] for c in world.calls() if "--method" in c["args"]]
    assert posts == ["repos/o/r/merges", "repos/o/r/pulls", "repos/o/r/merges"]  # the open PR is reused, not opened again


def test_a_conflict_on_develop_leaves_nothing_behind(world):
    # someone put another version of the document on develop
    world.push("develop", {PATH: "someone's own version\n"}, "edit on develop")
    develop = world.rev("develop")
    res, _ = world.run("deliver-cases")
    assert res.returncode != 0 and "conflicts" in res.stderr and "no pull request was opened" in res.stderr
    assert f"{BRANCH} was removed again" in res.stderr
    assert world.branches() == "" and world.rev("develop") == develop
    assert [c["args"][0] for c in world.calls() if "--method" in c["args"]] == ["repos/o/r/merges"]  # no PR


def test_a_failed_merge_puts_an_earlier_runs_branch_back(world):
    first = world.run("deliver-cases")[1]["outputs"]["handoff"]["commit"]
    doc2 = DOC + "- expect: 另一条（需求 AC-2）\n"
    world.write_doc(doc2)
    (world.tmp / "fail-merges").write_text("gh: Server Error (HTTP 502)")
    res, _ = world.run("deliver-cases", approvals=approved(doc2))
    assert res.returncode != 0 and "merging" in res.stderr and f"{BRANCH} was put back as it was" in res.stderr
    assert world.rev(BRANCH) == first and git(world.origin, "show", f"develop:{PATH}") + "\n" == DOC


def test_a_push_by_someone_else_survives_a_failed_merge(world):
    # between this step's push and its failed merge, someone adds a commit to the document's branch
    o = world.origin
    world.wrap_gh(f"""tip=$(git --git-dir "{o}" rev-parse refs/heads/{BRANCH})
c=$(GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x@x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x@x git --git-dir "{o}" commit-tree "$tip^{{tree}}" -p "$tip" -m theirs)
git --git-dir "{o}" update-ref refs/heads/{BRANCH} "$c" "$tip"; echo "$c" > "{world.tmp}/theirs"
echo 'gh: Server Error (HTTP 502)' >&2; exit 1""")
    res, _ = world.run("deliver-cases")
    assert res.returncode != 0 and "someone pushed to it after this step did" in res.stderr and "delete it by hand" not in res.stderr
    assert world.rev(BRANCH) == (world.tmp / "theirs").read_text().strip()  # neither removed nor overwritten


def test_a_retry_says_when_the_branch_was_already_there(world):
    # an earlier attempt pushed this very commit and could not put it back; this attempt's merge fails too
    git(world.seed, "fetch", "-q", "origin")
    git(world.seed, "checkout", "-q", "-B", BRANCH, git(world.origin, "merge-base", "master", "develop"))
    (world.seed / "myorch/MD-18862").mkdir(parents=True)
    (world.seed / PATH).write_text(DOC, encoding="utf-8")
    git(world.seed, "add", "."), git(world.seed, "commit", "-qm", "myorch docs 18862: 02 test cases"), git(world.seed, "push", "-q", "origin", BRANCH)
    (world.tmp / "fail-merges").write_text("gh: Server Error (HTTP 502)")
    res, _ = world.run("deliver-cases")
    assert res.returncode != 0 and "when this step started (an earlier attempt or run pushed it) and is left as it is" in res.stderr
    assert world.rev(BRANCH) == git(world.seed, "rev-parse", "HEAD")


def test_a_merge_github_made_without_saying_so_is_found_and_not_made_twice(world):
    develop = world.rev("develop")
    world.wrap_gh(f"""out=$("{world.tmp}/bin/gh-real" "$@" < /dev/stdin); echo 'gh: HTTP 504 Gateway Timeout' >&2; exit 1""")
    res, m = world.run("deliver-cases")
    assert res.returncode == 0, res.stderr
    assert "but develop has" in res.stderr and world.changed(develop, "develop") == [PATH]
    merge = world.rev("develop")
    assert m["outputs"]["handoff"]["merged_into"] == {"branch": "develop", "commit": merge}
    pr = [c for c in world.calls() if c["args"][0] == "repos/o/r/pulls"][-1]["body"]["body"]
    assert f"myorch merged this branch into `develop` ({merge[:12]})" in pr
    world.unwrap_gh()
    res, m = world.run("deliver-cases")
    assert res.returncode == 0 and world.rev("develop") == merge
    assert [c["args"][0] for c in world.calls()].count("repos/o/r/merges") == 1


def test_a_commit_develop_already_has_is_not_merged_again(world):
    assert world.run("deliver-cases")[0].returncode == 0
    world.push("develop", {PATH: "edited on develop afterwards\n"}, "edit on develop")  # develop has the commit, not the file
    develop = world.rev("develop")
    res, m = world.run("deliver-cases")
    assert res.returncode == 0 and "already on develop" in m["summary"] and world.rev("develop") == develop
    assert [c["args"][0] for c in world.calls()].count("repos/o/r/merges") == 1


def test_when_develop_cannot_be_checked_after_a_failed_merge_the_branch_stays(world):
    # GitHub merged, the answer got lost, and GitHub cannot be reached to check: nothing is undone, nothing more is done
    away = world.tmp / "origin.away"
    world.wrap_gh(f"""out=$("{world.tmp}/bin/gh-real" "$@" < /dev/stdin); mv "{world.origin}" "{away}"; echo 'gh: HTTP 504' >&2; exit 1""")
    res, _ = world.run("deliver-cases")
    away.rename(world.origin)
    assert res.returncode != 0 and "whether GitHub merged it is not known" in res.stderr and f"{BRANCH} is left as it is" in res.stderr
    assert world.branches() and "repos/o/r/pulls" not in [c["args"][0] for c in world.calls()]
    world.unwrap_gh()
    develop = world.rev("develop")
    res, m = world.run("deliver-cases")  # the retry finds the merge, opens the PR
    assert res.returncode == 0, res.stderr
    assert world.rev("develop") == develop and m["outputs"]["pr_url"]
    assert [c["args"][0] for c in world.calls()].count("repos/o/r/merges") == 1


def test_after_a_squash_merged_pr_a_rerun_conflicts_until_the_branch_is_restored(world):
    first = world.run("deliver-cases")[1]["outputs"]["handoff"]["commit"]
    # a person squash-merges the PR into master and GitHub deletes the branch; master is not merged into develop yet
    world.push("master", {PATH: DOC}, "myorch docs 18862: 02 test cases (#9)")
    git(world.origin, "update-ref", "-d", f"refs/heads/{BRANCH}")
    (world.tmp / "open-prs.json").unlink()
    doc2 = DOC + "- expect: 另一条（需求 AC-2）\n"
    world.write_doc(doc2)
    develop = world.rev("develop")
    res, _ = world.run("deliver-cases", approvals=approved(doc2))
    assert res.returncode != 0 and "its PR was squash-merged into master" in res.stderr and "Restore branch" in res.stderr
    assert world.branches() == "" and world.rev("develop") == develop
    # as the message says: restore the branch, retry
    git(world.origin, "update-ref", f"refs/heads/{BRANCH}", first)
    res, m = world.run("deliver-cases", approvals=approved(doc2))
    assert res.returncode == 0, res.stderr
    assert world.changed(develop, "develop") == [PATH] and git(world.origin, "show", f"develop:{PATH}") + "\n" == doc2
    assert git(world.origin, "diff", "--name-only", f"master...{BRANCH}") == PATH and m["outputs"]["pr_url"]


def test_when_the_pr_cannot_be_opened_develop_keeps_the_document_and_a_retry_opens_it(world):
    (world.tmp / "fail-pulls").write_text("gh: Server Error (HTTP 502)")
    res, _ = world.run("deliver-cases")
    assert res.returncode != 0 and f"pushed {BRANCH} and merged it into develop, but could not open its pull request" in res.stderr
    assert git(world.origin, "show", f"develop:{PATH}") + "\n" == DOC
    (world.tmp / "fail-pulls").unlink()
    develop = world.rev("develop")
    res, m = world.run("deliver-cases")
    assert res.returncode == 0, res.stderr
    assert world.rev("develop") == develop and m["outputs"]["pr_url"]  # not merged twice; the PR is open now
    pr = [c for c in world.calls() if c["args"][0] == "repos/o/r/pulls"][-1]["body"]
    assert "`develop` already has this document as approved" in pr["body"] and "myorch merged" not in pr["body"]


def test_a_document_already_on_master_goes_to_develop_without_a_pr(world):
    world.push("master", {PATH: DOC}, "myorch docs 18862: 02 test cases (#6)")
    res, m = world.run("deliver-cases")
    assert res.returncode == 0, res.stderr
    assert git(world.origin, "show", f"develop:{PATH}") + "\n" == DOC and m["outputs"]["pr_url"] == ""
    assert [c["args"][0] for c in world.calls() if "--method" in c["args"]] == ["repos/o/r/merges"]
    # on both: nothing to deliver
    res, m = world.run("deliver-cases")
    assert res.returncode == 0 and "nothing to deliver" in m["summary"]


def test_only_the_approved_document_is_delivered(world):
    world.write_doc(DOC + "edited after the approval\n")
    res, _ = world.run("deliver-cases")
    assert res.returncode != 0 and "is not the approved document" in res.stderr
    assert world.branches() == "" and world.calls() == []


def test_a_document_left_with_only_redaction_notes_is_not_delivered(world):
    doc = "(this line looked like a GitHub token and was removed)\n\n"
    world.write_doc(doc)
    res, _ = world.run("deliver-cases", approvals=approved(doc, []))
    assert res.returncode != 0 and "no content left" in res.stderr
    assert world.branches() == ""


def test_approvers_names_never_reach_the_shell(world):
    evil = ['ann"; touch pwned; echo "', "$(touch pwned)", "`touch pwned`", "o'brien\nMYORCH_APPROVED_BY\ntouch pwned"]
    res, m = world.run("deliver-cases", approvals=approved(DOC, evil))
    assert res.returncode == 0, res.stderr
    assert not (world.tmp / "pwned").exists()
    pr = [c for c in world.calls() if c["args"][0] == "repos/o/r/pulls"][-1]["body"]["body"]
    assert "by anntouchpwnedecho, touchpwned, touchpwned, obrienMYORCH_APPROVED_BYtouchpwned." in pr
    assert "$(" not in pr and "`touch" not in pr


def test_a_ticket_of_another_project_is_neither_read_nor_delivered(world):
    for step in ("handoff", "deliver-cases"):
        res, _ = world.run(step, MYORCH_INPUT_TICKET="ABC-18862")
        assert res.returncode != 0 and "ABC-18862 is not a MD ticket" in res.stderr, step
    assert world.branches() == "" and world.calls() == []
    res, m = world.run("deliver-cases", MYORCH_INPUT_TICKET="md-18862")  # the project's own key, any case
    assert res.returncode == 0 and m["outputs"]["handoff"]["path"] == PATH


class Store:
    def __init__(self, files):
        self.files = dict(files)

    def read_file(self, rel):
        return self.files.get(rel)

    def write_run_file(self, run_id, rel_path, text):
        self.files[f"runs/{run_id}/{rel_path}"] = text


def test_lines_that_look_like_secrets_are_removed_before_the_review_and_stay_out_of_the_repository(world):
    token = "ghp_" + "a1" * 18
    rel = "docs/handoff/out/02-test-cases.md"
    store = Store({f"runs/r1/{rel}": DOC + f"- 环境：git clone https://x:{token}@github.com/o/r\n"})
    step = step_of(PROJECT, "cases-redact")
    out = ActionRunner(store, world.tmp).run(ActionRequest(key=StepKey(run_id="r1", step_id="cases-redact", attempt=1),
                                                           step=step, context={}))
    clean = store.files[f"runs/r1/{rel}"]
    assert out.result.ok and out.manifest.outputs["redacted"] == 1 and token not in clean and "was removed" in clean
    digest = out.manifest.outputs["digest"]
    assert digest == "sha256:" + hashlib.sha256(clean.encode()).hexdigest()  # what cases-review shows as its subject
    world.write_doc(clean)
    res, m = world.run("deliver-cases", approvals={"cases-review": {"subject": digest, "approvers": ["ann"]}})
    assert res.returncode == 0, res.stderr
    assert token not in git(world.origin, "show", f"{BRANCH}:{PATH}") and token not in git(world.origin, "show", f"develop:{PATH}")


def test_the_digest_of_several_files_does_not_depend_on_where_one_ends(tmp_path):
    def digest(a, b):
        store = Store({"runs/r1/a.md": a, "runs/r1/b.md": b})
        step = step_of(PROJECT, "cases-redact").model_copy(update={"args": {"files": "a.md b.md"}})
        return ActionRunner(store, tmp_path).run(ActionRequest(key=StepKey(run_id="r1", step_id="x", attempt=1),
                                                               step=step, context={})).manifest.outputs["digest"]
    assert digest("ab\n", "c\n") != digest("a", "b\nc\n")


def test_merging_into_master_is_refused_before_anything_is_pushed(world):
    with pytest.raises(ValueError, match="never merges into the base branch"):
        Project.model_validate({**PROJECT, "name": "p", "flows": {"handoff": {**HANDOFF, "merge_into": "master"}}})
    # the script refuses too, whatever the flow passes
    step = step_of(PROJECT, "deliver-cases")
    script = render_template(step.prompt.replace('HANDOFF_MERGE_INTO="develop"', 'HANDOFF_MERGE_INTO="master"'),
                             {"approvals": {"cases-review": {"subject": "x", "approvers": []}}})
    res = subprocess.run(["bash", "-c", script], env={**os.environ, "MYORCH_PROJECT_BASE": "master"}, capture_output=True, text=True)
    assert res.returncode == 3 and "never merges into the base branch or master" in res.stderr
    assert world.branches() == ""


def test_the_github_profile_allows_merges_for_the_handoff_setting_only():
    def profile(flows):
        return github_provider_profile(Project.model_validate({**PROJECT, "flows": flows}))
    assert "/repos/o/r/merges" in profile({"handoff": HANDOFF})
    assert "/repos/o/r/merges" not in profile({"handoff": {**HANDOFF, "merge_into": ""}})
    with pytest.raises(ValueError, match="one top-level directory"):
        Project.model_validate({**PROJECT, "flows": {"handoff": {"dir": "a/b"}}})


# ---- handoff-read: a missing document is a note, not a failure ------------------------------------------------------

def test_without_an_ra_review_the_read_step_notes_it_and_goes_on(world):
    res, m = world.run("handoff")
    assert res.returncode == 0, res.stderr
    assert m["outputs"] == {"found": 0, "missing": ["01-ra-review.md"]}
    assert "MD-18862 has no 01-ra-review.md yet" in m["summary"] and "continuing without it" in m["summary"]
    assert not (world.ws / "docs/handoff/01-ra-review.md").exists()


def test_the_read_step_copies_only_the_documents_it_names_from_develop(world):
    world.push("develop", {"myorch/MD-18862/01-ra-review.md": "# RA review\n验收点 AC-1\n",
                           "myorch/MD-18862/03-development.md": "# what was built\n"}, "docs")
    res, m = world.run("handoff")
    assert res.returncode == 0, res.stderr
    assert m["outputs"] == {"found": 1, "missing": []} and m["files"] == ["docs/handoff/01-ra-review.md"]
    assert (world.ws / "docs/handoff/01-ra-review.md").read_text(encoding="utf-8") == "# RA review\n验收点 AC-1\n"
    assert sorted(p.name for p in (world.ws / "docs/handoff").iterdir()) == ["01-ra-review.md", "out"]  # never 03
    assert "on develop" in m["summary"]


# ---- plan-loop: what decides between replan (answers) and revise (change requests) -----------------------------------

PACK_STUBS = {
    # pm-answers.mjs <T> <round> <plan|review>: what the real one prints, per mode
    "pm-answers.mjs": """import fs from "node:fs";
const [, , T, round, mode] = process.argv;
fs.appendFileSync(process.env.STUB_LOG, `pm-answers ${mode}\\n`);
console.log(JSON.stringify(mode === "review" ? {requests: 1, new: 1, archived: "x"}
  : {answers: 2, options: 1, defaults: 1, no_default: 0, settled: 0, archived: "x"}));""",
    # check.mjs <step> <T>: records which check ran
    "check.mjs": """import fs from "node:fs";
const [, , step] = process.argv;
fs.appendFileSync(process.env.STUB_LOG, `check ${step}\\n`);
if (step === "plan-questions") console.log("[]");""",
}


def run_loop_script(tmp_path: Path, step_id: str, rnd: int, approver_json: bool) -> tuple[dict, list[str]]:
    """Runs the rendered script of a plan-loop step in a workspace with the pack's two scripts stubbed; with
    approver_json, the file the platform writes when cases-review (a gate without questions) sends the run back."""
    ws, out, log = tmp_path / "ws", tmp_path / "out", tmp_path / "stub.log"
    for d in (ws / "project/qa/bin", ws / "docs/qa/phase1", out):
        d.mkdir(parents=True, exist_ok=True)
    for name, js in PACK_STUBS.items():
        (ws / "project/qa/bin" / name).write_text(js)
    (ws / "docs/qa/phase1/plan.json").write_text(json.dumps({"acceptance_points": 3, "scenarios": {"total": 5}, "questions": {"total": 0}}))
    review = ws / f"docs/review/round-{rnd}/approver.json"
    if approver_json:
        review.parent.mkdir(parents=True, exist_ok=True)
        review.write_text("[]")
    else:
        review.unlink(missing_ok=True)
    log.unlink(missing_ok=True)
    script = render_template(step_of(PROJECT, step_id).prompt, {"loop": {"round": rnd}}).replace("/sandbox/out/", f"{out}/")
    res = subprocess.run(["bash", "-c", script], env={**os.environ, "MYORCH_WORKSPACE": str(ws), "STUB_LOG": str(log)},
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    return json.loads((out / "manifest.json").read_text())["outputs"], log.read_text().splitlines()


@pytest.mark.parametrize("review", [True, False])
def test_a_send_back_from_cases_review_goes_to_revise_and_one_from_plan_answers_to_replan(tmp_path, review):
    outputs, log = run_loop_script(tmp_path, "apply-answers", 2, approver_json=review)
    assert outputs["kind"] == ("review" if review else "answers") and log == [f"pm-answers {'review' if review else 'plan'}"]
    s = plan_run()
    advance(s, NO_QUESTIONS)
    open_gate(s, "cases-review")
    s.request_changes("cases-review", "ann", "1.2 的预期写反了", "t1")
    ran = advance(s, {**NO_QUESTIONS, "apply-answers": outputs})
    assert ran[:2] == ["apply-answers.r2", "revise.r2" if review else "replan.r2"]
    assert s.instances["replan.r2" if review else "revise.r2"].status == "skipped"
    _, log = run_loop_script(tmp_path, "check-plan", 2, approver_json=review)
    assert log[0] == f"check {'revise' if review else 'replan'}"


def test_round_one_checks_the_plan(tmp_path):
    _, log = run_loop_script(tmp_path, "check-plan", 1, approver_json=False)
    assert log[0] == "check plan"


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
QUESTION = [{"id": "Q1", "text": "保存后是否通知?", "blocking": True, "refs": {"来源": "scope.md:85"}, "detail": "", "answer": ""}]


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
    assert f'HANDOFF_APPROVED="{digest}"' in script and "\n['ann']\nMYORCH_APPROVED_BY\n" in script
    s.plan()
    assert s.status == "succeeded"


def test_a_replay_neither_reads_nor_stops_nor_delivers():
    s = plan_run(replay="1")
    assert advance(s, NO_QUESTIONS) == ["replay", "snapshot", "briefs", "plan.r1", "check-plan.r1", "plan-answers", "cases-review"]
    assert all(s.instances[i].status == "skipped" for i in ("handoff", "cases-doc", "cases-redact", "deliver-cases"))
    s.plan()
    assert s.status == "succeeded"


def test_change_requests_at_the_review_go_back_to_the_planner_and_come_back_to_the_gate(tmp_path):
    s = plan_run()
    advance(s, NO_QUESTIONS)
    open_gate(s, "cases-review")
    assert s.request_changes("cases-review", "ann", "1.2 的预期写反了", "t1") == 2
    # round 2 is revise (QA's words), not replan (answers); kind is what apply-answers says with the platform's file
    review, _ = run_loop_script(tmp_path, "apply-answers", 2, approver_json=True)
    blocked = {**NO_QUESTIONS, "check-plan": {"scenarios": 20, "blocking_questions": 1, "questions": QUESTION}}
    ran = advance(s, {**blocked, "apply-answers": review})
    assert ran == ["apply-answers.r2", "revise.r2", "check-plan.r2"]
    assert s.instances["replan.r2"].status == "skipped" and s.instances["deliver-cases"].status == "pending"
    # revise left a blocking question: plan-answers asks it, and its answers go to replan, not revise
    assert s.approvals_required("plan-answers") == 1
    s.open_questions("plan-answers")
    open_gate(s, "plan-answers")
    s.record_answer("plan-answers", "Q1", "不通知", "ann", "t2")
    assert s.request_changes("plan-answers", "ann", "", "t3") == 3
    answers, _ = run_loop_script(tmp_path, "apply-answers", 3, approver_json=False)
    ran = advance(s, {**NO_QUESTIONS, "apply-answers": answers})
    assert ran[:2] == ["apply-answers.r3", "replan.r3"] and s.instances["revise.r3"].status == "skipped"
    assert ran[-3:] == ["plan-answers", "cases-doc", "cases-redact"] and s.approvals_required("cases-review") == 1
