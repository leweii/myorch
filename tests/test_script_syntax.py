"""Every `harness: script` step must at least parse as bash.

2026-12-14: lib/push-branch.yaml defined a function named `done` (a reserved word), so push-develop and
push-reviewed failed with exit code 2 in every run since 2026-12-03, and test-case-verify's apply-answers had an
apostrophe inside a single-quoted `node -e` string. `bash -n` finds both without running anything."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from myorch.core.flow import load_flow
from myorch.flowfile import read_flow_file

ROOT = Path(__file__).resolve().parents[1]
PROJECT = {"name": "mdm", "repo": "o/r", "base": "master", "image": "img", "branch": "b",
           "e2e": {"image": "", "profile": "dev-read", "acceptance": True},
           "jira": {"url": "", "key": "MD", "auth": "basic", "email": ""}}
FLOWS = sorted(p for p in (ROOT / "flows").glob("*.yaml"))


def _scripts() -> list[tuple[str, str]]:
    found = []
    for path in FLOWS:
        try:
            flow = load_flow(read_flow_file(path, {}, PROJECT))
        except Exception as e:  # a flow that needs inputs to expand: reported, not silently skipped
            pytest.fail(f"{path.name} did not load: {e}")
        for step in flow.all_steps():
            if step.harness == "script" and step.prompt:
                found.append((f"{path.name}:{step.id}", step.prompt))
    return found


def test_the_scan_finds_the_script_steps():
    ids = [i for i, _ in _scripts()]
    assert any(i.endswith(":push-develop") for i in ids) and len(ids) > 20


@pytest.mark.parametrize("name,script", _scripts(), ids=[i for i, _ in _scripts()])
def test_script_step_parses_as_bash(name: str, script: str):
    r = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True)
    assert r.returncode == 0, f"{name}: {r.stderr}"


def test_push_branch_runs_and_reports_instead_of_failing_to_parse(tmp_path: Path):
    """Behaviour of lib/push-branch.yaml on a local origin: pushes HEAD, records the commit; nothing beyond the
    base is ok with no commit; the base branch itself is refused (exit 3)."""
    import os
    inputs = {"task": "x", "ticket": "1", "from_run": "", "at": "", "ticket_as_of": ""}
    flow = load_flow(read_flow_file(ROOT / "flows" / "ck2-development.yaml", inputs, PROJECT))
    step = next(x for x in flow.all_steps() if x.id == "push-develop")
    from myorch.core.flow import render_template
    script = render_template(step.prompt, {"inputs": inputs, "project": PROJECT, "run": {"id": "r"}, "steps": {},
                                           "params": {"stage": "develop"}})

    def git(repo, *a):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                              capture_output=True, text=True, check=True).stdout.strip()

    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    ws = tmp_path / "ws"
    (ws).mkdir()
    repo = ws / "repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    (repo / "a").write_text("a")
    git(repo, "add", "a"); git(repo, "commit", "-qm", "a"); git(repo, "push", "-q", "origin", "HEAD:master")
    git(repo, "fetch", "-q")

    def run(branch: str):
        out = tmp_path / "manifest.json"
        out.unlink(missing_ok=True)
        env = {**os.environ, "MYORCH_WORKSPACE": str(ws), "MYORCH_BRANCH": branch, "MYORCH_PROJECT_BASE": "master",
               "GITHUB_TOKEN": "x"}
        r = subprocess.run(["bash", "-c", script.replace("/sandbox/out/manifest.json", str(out))],
                           cwd=repo, env=env, capture_output=True, text=True)
        return r, out

    git(repo, "checkout", "-qb", "feat")
    r, out = run("feat")                                    # nothing beyond master
    assert r.returncode == 0, r.stderr
    import json
    assert json.loads(out.read_text())["outputs"]["commit"] == ""
    (repo / "b").write_text("b")
    git(repo, "add", "b"); git(repo, "commit", "-qm", "b")
    r, out = run("feat")
    assert r.returncode == 0, r.stderr
    assert json.loads(out.read_text())["outputs"]["commit"] == git(repo, "rev-parse", "HEAD")
    assert git(origin, "rev-parse", "feat") == git(repo, "rev-parse", "HEAD")
    r, _ = run("master")
    assert r.returncode == 3
