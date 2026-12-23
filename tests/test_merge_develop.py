"""development's merge-prepare and merge-pr: an approved branch that conflicts with merge_into (develop)
is merged on <branch>-into-develop and offered as a pull request there, never pushed to develop itself."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from myorch.core.flow import load_flow, render_template
from myorch.flowfile import read_flow_file

ROOT = Path(__file__).resolve().parents[1]
PROJECT = {"name": "mdm", "repo": "o/r", "base": "master", "image": "img", "branch": "b",
           "jira": {"url": "http://x", "key": "MD", "auth": "basic", "email": "e"},
           "flows": {"development": {"open_pr": True, "merge_into": "develop"}}}


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def world(tmp_path):
    """origin with master and a develop that changed publish.json; the run's branch changed it too."""
    origin, seed, repo = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "ws" / "repo"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(tmp_path, "init", "-q", "-b", "master", str(seed))
    for d in (seed,):
        git(d, "config", "user.name", "t"), git(d, "config", "user.email", "t@t")
    (seed / "publish.json").write_text('{"services": ["a"]}\n')
    git(seed, "add", "."), git(seed, "commit", "-qm", "init"), git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "-q", "origin", "master")
    git(seed, "checkout", "-qb", "develop")
    (seed / "publish.json").write_text('{"services": ["a", "dev"]}\n')
    git(seed, "commit", "-qam", "dev"), git(seed, "push", "-q", "origin", "develop")
    git(tmp_path, "clone", "-q", str(origin), str(repo))
    git(repo, "config", "user.name", "t"), git(repo, "config", "user.email", "t@t")
    git(repo, "checkout", "-qb", "MD-1-run", "origin/master")
    (repo / "publish.json").write_text('{"services": ["a", "run"]}\n')
    git(repo, "commit", "-qam", "run"), git(repo, "push", "-q", "origin", "MD-1-run")
    out, bin_ = tmp_path / "out", tmp_path / "bin"
    out.mkdir(), bin_.mkdir()
    (bin_ / "gh").write_text(f"#!/bin/sh\ncase \"$2\" in *pulls\\?*'&base=develop&'*) "
                             f"if test -f {tmp_path}/pr.json; then echo '[{{\"html_url\":\"https://github.com/o/r/pull/8\"}}]'; "
                             f"else echo '[]'; fi;; *pulls) test ! -f {tmp_path}/pr.json || exit 2; cat > {tmp_path}/pr.json; "
                             "echo '{\"html_url\": \"https://github.com/o/r/pull/8\"}';; esac\n")
    (bin_ / "gh").chmod(0o755)
    flow = load_flow(read_flow_file(ROOT / "flows" / "ck2-development.yaml", {"task": "t"}, PROJECT))
    ctx = {"steps": {"deliver": {"outputs": {"merge_conflict": "develop"}}}, "project": PROJECT}
    scripts = {}
    for sid in ("merge-prepare", "merge-pr"):
        step = next(s for s in flow.steps if s.id == sid)
        scripts[sid] = render_template(step.prompt, ctx).replace("/sandbox/out", str(out))
    env = {**os.environ, "MYORCH_WORKSPACE": str(tmp_path / "ws"), "MYORCH_BRANCH": "MD-1-run", "MYORCH_PROJECT_BASE": "master",
           "MYORCH_PROJECT_REPO": "o/r", "MYORCH_OUT_DIR": str(out), "GITHUB_TOKEN": "x", "MYORCH_RUN_ID": "development-1",
           "PATH": f"{bin_}:{os.environ['PATH']}"}

    def run(sid, previous=""):
        res = subprocess.run(["bash", "-c", scripts[sid]], env={**env, "MYORCH_INPUT_FROM_RUN": previous},
                             capture_output=True, text=True)
        return res, json.loads((out / "manifest.json").read_text()) if res.returncode == 0 else None
    return tmp_path, origin, repo, run


