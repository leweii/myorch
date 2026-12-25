"""Flows are told apart by role, not by name (core.flow.role_of, flowfile.find_flow)."""

from __future__ import annotations

from pathlib import Path

import pytest

from myorch.core.flow import load_flow, role_of
from myorch.flowfile import find_flow, flow_meta


def test_the_role_comes_from_the_declaration_or_the_name():
    assert role_of("development") == "development"  # old runs
    assert (role_of("ck-development"), role_of("blog-review"), role_of("ck-eval")) == ("development", "review", "eval")
    assert role_of("my-thing") is None and role_of("ship", "development") == "development"


def test_old_names_reuse_unchanged_roles_but_see_edits_and_ambiguity(tmp_path, monkeypatch):
    from myorch import flowfile

    current = tmp_path / "current.yaml"
    current.write_text("role: development\n")
    reads = []

    def read(path):
        reads.append(path)
        return flow_meta(path)

    monkeypatch.setattr(flowfile, "flow_meta", read)
    assert flowfile.renamed_flow(tmp_path, "development") == current
    assert flowfile.renamed_flow(tmp_path, "ck-development") == current
    assert reads == [current]
    other = tmp_path / "other.yaml"
    other.write_text("role: development\n")
    assert flowfile.renamed_flow(tmp_path, "development") is None
    current.write_text("role: review\n")
    assert flowfile.renamed_flow(tmp_path, "development") == other
    other.unlink()
    assert flowfile.renamed_flow(tmp_path, "development") is None


def test_a_flow_for_one_project_refuses_another():
    f = load_flow("flow: ck-development\nrole: development\nprojects: [mdm]\nsteps:\n  - {id: a, harness: script, profile: p}\n")
    assert f.kind == "development"
    f.check_project("mdm")
    with pytest.raises(ValueError, match="only for projects mdm"):
        f.check_project("blog")


def test_the_projects_own_flow_is_found_by_role(tmp_path: Path):
    for name, extra in (("ck-eval", "projects: [mdm]\n"), ("demo-eval", "projects: [demo]\n"), ("eval", "")):
        (tmp_path / f"{name}.yaml").write_text(f"flow: {name}\nrole: eval\n{extra}steps: []\n")
    assert find_flow(tmp_path, "eval", "mdm").name == "ck-eval.yaml"
    assert find_flow(tmp_path, "eval", "blog").name == "eval.yaml"  # nothing of its own: the general one
    assert flow_meta(tmp_path / "demo-eval.yaml") == {"flow": "demo-eval", "role": "eval", "projects": ["demo"], "file": "demo-eval.yaml"}
    with pytest.raises(ValueError, match="No .* flow for project"):
        find_flow(tmp_path, "sweep", "mdm")


REPO_FLOWS = Path(__file__).resolve().parent.parent / "flows"


def test_an_old_flow_name_finds_the_one_flow_of_its_role():
    """development became ck2-development (2026-12-23): old runs, sessions and scripts still say development."""
    from myorch.flowfile import renamed_flow
    from myorch.runs import flow_inputs_of

    now = REPO_FLOWS / "ck2-development.yaml"
    assert renamed_flow(REPO_FLOWS, "development") == now and renamed_flow(REPO_FLOWS, "ck-development") == now
    assert renamed_flow(REPO_FLOWS, "review") is None              # still has its own file
    assert renamed_flow(REPO_FLOWS, "test-case-ra-verify") is None  # no role in the name: not guessed
    assert "from_run" in flow_inputs_of(REPO_FLOWS)("development")  # an old run's inputs still have their specs


def test_ck_flows_are_listed_first_in_their_numbers_order():
    from myorch.core.inputs import role_view

    names = ["review", "ck4-test-case-verify", "test-case-plan", "ck2-development", "ck1-ra-verify", "ck3-test-case-plan"]
    roles = {"review": "review", "ck2-development": "development"}
    listed = sorted(names, key=lambda n: (role_view(roles.get(n, "qa"), {"flow": n})["order"], n))
    assert listed == ["ck1-ra-verify", "ck2-development", "ck3-test-case-plan", "ck4-test-case-verify", "review", "test-case-plan"]
    assert role_view("development", {"flow": "ck2-development"})["default"]  # still the task the console selects first
