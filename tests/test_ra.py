"""Isolated CK1/CK3 checks. Set MYORCH_QA_PACK to a local qa/ to exercise verified.py too."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from temporalio.client import WorkflowFailureError
from temporalio.worker import Worker

from myorch.channels.auth import CURRENT_KIND, CURRENT_USER
from myorch.channels.relay import NotAllowed, Relay
from myorch.core import ra
from myorch.core.events import derive_events
from myorch.core.flow import load_flow, render_template
from myorch.core.manifest import Manifest
from myorch.core.run import Mandate, RunState
from myorch.engines.temporal import client as tc
from myorch.engines.temporal.activities import Activities
from myorch.engines.temporal.models import ApproveInput, FlowInput
from myorch.engines.temporal.workflow import FlowWorkflow
from myorch.flowfile import read_flow_file
from myorch.storage.events import EventLog
from myorch.ui.app import create_app
from myorch.ui.service import Service
from test_auth import call
from test_retry_session_workflow import Runner, Store, client, replay, run_flow, wait_for  # noqa: F401
from test_run_pages import Visibility
from test_test_case_flows import PROJECT, REPO, advance

CK1 = read_flow_file(REPO / "flows/ck1-ra-verify.yaml", {}, PROJECT)
CK3 = read_flow_file(REPO / "flows/ck3-test-case-plan.yaml", {}, PROJECT)
REQ = ra.digest(["requirement"])
PASS = {"verdict": "PASS", "scope": ["Save a draft"], "excluded": ["Published orders"],
        "acceptance": [{"id": "AC-1", "source": "Description §2", "expected": "Show the last saved time."}],
        "technical": [{"file": "draft.js", "line": 1, "fact": "saveDraft persists the timestamp."}],
        "questions": [], "gaps": []}
RETURN = {**PASS, "verdict": "RETURN", "questions": ["Who can update a draft?", "When should a draft expire?"]}


def outputs(run_id, review):
    value = {"run": run_id, "ticket": "MD-7", "requirement": REQ, "preBase": "b" * 40, "review": review}
    return {"requirement": {"key": "MD-7", "requirement": REQ}, "snapshot": {"pre_base": "b" * 11},
            "assess": {"value": value, "version": ra.digest(value)}, "refresh": {"requirement": REQ},
            "conclusion": {"version": ra.digest(value), "requirement": REQ, "proceed": True, "verdict": "PASS"}}


def review_state(run_id="ra-1", review=RETURN):
    s = RunState.create(run_id, CK1, {"ticket": "7"}, project=PROJECT)
    s.mandate = Mandate(initiator="ann", requested_at="2026-12-25T10:00:00Z", request=s.inputs, flow={"name": ra.FLOW})
    s.deciders_on = True
    advance(s, outputs(run_id, review))
    ra.assess(s, "assess.r1")
    s.open_questions(ra.GATE)
    s.instances[ra.GATE].status = "waiting_approval"
    return s


def command(s, action="approve", **kw):
    return ra.Command(binding=ra.binding(s), by="ann", action=action, **kw)


@pytest.mark.parametrize("bad", [{**PASS, "technical": []}, {**PASS, "scope": []}, {},
                                  {**RETURN, "verdict": "PASS"}, {**RETURN, "questions": ["q", "q"]}])
def test_invalid_review_fails_closed(bad):
    with pytest.raises(ValueError):
        review_state(review=bad)


def test_gate_is_bound_and_a_return_is_final():
    s = review_state(review={**PASS, "verdict": "BLOCKED", "gaps": ["Missing contract"]})
    q = s.questions[ra.GATE][0]
    assert q.id.startswith("G-")
    cmd = command(s, "answer", question=q.id, text="See contract v2")
    for field, wrong in (("ticket", "MD-8"), ("run", "ra-2"), ("round", 2), ("revision", 1),
                         ("requirement", ra.digest("other")), ("version", ra.digest("other")), ("resume", 1)):
        with pytest.raises(ValueError):
            ra.apply(s, cmd.model_copy(update={"binding": cmd.binding.model_copy(update={field: wrong})}), "now")
    ra.apply(s, cmd, "t1")
    ra.apply(s, command(s, "reject"), "t2")
    assert ra.detail(s)["phase"] == "rejected"
    with pytest.raises(ValueError):
        ra.apply(s, command(s), "t3")
    assert not ra.released(s, "p", "MD-7", cmd.binding.version)


async def test_timeout_checks_exact_receipt_without_resending():
    s = review_state()
    cmd = command(s, "answer", question=s.questions[ra.GATE][0].id, text="Owner")
    ra.apply(s, cmd, "t")
    handle = Mock(execute_update=AsyncMock(side_effect=TimeoutError), query=AsyncMock(return_value=s))
    engine = Mock(get_workflow_handle=Mock(return_value=handle))
    await tc.decide_ra(engine, cmd)
    handle.execute_update.assert_awaited_once()
    handle.query.assert_awaited_once()
    with pytest.raises(ValueError, match="not confirmed"):
        await tc.decide_ra(engine, cmd.model_copy(update={"text": "Different"}))


async def test_read_only_legacy_ck1_replay(client):
    old = "flow: ck1-ra-verify\nsteps:\n  - {id: conclusion, harness: script, profile: p, prompt: old}"
    state, history = await run_flow(client, Runner(), old)
    assert ra.detail(state) == {"phase": "legacy"} and not state.ra_decisions
    await replay(history)


class RAStore(Store):
    def read_manifest(self, run_id, iid):
        out = outputs(run_id, RETURN if iid == "assess.r1" and run_id != "ra-auto" else PASS)
        return Manifest(step_id=iid, outputs=out.get(iid.split(".")[0], {}))


async def test_restart_concurrent_answers_explicit_recheck_and_replay(client, tmp_path):
    runner = Runner()
    events = EventLog(tmp_path / "events.db")
    activities = Activities(RAStore(), runner, None, events=events)
    with ThreadPoolExecutor(max_workers=4) as executor:
        def worker():
            return Worker(client, task_queue="local-ra", workflows=[FlowWorkflow], activities=activities.all(),
                          activity_executor=executor)

        async def start(rid):
            return await client.start_workflow(FlowWorkflow.run, FlowInput(flow_yaml=CK1, initiator="ann",
                inputs={"ticket": "7"}), id=rid, task_queue="local-ra")

        async with worker():
            h = await start("ra-1")
            s = await wait_for(h, lambda st: ra.detail(st)["phase"] == "questions")
            q1, q2 = s.questions[ra.GATE]
            await h.signal(FlowWorkflow.approve, ApproveInput(step_id=ra.GATE, approver="ann"))
            with pytest.raises(ValueError):
                await tc.decide_ra(client, command(s).model_copy(update={"by": "eve"}))
            writes = [command(s, "answer", question=q1.id, text=t) for t in ("Owner", "Admin")]
            results = await asyncio.gather(*(tc.decide_ra(client, cmd) for cmd in writes), return_exceptions=True)
            assert sum(isinstance(r, ValueError) for r in results) == 1
            await tc.decide_ra(client, writes[results.index(None)])
            s = await h.query(FlowWorkflow.status)
            assert ra.binding(s).revision == 1
            with pytest.raises(ValueError, match="every required"):
                await tc.decide_ra(client, command(s))
        async with worker():
            s = await h.query(FlowWorkflow.status)
            assert ra.detail(s)["phase"] == "questions"
            await tc.decide_ra(client, command(s, "answer", question=q2.id, text="30 days"))
            s = await h.query(FlowWorkflow.status)
            assert ra.detail(s)["phase"] == "approval" and not s.ra_decisions
            approve = command(s)
            await asyncio.gather(tc.decide_ra(client, approve), tc.decide_ra(client, approve))
            s = await wait_for(h, lambda st: st.loops["ra-review"].round == 2 and ra.detail(st)["phase"] == "approval")
            assert len(s.ra_decisions) == 1 and s.ra_decisions[0].kind == "recheck"
            assert s.ra_decisions[0].answers[1].answer == "30 days"
            assert not ra.released(s, "", "MD-7", ra.binding(s).version)
            assert not any(r.step.id == "conclusion" for r in runner.requests)
            await tc.decide_ra(client, command(s))
            end = await h.result()
            assert [d.kind for d in end.ra_decisions] == ["recheck", "approved"]
            assert ra.detail(end)["phase"] == "released"
            assert [r.step.id for r in runner.requests].count("conclusion") == 1
            assert not end.follow_ups
            await replay(await h.fetch_history())
            auto = await (await start("ra-auto")).result()
            version = ra.binding(auto).version
            assert auto.ra_decisions[0].kind == "auto" and ra.released(auto, "", "MD-7", version)
            assert not ra.released(auto, "other", "MD-7", version)
            assert not ra.released(auto, "", "MD-8", version)
            assert not ra.released(auto, "", "MD-7", ra.digest("stale"))
            returned = await start("ra-return")
            waiting = await wait_for(returned, lambda st: ra.detail(st)["phase"] == "questions")
            await tc.decide_ra(client, command(waiting, "reject"))
            with pytest.raises(WorkflowFailureError):
                await returned.result()
            rejected = await returned.query(FlowWorkflow.status)
            assert ra.detail(rejected)["phase"] == "rejected" and rejected.instances["conclusion"].status == "blocked"
            assert events.ra_phases(["ra-1", "ra-auto", rejected.run_id]) == {
                "ra-1": "released", "ra-auto": "released", rejected.run_id: "rejected"}
            assert not ra.released(rejected, "", "MD-7", ra.binding(waiting).version)


async def test_list_never_loads_ra_details_and_off_page_authorization(tmp_path, monkeypatch):
    events = EventLog(tmp_path / "events.db")
    engine = Visibility()
    for i in range(5):
        s = review_state(f"ra-{i}")
        engine.add(str(5 - i), s.run_id)
        events.append(s.run_id, [(e.key, e.kind, e.step, e.data) for e in derive_events(s, detail=True)])
    relay = Relay(engine, None, events, tmp_path, tmp_path)
    listing = AsyncMock(return_value=[(f"ra-{i}", "RUNNING") for i in range(5)])
    monkeypatch.setattr(tc, "list_runs", listing)
    status = AsyncMock(return_value=s)
    monkeypatch.setattr(tc, "get_status", status)
    relay.read_texts = AsyncMock(return_value=[CK1, None, None])
    svc = Service(relay, tmp_path, tmp_path, "ann")
    page = await svc.runs(limit=1)
    assert page["runs"][0]["ra_phase"] == "questions"
    assert len(page["runs"]) == 1 and len(page["inbox"]) == 5 and "Who can" not in str(page)
    listing.assert_awaited_once()
    first = await svc.run_page(scope="running", limit=3)
    assert [r["run_id"] for r in first["runs"]] == ["ra-0", "ra-1", "ra-2"]
    assert all(r["ra_phase"] == "questions" and "inputs" not in r for r in first["runs"])
    assert len(first["inbox"]) == 5 and "Who can" not in str(first)
    assert len(engine.sizes) <= 3
    tail = await svc.run_page(scope="running", limit=3, cursor=first["next_cursor"])
    assert [r["run_id"] for r in tail["runs"]] == ["ra-3", "ra-4"]
    status.assert_not_awaited()
    relay.read_texts.assert_not_awaited()
    detail = await svc.run_detail("ra-4")
    assert (await svc.ra_detail("ra-4", detail))["phase"] == "questions"
    for q, phase in zip(s.questions[ra.GATE], ("questions", "approval")):
        ra.apply(s, command(s, "answer", question=q.id, text="Saved reply"), "t")
        events.append(s.run_id, [(e.key, e.kind, e.step, e.data) for e in derive_events(s, detail=True)])
        row = (await svc.run_page(scope="running", label="ra-4", mine=True))["runs"][0]
        assert row["ra_phase"] == phase and "Saved reply" not in str(row)
    status.assert_awaited_once()
    relay.sees_run = AsyncMock(return_value=False)
    with pytest.raises(NotAllowed):
        await relay.decide_ra("ra-4", {}, via="web", account="eve")
    relay.sees_run = AsyncMock(return_value=True)
    with pytest.raises(NotAllowed):
        await relay.decide_ra("ra-4", {"viewer": "ann", "by": "eve"}, via="web", account="ann")


async def test_console_authorizes_viewer_and_binds_authenticated_decider(tmp_path, monkeypatch):
    s = review_state()
    relay = Relay(None, None, EventLog(tmp_path / "events.db"), tmp_path, tmp_path)
    app = create_app(client=None, store=None, config=tmp_path, kb_root=tmp_path, data_root=tmp_path,
                     port=8765, relay=relay)
    monkeypatch.setattr(tc, "get_status", AsyncMock(return_value=s))
    send = AsyncMock()
    monkeypatch.setattr(tc, "decide_ra", send)
    data = {"binding": ra.binding(s).model_dump(), "action": "answer", "viewer": "ann",
            "question": s.questions[ra.GATE][0].id, "text": "Owner"}

    async def post(**changes):
        return (await call(app, "POST", "/api/runs/ra-1/do/ra", host="localhost:8765",
                           body={**data, **changes}, headers={"X-Myorch-UI": "1"}))["status"]

    user = CURRENT_USER.set("eve")
    kind = CURRENT_KIND.set("session")
    try:
        relay.sees_run = AsyncMock(return_value=False)
        assert (await call(app, "GET", "/api/runs/ra-1", host="localhost:8765"))["status"] == 404
        assert await post() == 404
        relay.sees_run = AsyncMock(return_value=True)
        assert await post(viewer="eve") == 403
        CURRENT_USER.set("ann")
        CURRENT_KIND.set("token")
        assert await post(action="approve") == 403
        CURRENT_KIND.set("session")
        assert await post(viewer="eve") == 403
        assert await post(binding={**data["binding"], "run": "ra-2"}) == 409
        send.assert_not_awaited()
        assert await post() == 200
        assert send.await_args.args[1].by == "ann"
    finally:
        CURRENT_USER.reset(user)
        CURRENT_KIND.reset(kind)


def test_offline_pack_conclusion_and_ck3(tmp_path):
    if not os.getenv("MYORCH_QA_PACK"):
        pytest.skip("set MYORCH_QA_PACK to the local qa/ directory")
    pack = Path(os.environ["MYORCH_QA_PACK"])
    ws = tmp_path / "ra-1"
    (ws / "project").mkdir(parents=True)
    (ws / "project/qa").symlink_to(pack)
    root = ws / "docs/qa"
    (root / "input/requirement").mkdir(parents=True)
    (root / "input/requirement/requirement.md").write_text("# MD-7 Drafts\nSave a draft")
    (root / "context.json").write_text(json.dumps({"ticket": "MD-7", "preBase": "b" * 40}))
    (ws / "code/pre").mkdir(parents=True)
    (ws / "code/pre/draft.js").write_text("function saveDraft() {}")
    source = tmp_path / "in/verify-ra.r1"
    source.mkdir(parents=True)
    (tmp_path / "out").mkdir()
    manifest = tmp_path / "out/manifest.json"

    def script(flow, step, ctx, run=ws):
        text = render_template(load_flow(flow).step(step).prompt, ctx).replace("/sandbox/", str(tmp_path) + "/")
        subprocess.run(["bash", "-c", text], check=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
            "MYORCH_WORKSPACE": str(run), "MYORCH_RUN_ID": run.name, "MYORCH_INPUT_TICKET": "7", "MYORCH_INPUT_RA_RUN": ws.name})
        return json.loads(manifest.read_text())["outputs"]

    for review in (RETURN, PASS):
        (source / "review.json").write_text(json.dumps(review))
        out = script(CK1, "assess", {"loop": {"round": 1}})
        assert out["version"] == ra.digest(out["value"]) and out["value"]["review"] == review
        ctx = {"approvals": {ra.GATE: {"subject": out["version"]}},
               "steps": {"refresh": {"outputs": {"requirement": out["value"]["requirement"]}}}}
        if review == RETURN:
            with pytest.raises(subprocess.CalledProcessError):
                script(CK1, "conclusion", ctx)
    plan = tmp_path / "plan"
    (plan / "observed").mkdir(parents=True)
    (plan / "observed/ra-1").symlink_to(ws)
    (plan / "project").symlink_to(ws / "project")
    (plan / "docs/qa").mkdir(parents=True)
    (plan / "docs/qa/input").symlink_to(root / "input")
    # A revised PASS exists on disk during approval, but it has no final manifest yet.
    with pytest.raises(subprocess.CalledProcessError):
        script(CK3, "baseline", {}, plan)
    assert script(CK1, "conclusion", ctx)["proceed"]
    target = ws / ".myorch/steps/conclusion/out"
    target.mkdir(parents=True)
    (target / "manifest.json").write_bytes(manifest.read_bytes())
    assert script(CK3, "baseline", {}, plan)["version"] == out["version"]
    # Legacy CK1 called the pack directly and recorded no approval.
    legacy = subprocess.check_output(["python3", str(pack / "bin/verified.py"), "conclusion", str(source / "review.json")],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "MYORCH_WORKSPACE": str(ws),
             "MYORCH_RUN_ID": ws.name, "MYORCH_INPUT_TICKET": "7"})
    (target / "manifest.json").write_bytes(legacy)
    assert script(CK3, "baseline", {}, plan)["version"] == out["version"]
    (root / "input/requirement/requirement.md").write_text("# MD-7 Drafts\nChanged scope")
    with pytest.raises(subprocess.CalledProcessError):
        script(CK3, "baseline", {}, plan)
