"""Development publication sync against real Git history and per-round manifests."""
import json
import os
from pathlib import Path
import subprocess

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools/myorch-publish"
API = ":backend:recipe-service-v2-interface"
OTHER = ":backend:catalog"
SOURCE = "backend/recipe-service-v2-interface/Api.java"
REMOVAL = {"breaking": True, "evidence": "Api.java: removed get, create and update"}
ADDITION = {"breaking": False, "evidence": "Api.java: new endpoint only"}


def git(ws, *args):
    return subprocess.check_output(["git", "-C", ws / "repo", *args], text=True).strip()


def commit(ws):
    git(ws, "add", ".")
    git(ws, "commit", "-qm", "change")
    return git(ws, "rev-parse", "HEAD")


def manifest(ws, step, **outputs):
    out = ws / ".myorch/steps" / step / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "manifest.json").write_text(json.dumps({"outputs": outputs}))


@pytest.fixture
def ws(tmp_path):
    repo = tmp_path / "repo"
    (repo / SOURCE).parent.mkdir(parents=True)
    (repo / SOURCE).write_text("interface Api { void get(); void create(); void update(); }\n")
    (repo / "publish.json").write_bytes(json.dumps({"modules": [
        {"name": API, "version": "36.2.0", "type": "", "breakingEndpoints": ["old"]},
        {"name": OTHER, "version": "1.0.9", "type": "breaking", "breakingEndpoints": ["old"]},
    ]}, indent=2).replace("\n", "\r\n").encode() + b"\r\n")
    git(tmp_path, "init", "-q", "-b", "ticket")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.org")
    git(tmp_path, "config", "core.autocrlf", "false")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", commit(tmp_path))
    manifest(tmp_path, "checkout-branch", start="", since="")
    return tmp_path


def run(ws, *args, round_no=0, check=True):
    env = dict(os.environ, MYORCH_WORKSPACE=str(ws), MYORCH_PROJECT_BASE="main", MYORCH_ROUND=str(round_no))
    return subprocess.run([TOOL, *args], env=env, text=True, capture_output=True, check=check)


def test_md_18313_delete_continue_and_correct_verdict(ws):
    path = ws / "repo/publish.json"
    original = path.read_bytes()
    (ws / "repo" / SOURCE).unlink()
    commit(ws)
    manifest(ws, "develop", publish={API: REMOVAL})
    run(ws)
    expected = original.replace(b"36.2.0", b"36.2.1").replace(b'"type": ""', b'"type": "breaking"')
    expected = expected.replace(b'[\r\n        "old"\r\n      ]', b'[]', 1)
    assert path.read_bytes() == expected
    assert git(ws, "diff", "--name-only", "origin/main...HEAD").splitlines() == [SOURCE, "publish.json"]
    assert not git(ws, "status", "--porcelain")
    head = git(ws, "rev-parse", "HEAD")
    manifest(ws, "checkout-branch", start="", since=head)
    run(ws)
    assert git(ws, "rev-parse", "HEAD") == head
    (ws / "repo" / SOURCE).write_text(git(ws, "show", f"origin/main:{SOURCE}").replace("}", "void list(); }"))
    commit(ws)
    manifest(ws, "fix.r1", publish={API: ADDITION})
    run(ws, round_no=1)
    assert path.read_bytes() == expected.replace(b'"type": "breaking"', b'"type": ""', 1)


def test_cross_module_move_preserves_changed_version_and_checks_final_commit(ws):
    repo = ws / "repo"
    path = repo / "publish.json"
    path.write_bytes(path.read_bytes().replace(b"36.2.0", b"36.3.0").rstrip())
    (repo / "backend/catalog").mkdir()
    (repo / SOURCE).rename(repo / "backend/catalog/Api.java")
    commit(ws)
    assert json.loads(run(ws, "--list").stdout.splitlines()[-1]) == [API, OTHER]
    manifest(ws, "fix.r3", publish={API: REMOVAL, OTHER: ADDITION})
    (ws / "project").mkdir()
    (ws / "project/checks.sh").write_text(
        'git show HEAD:publish.json > "$CHECKS_DIR/checked.json"\n'
        'echo \'{"passed":true}\' > "$CHECKS_DIR/result.json"\n')
    result = run(ws, "--max-rounds", "3", round_no=3)
    assert json.loads(result.stdout)["outputs"]["modules"] == [API, OTHER]
    checked = ws / "docs/ci/publish-r3"
    assert "publish.json" in (checked / "changed.txt").read_text().splitlines()
    assert (checked / "checked.json").read_bytes() == path.read_bytes()
    assert path.read_bytes().endswith(b"}")
    assert json.loads(path.read_bytes())["modules"] == [
        {"name": API, "version": "36.3.0", "type": "breaking", "breakingEndpoints": []},
        {"name": OTHER, "version": "1.0.10", "type": "", "breakingEndpoints": []},
    ]


def test_from_branch_ignores_inherited_module_and_similar_prefix(ws):
    (ws / "repo" / SOURCE).unlink()
    manifest(ws, "checkout-branch", start=commit(ws), since="")
    (ws / "repo/backend/catalog-extra").mkdir()
    (ws / "repo/backend/catalog-extra/file").touch()
    head = commit(ws)
    assert json.loads(run(ws).stdout)["outputs"]["modules"] == []
    assert git(ws, "rev-parse", "HEAD") == head and not git(ws, "status", "--porcelain")


@pytest.mark.parametrize("content", [None, b'{"services":["a"]}\n'])
def test_other_projects_do_not_need_decisions(ws, content):
    path = ws / "repo/publish.json"
    if content is None:
        path.unlink()
    else:
        path.write_bytes(content)
    (ws / "repo" / SOURCE).unlink()
    head = commit(ws)
    assert json.loads(run(ws).stdout)["outputs"]["modules"] == []
    assert git(ws, "rev-parse", "HEAD") == head and not git(ws, "status", "--porcelain")


@pytest.mark.parametrize("invalid", [None, {"breaking": "false", "evidence": "added"}, {"breaking": False}])
def test_bad_or_missing_decision_stops_before_any_write(ws, invalid):
    (ws / "repo" / SOURCE).unlink()
    (ws / "repo/backend/catalog").mkdir()
    (ws / "repo/backend/catalog/Api.java").touch()
    head = commit(ws)
    manifest(ws, "develop", publish={API: REMOVAL, **({OTHER: invalid} if invalid else {})})
    result = run(ws, check=False)
    assert result.returncode and OTHER in result.stderr
    assert git(ws, "rev-parse", "HEAD") == head and not git(ws, "status", "--porcelain")
