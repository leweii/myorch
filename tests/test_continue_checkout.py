"""checkout-branch when continuing a run (development's from_run): where the new run starts.

MD-18987 (2026-12-11): development-d63d7438 delivered e1d31 to its branch (PR into master), then merging into
develop conflicted, so merge-prepare/merge-resolve made a merge commit with develop on <branch>-into-develop
and left the workspace's HEAD there. The continued run development-0ac33a30 started from that HEAD and
pushed 1106 develop commits into the PR to master. The start must be the delivered commit."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from myorch.core.flow import load_flow, render_template
from myorch.core.manifest import Manifest
from myorch.core.run import RunState
from myorch.flowfile import read_flow_file

ROOT = Path(__file__).resolve().parents[1]
PROJECT = {"name": "mdm", "repo": "o/r", "base": "master", "image": "img", "branch": "b",
           "e2e": {"image": "", "profile": "dev-read", "acceptance": True},
           "jira": {"url": "", "key": "MD", "auth": "basic", "email": ""}}
PREV = "development-d63d7438"
BRANCH = f"MD-18987-myorch-{PREV}"
DEVELOP_ONLY = 40  # commits on develop that master does not have (MD-18987: 1106)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, text=True, check=True).stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", name)
    return _git(repo, "rev-parse", "HEAD")


def _scenario(tmp_path: Path, delivered: bool = True) -> dict:
    """origin: master, develop (DEVELOP_ONLY commits ahead) and the run's branch with its one commit.
    The previous run's workspace as MD-18987 left it: HEAD on <branch>-into-develop, a merge with develop."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "master")
    s = {"base": _commit(origin, "base")}
    _git(origin, "checkout", "-qb", "develop")
    for i in range(DEVELOP_ONLY):
        _commit(origin, f"dev{i}")
    s["develop"] = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "master")
    _git(origin, "config", "receive.denyCurrentBranch", "ignore")

    prev = tmp_path / "ws-prev"
    (prev / ".myorch/steps/checkout-branch/out").mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(prev / "repo")], check=True)
    repo = prev / "repo"
    _git(repo, "checkout", "-qb", BRANCH, "origin/master")
    s["delivered"] = _commit(repo, "feature")                       # e1d31affda6
    (prev / ".myorch/steps/checkout-branch/out/manifest.json").write_text(
        json.dumps({"outputs": {"branch": BRANCH, "since": ""}}))
    if delivered:
        _git(repo, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}")  # deliver
        (prev / ".myorch/steps/deliver/out").mkdir(parents=True)
        (prev / ".myorch/steps/deliver/out/manifest.json").write_text(json.dumps(
            {"outputs": {"delivery": {"branch": BRANCH, "base": "master", "commit": s["delivered"]}}}))
        # merge-prepare + merge-resolve: a merge with develop on <branch>-into-develop, HEAD stays there
        _git(repo, "checkout", "-qB", f"{BRANCH}-into-develop", "origin/develop")
        _git(repo, "merge", "-q", "--no-ff", "--no-edit", s["delivered"])
        s["merge"] = _git(repo, "rev-parse", "HEAD")                 # e9bb87680bd
    (prev / "docs/review/round-1").mkdir(parents=True)
    (prev / "docs/requirements.md").write_text("Item")
    (prev / "docs/review/round-1/summary.md").write_text("ok")

    ws = tmp_path / "ws"
    (ws / "memory").mkdir(parents=True)
    (ws / "observed").mkdir()
    (ws / "observed" / PREV).symlink_to(prev)
    subprocess.run(["git", "clone", "-q", str(origin), str(ws / "repo")], check=True)
    s["origin"], s["ws"] = origin, ws
    return s


def _checkout(tmp_path: Path, s: dict, branch=BRANCH, previous=PREV) -> subprocess.CompletedProcess:
    inputs = {"task": "Item -> ItemVersion", "ticket": "18987", "from_run": previous, "at": "", "ticket_as_of": ""}
    flow = load_flow(read_flow_file(ROOT / "flows" / "ck2-development.yaml", inputs, PROJECT))
    step = next(x for x in flow.all_steps() if x.id == "checkout-branch")
    script = render_template(step.prompt, {"inputs": inputs, "project": PROJECT, "run": {"id": "r"}, "steps": {}})
    script = script.replace("/sandbox/out/manifest.json", str(tmp_path / "manifest.json"))
    env = {**os.environ, "MYORCH_WORKSPACE": str(s["ws"]), "MYORCH_BRANCH": branch, "MYORCH_PROJECT_BASE": "master",
           "MYORCH_PROJECT_SUBMODULES": "", "MYORCH_GIT_NAME": "myorch", "MYORCH_GIT_EMAIL": "m@x",
           "MYORCH_INPUT_AT": "", "MYORCH_INPUT_FROM_RUN": previous, "GITHUB_TOKEN": "x"}
    return subprocess.run(["bash", "-c", script], cwd=s["ws"] / "repo", env=env, capture_output=True, text=True)