def test_a_resolved_conflict_becomes_a_pull_request_into_develop(world):
    tmp_path, origin, repo, run = world
    develop = git(origin, "rev-parse", "develop")
    res, m = run("merge-prepare")
    assert res.returncode == 0, res.stderr
    assert m["outputs"] == {"branch": "MD-1-run-into-develop", "conflicted": 1} and "publish.json" in m["summary"]
    res, _ = run("merge-pr")  # the conflict is not resolved yet
    assert res.returncode != 0 and "the merge is not finished" in res.stderr
    (repo / "publish.json").write_text('{"services": ["a", "dev", "run"]}\n')  # what merge-resolve does
    git(repo, "add", "publish.json"), git(repo, "commit", "-q", "--no-edit")
    (tmp_path / "ws" / "docs" / "merge" / "resolution.md").write_text("publish.json: kept both services")
    res, m = run("merge-pr")
    assert res.returncode == 0, res.stderr
    assert m["outputs"]["pr_url"] == "https://github.com/o/r/pull/8"
    pr = json.loads((tmp_path / "pr.json").read_text())
    assert pr["base"] == "develop" and pr["head"] == "MD-1-run-into-develop" and pr["title"] == "Merge branch 'MD-1-run' into develop"
    assert "kept both services" in pr["body"] and "`publish.json`" in pr["body"]
    assert git(origin, "log", "-1", "--format=%s", "MD-1-run-into-develop") == "Merge branch 'MD-1-run' into develop"
    assert git(origin, "rev-parse", "develop") == develop  # develop itself is untouched: a person merges the PR
    assert run("merge-pr")[0].returncode == 0  # a retry finds the branch pushed


def test_merge_pr_refuses_anything_but_the_merge(world):
    tmp_path, origin, repo, run = world
    run("merge-prepare")
    (repo / "publish.json").write_text('{"services": ["a", "dev", "run"]}\n')
    git(repo, "add", "publish.json"), git(repo, "commit", "-q", "--no-edit")
    (repo / "extra.txt").write_text("x")
    git(repo, "add", "extra.txt"), git(repo, "commit", "-qm", "more")  # something after the merge
    res, _ = run("merge-pr")
    assert res.returncode != 0 and "is not a merge of develop" in res.stderr
    assert git(origin, "branch", "--list", "MD-1-run-into-develop") == ""


@pytest.mark.parametrize("mode", ["reuse", "legacy", "person", "race", "unknown"])
def test_repeated_conflict_refreshes_only_our_recorded_merge(world, mode):
    tmp, origin, repo, run = world
    branch = "MD-1-run-into-develop"

    def resolve():
        assert run("merge-prepare")[0].returncode == 0
        (repo / "publish.json").write_text('{"services": ["a", "dev", "run"]}\n')
        git(repo, "add", "publish.json")
        git(repo, "commit", "-q", "--no-edit")

    resolve()
    res, first = run("merge-pr")
    assert res.returncode == 0, res.stderr
    old = git(origin, "rev-parse", branch)
    assert old == first["outputs"]["commit"]
    prev = tmp / "ws/observed/previous"
    record = prev / ".myorch/steps/merge-pr/out/manifest.json"
    record.parent.mkdir(parents=True)
    if mode == "legacy":
        git(tmp, "clone", "-qb", branch, str(origin), str(prev / "repo"))
        (prev / "docs/merge").mkdir(parents=True)
        (prev / "docs/merge/prepare.json").write_bytes((tmp / "ws/docs/merge/prepare.json").read_bytes())
        first["outputs"] = {"pr_url": first["outputs"]["pr_url"]}
    record.write_text(json.dumps(first))
    git(repo, "commit", "--allow-empty", "-qm", "person")
    person = git(repo, "rev-parse", "HEAD")
    if mode == "person":
        git(repo, "push", "-q", "origin", branch)
    git(repo, "checkout", "-q", "MD-1-run")
    git(repo, "commit", "--allow-empty", "-qm", "follow up")
    git(repo, "push", "-q", "origin", "MD-1-run")
    resolve()
    if mode == "race":
        hook = repo / ".git/hooks/pre-push"
        hook.write_text(f"#!/bin/sh\ngit push --no-verify -q origin {person}:refs/heads/{branch}\n")
        hook.chmod(0o755)
    res, result = run("merge-pr", "" if mode == "unknown" else "previous")
    tip = git(origin, "rev-parse", branch)
    if mode in ("person", "race", "unknown"):
        assert res.returncode != 0
        assert tip == (old if mode == "unknown" else person)
    else:
        assert res.returncode == 0, res.stderr
        assert tip == git(repo, "rev-parse", "HEAD") != old
        assert result["outputs"]["pr_url"] == first["outputs"]["pr_url"]
        assert "updated" in result["summary"]
