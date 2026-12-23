"""What the review loop's CI step (and so the reviewers' `git diff <range>`) looks at.

From a from_branch run, checkout-branch outputs `start` (the commit the run was cut from); development passes it
to the review loop so round 1 and the project's checks see only this ticket's increment, not the history the
chosen branch brought along. Without from_branch nothing changes: the range is against the base."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from myorch.core.flow import Loop, load_flow, render_template
from myorch.flowfile import read_flow_file

ROOT = Path(__file__).resolve().parents[1]
PROJECT = {"name": "mdm", "repo": "o/r", "base": "master", "image": "img", "branch": "b",
           "e2e": {"image": "", "profile": "dev-read", "acceptance": True},
           "jira": {"url": "", "key": "MD", "auth": "basic", "email": ""}}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, text=True, check=True).stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", name)
    return _git(repo, "rev-parse", "HEAD")


def _scenario_run(tmp_path: Path, with_start: bool) -> dict:
    """Run the real ci script of development's review loop in a repo whose chosen branch brought two history
    commits; returns its outputs plus _start (the chosen branch's tip) and _checks_base (the --base myorch-checks got)."""
    ws = tmp_path / "ws"
    repo = ws / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "master")
    _commit(repo, "base")
    _git(repo, "checkout", "-qb", "chosen")
    _commit(repo, "history1")
    start = _commit(repo, "history2")          # tip of the chosen branch = the run's start
    _commit(repo, "mine")                      # this ticket's own commit
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "myorch-checks").write_text(
        '#!/bin/bash\nbase=""; out=""\nwhile [ $# -gt 0 ]; do case "$1" in --base) base="$2"; shift 2;; --out) out="$2"; shift 2;; esac; done\n'
        f'echo "$base" > "{tmp_path}/checks-base"\nmkdir -p "$out"\necho ok > "$out/report.md"\n'
        'echo \'{"passed": true, "failed": [], "skipped": []}\' > "$out/result.json"\n')
    (fake / "myorch-checks").chmod(0o755)

    inputs = {"task": "t", "ticket": "1", "from_run": "", "from_branch": "", "at": "", "ticket_as_of": ""}
    flow = load_flow(read_flow_file(ROOT / "flows" / "ck2-development.yaml", inputs, PROJECT))
    loop = next(i for i in flow.steps if isinstance(i, Loop))
    ci = next(x for x in loop.steps if x.id == "ci")
    outputs = {"since": "", "start": start if with_start else ""}
    script = render_template(ci.prompt, {"steps": {"checkout-branch": {"outputs": outputs}}, "loop": {"round": 1}})
    script = script.replace("/sandbox/bin/myorch-checks", str(fake / "myorch-checks"))
    script = script.replace("/sandbox/out/manifest.json", str(tmp_path / "manifest.json"))
    env = {**os.environ, "MYORCH_WORKSPACE": str(ws), "MYORCH_ROUND": "1"}
    r = subprocess.run(["bash", "-c", script], cwd=repo, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    out = json.loads((tmp_path / "manifest.json").read_text())["outputs"]
    return {**out, "_start": start, "_checks_base": (tmp_path / "checks-base").read_text().strip()}


def test_range_with_start_is_after_start_and_checks_compare_with_it(tmp_path: Path):
    out = _scenario_run(tmp_path, with_start=True)
    assert out["range"] == f"{out['_start']}..HEAD"
    assert out["_checks_base"] == out["_start"]
    changed = _git(tmp_path / "ws" / "repo", "diff", "--name-only", out["range"])
    assert changed == "mine"                  # not history1/history2


def test_range_without_start_is_against_the_base_as_before(tmp_path: Path):
    out = _scenario_run(tmp_path, with_start=False)
    assert out["range"] == "origin/master...HEAD"
    assert out["_checks_base"] == "origin/master"