def test_continuing_starts_from_the_delivered_commit_not_the_merge_into_develop(tmp_path: Path):
    s = _scenario(tmp_path)
    r = _checkout(tmp_path, s)
    assert r.returncode == 0, r.stderr
    repo = s["ws"] / "repo"
    assert _git(repo, "rev-parse", "HEAD") == s["delivered"] != s["merge"]
    assert _git(repo, "branch", "--show-current") == BRANCH
    assert _git(repo, "rev-list", "--count", "origin/master..HEAD") == "1"     # no develop history
    out = json.loads((tmp_path / "manifest.json").read_text())["outputs"]
    assert out["since"] == s["delivered"] and out["start"] == ""     # from_run keeps its own marker
    assert _git(repo, "for-each-ref", "refs/myorch-prev/") == ""               # the borrowed refs are gone
    assert (s["ws"] / "docs/previous/requirements.md").read_text() == "Item"


def test_chain_inherits_actual_branch_but_reads_immediate_parent(tmp_path: Path):
    s = _scenario(tmp_path)
    source = tmp_path / "ws-prev/docs/external/ra.md"
    source.parent.mkdir()
    source.write_text("Otherwise clear stale state")
    parent = "development-b"
    (s["ws"] / "observed" / PREV).rename(s["ws"] / "observed" / parent)
    inputs = {"task": "follow up", "ticket": "18987", "from_run": parent}
    project = {**PROJECT, "branch": "MD-{{inputs.ticket}}-myorch-{{run.id}}"}
    flow = read_flow_file(ROOT / "flows/ck2-development.yaml", inputs, project)
    state = RunState.create("development-c", flow, inputs, project=project)
    assert state.branch() != BRANCH
    r = _checkout(tmp_path, s, state.branch(), parent)
    assert r.returncode == 0, r.stderr
    step = state.instances["checkout-branch"]
    step.manifest = Manifest(step_id=step.id, **json.loads((tmp_path / "manifest.json").read_text()))
    step.status = "succeeded"
    assert _git(s["ws"] / "repo", "branch", "--show-current") == BRANCH
    assert state.context()["run"]["branch"] == BRANCH
    assert (s["ws"] / "docs/previous/RUN").read_text().strip() == parent
    assert (s["ws"] / "docs/previous/external-ra.md").read_text() == source.read_text()


def test_commits_people_added_to_the_pr_are_kept(tmp_path: Path):
    s = _scenario(tmp_path)
    other = tmp_path / "person"
    subprocess.run(["git", "clone", "-q", "-b", BRANCH, str(s["origin"]), str(other)], check=True)
    _commit(other, "fix1")
    tip = _commit(other, "fix2")
    _git(other, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}")
    r = _checkout(tmp_path, s)
    assert r.returncode == 0, r.stderr
    assert _git(s["ws"] / "repo", "rev-parse", "HEAD") == tip


def test_a_branch_with_develop_merged_into_it_is_refused(tmp_path: Path):
    """Someone merged develop into the run's branch on GitHub: starting from that tip would push develop's
    history into the PR to master. checkout-branch fails, says why, and nothing is pushed."""
    s = _scenario(tmp_path)
    other = tmp_path / "person"
    subprocess.run(["git", "clone", "-q", "-b", BRANCH, str(s["origin"]), str(other)], check=True)
    _git(other, "merge", "-q", "--no-ff", "--no-edit", "origin/develop")
    _git(other, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}")
    polluted = _git(other, "rev-parse", "HEAD")
    r = _checkout(tmp_path, s)
    assert r.returncode == 3
    assert "Not continuing" in r.stderr and f"{DEVELOP_ONLY + 1} commits more" in r.stderr
    assert "Nothing was pushed" in r.stderr
    assert _git(s["origin"], "rev-parse", BRANCH) == polluted                  # untouched


def test_a_run_that_never_delivered_continues_from_its_branch(tmp_path: Path):
    s = _scenario(tmp_path, delivered=False)
    r = _checkout(tmp_path, s)
    assert r.returncode == 0, r.stderr
    assert _git(s["ws"] / "repo", "rev-parse", "HEAD") == s["delivered"]


# ---- from_branch: start from any existing branch ---------------------------------------------------------

def _from_branch(tmp_path: Path, s: dict, name: str, **extra) -> subprocess.CompletedProcess:
    inputs = {"task": "t", "ticket": "18987", "from_run": "", "from_branch": name, "at": "", "ticket_as_of": ""}
    flow = load_flow(read_flow_file(ROOT / "flows" / "ck2-development.yaml", inputs, PROJECT))
    step = next(x for x in flow.all_steps() if x.id == "checkout-branch")
    script = render_template(step.prompt, {"inputs": inputs, "project": PROJECT, "run": {"id": "r"}, "steps": {}})
    script = script.replace("/sandbox/out/manifest.json", str(tmp_path / "manifest.json"))
    env = {**os.environ, "MYORCH_WORKSPACE": str(s["ws"]), "MYORCH_BRANCH": "MD-1-myorch-r", "MYORCH_PROJECT_BASE": "master",
           "MYORCH_PROJECT_SUBMODULES": "", "MYORCH_PROJECT_REPO": "o/r", "MYORCH_GIT_NAME": "myorch", "MYORCH_GIT_EMAIL": "m@x",
           "MYORCH_INPUT_AT": "", "MYORCH_INPUT_FROM_RUN": "", "MYORCH_INPUT_FROM_BRANCH": name, "GITHUB_TOKEN": "x", **extra}
    return subprocess.run(["bash", "-c", script], cwd=s["ws"] / "repo", env=env, capture_output=True, text=True)


def test_from_branch_cuts_the_runs_own_branch_from_the_chosen_one(tmp_path: Path):
    s = _scenario(tmp_path)
    r = _from_branch(tmp_path, s, BRANCH)
    assert r.returncode == 0, r.stderr
    repo = s["ws"] / "repo"
    assert _git(repo, "branch", "--show-current") == "MD-1-myorch-r"      # never the chosen branch itself
    assert _git(repo, "rev-parse", "HEAD") == s["delivered"]
    out = json.loads((tmp_path / "manifest.json").read_text())["outputs"]
    assert out == {"branch": "MD-1-myorch-r", "since": "", "start": s["delivered"]}   # not a continuation; started here
    assert f"branch {BRANCH}, 1 commit(s) ahead of origin/master" in (s["ws"] / "memory/MEMORY.md").read_text()


def test_from_branch_accepts_origin_prefix_and_refs_heads(tmp_path: Path):
    s = _scenario(tmp_path)
    assert _from_branch(tmp_path, s, f"origin/{BRANCH}").returncode == 0
    assert _from_branch(tmp_path, s, f"refs/heads/{BRANCH}").returncode == 0


def test_from_branch_that_does_not_exist_says_so(tmp_path: Path):
    s = _scenario(tmp_path)
    r = _from_branch(tmp_path, s, "no-such-branch")
    assert r.returncode == 3
    assert "Branch 'no-such-branch' does not exist in o/r" in r.stderr
    assert _git(s["ws"] / "repo", "branch", "--show-current") == "master"  # nothing was checked out


def test_from_branch_with_a_bad_name_is_refused(tmp_path: Path):
    s = _scenario(tmp_path)
    r = _from_branch(tmp_path, s, "a..b")
    assert r.returncode == 3 and "not a valid branch name" in r.stderr


def test_from_branch_far_ahead_of_the_base_is_refused(tmp_path: Path):
    s = _scenario(tmp_path)
    ahead = _git(s["origin"], "rev-list", "--count", "master..develop")
    assert ahead == str(DEVELOP_ONLY)
    for i in range(70):  # make develop 110 commits ahead
        _git(s["origin"], "checkout", "-q", "develop"); _commit(s["origin"], f"more{i}")
    _git(s["origin"], "checkout", "-q", "master")
    r = _from_branch(tmp_path, s, "develop")
    assert r.returncode == 3 and "110 commits ahead of origin/master" in r.stderr


def test_from_branch_cannot_be_combined_with_from_run(tmp_path: Path):
    s = _scenario(tmp_path)
    r = _from_branch(tmp_path, s, BRANCH, MYORCH_INPUT_FROM_RUN=PREV)
    assert r.returncode == 3 and "choose one starting point" in r.stderr
