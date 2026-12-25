"""Console pages use real SQLite events and a keyset-paged stand-in for Temporal visibility."""

import asyncio
import re
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from temporalio.service import RPCError, RPCStatusCode

from myorch.channels.relay import Relay
from myorch.storage.docker_volume import DockerVolumeStore
from myorch.storage.events import EventLog
from myorch.ui.app import create_app
from myorch.ui.service import Service
from test_auth import call


class Visibility:
    def __init__(self):
        self.rows = {}
        self.sizes = []

    def add(self, execution, rid, status="RUNNING"):
        self.rows[execution] = SimpleNamespace(id=rid, run_id=execution, status=SimpleNamespace(name=status))

    def list_workflows(self, query, *, page_size=100, next_page_token=None):
        ids = re.findall("'([^']+)'", query.split("WorkflowId IN ")[1]) if "WorkflowId IN " in query else None
        rows = [w for key, w in sorted(self.rows.items(), reverse=True)
                if (not next_page_token or key < next_page_token.decode())
                and (ids is None or w.id in ids)
                and ("ExecutionStatus" not in query or w.status.name == "RUNNING")]
        self.sizes.append(page_size)

        class Page:
            async def fetch_next_page(self):
                self.current_page = rows[:page_size]
                self.next_page_token = rows[page_size - 1].run_id.encode() if len(rows) > page_size else None

            async def __aiter__(self):
                for row in rows:
                    yield row

        return Page()


@pytest.fixture
def svc(tmp_path):
    store = SimpleNamespace(read_file=lambda path: (
        "flow: demo\nsteps: [{id: work, harness: script, profile: read-only, prompt: 'true'}]"
        if path.endswith("flow.yaml") else None))
    store.read_texts = lambda paths: [store.read_file(path) for path in paths]
    relay = Relay(Visibility(), store, EventLog(tmp_path / "events.db"), tmp_path, tmp_path)
    return Service(relay, tmp_path, tmp_path, "me")


def start(svc, rid, **fields):
    data = dict(project="a", initiator="me", requested_at="2026-12-25T00:00:00Z", flow="demo",
                flow_file=".myorch/flow.yaml", inputs={"task": "not in sidebar"})
    svc.relay.events_log.append(rid, [("started", "run_started", "", {**data, **fields})])


def ids(page):
    return [r["run_id"] for r in page["runs"]]


async def test_http_paging_is_opt_in_and_choices_are_independent(svc, tmp_path):
    for i in range(21):
        start(svc, f"old-{i}")
    app = create_app(client=svc.relay.client, store=svc.relay.store, config=tmp_path, kb_root=tmp_path,
                     data_root=tmp_path, port=8800, relay=svc.relay)

    async def get(query):
        return await call(app, "GET", "/api/runs", host="localhost:8800", query=query)

    old = (await get("limit=21"))["json"]
    assert len(old["runs"]) == 21 and "next_cursor" not in old
    page = (await get("scope=all"))["json"]
    assert len(page["runs"]) == 20 and "inputs" not in page["runs"][0] and "_live" not in page
    assert ids((await get("scope=all&cursor=" + page["next_cursor"]))["json"]) == ["old-0"]
    assert (await get("scope=all&limit=101"))["status"] == 400
    assert (await get("scope=all&choices=1"))["json"]["runs"][0]["inputs"]["task"] == "not in sidebar"


async def test_resume_and_retention_boundary_with_tied_starts(svc):
    engine = svc.relay.client
    for rid in ("old", "mid", "new", "resumed"):
        start(svc, rid)
    svc.relay.events_log.append("old", [("end", "run_finished", "", {"status": "succeeded"})])
    engine.add("4", "resumed")
    engine.add("3", "new")
    engine.add("2", "resumed", "FAILED")
    engine.add("1", "mid", "COMPLETED")
    first = await svc.run_page(limit=2)
    assert ids(first) == ["resumed", "new"] and "inputs" not in first["runs"][0]
    second = await svc.run_page(limit=2, cursor=first["next_cursor"])
    assert ids(second) == ["mid", "old"] and second["next_cursor"] is None
    assert second["runs"][-1]["status"] == "COMPLETED"
    assert (await svc.run_detail("resumed"))["status"] == "running"


async def test_sparse_search_checks_latest_execution_only_for_hits(svc, monkeypatch):
    from myorch.channels.relay import tc

    for i in range(24):
        start(svc, f"r-{i}", labels=["MD-7"] if i == 1 else [])
        svc.relay.client.add(f"{i:02}", f"r-{i}", "COMPLETED")
    checked = AsyncMock(wraps=tc.latest_runs)
    monkeypatch.setattr(tc, "latest_runs", checked)
    result = await svc.run_page(label="MD-7")
    assert ids(result) == ["r-1"] and not result["next_cursor"]
    assert all(set(call.args[1]) <= {"r-1"} for call in checked.await_args_list)


async def test_filtered_search_goes_past_recent_window_and_keeps_inbox(svc):
    svc.directory = SimpleNamespace(visible=lambda user, p: p in {"a", "b"})
    svc.relay.cfg.identities["me"] = {"former": "former"}
    start(svc, "parent-1", labels=["MD-101"], initiator="former")
    start(svc, "child-1", inputs={"run": "parent-1"})
    for i in range(510):
        start(svc, f"other-{i}", project="hidden" if i % 2 else "b", labels=["MD-101"])
    start(svc, "waiting", initiator="other", labels=["MD-101"])
    svc.relay.client.add("1", "waiting")
    svc.relay.events_log.append("waiting", [("ask", "question", "work", {"question": "Go?"})])
    spec = dict(limit=1, project="a", label="101", mine=True)
    first = await svc.run_page(**spec)
    assert ids(first) == ["child-1"]
    assert [w["run_id"] for w in first["inbox"]] == ["waiting"]
    last = await svc.run_page(**spec, cursor=first["next_cursor"])
    assert ids(last) == ["parent-1"] and not last["next_cursor"]
    assert not ids(await svc.run_page(**spec, scope="running"))
    assert ids(await svc.run_page(label="PARENT-")) == ["parent-1"]
    assert "hidden" not in {r["project"] for r in (await svc.run_page(label="101"))["runs"]}
    for change in ({"mine": False}, {"project": "b"}, {"scope": "running"}, {"label": "other"}):
        with pytest.raises(ValueError, match="cursor"):
            await svc.run_page(**(spec | change), cursor=first["next_cursor"])


async def test_running_page_tracks_status_and_survives_deleted_anchor(svc):
    engine = svc.relay.client
    for i in range(45):
        rid = f"r-{i:02}"
        start(svc, rid)
        engine.add(rid, rid)
    first = await svc.run_page(scope="running")
    assert len(ids(first)) == 20 and ids(first)[-1] == "r-25"
    assert engine.sizes == [20, 1]
    start(svc, "r-45")
    engine.add("r-45", "r-45")
    del engine.rows["r-25"]
    engine.add("r-23", "r-23", "COMPLETED")
    second = await svc.run_page(scope="running", cursor=first["next_cursor"])
    assert len(ids(second)) == 20 and ids(second)[0] == "r-24" and "r-23" not in ids(second)
    assert (await svc.run_detail("r-23"))["status"] == "succeeded"
    third = await svc.run_page(scope="running", cursor=second["next_cursor"])
    assert ids(third) == ["r-03", "r-02", "r-01", "r-00"] and third["next_cursor"] is None
    for rid in ids(third):
        engine.add(rid, rid, "COMPLETED")
    assert not ids(await svc.run_page(scope="running", cursor=second["next_cursor"]))
    for invalid in ({"cursor": "oops"}, {"limit": 0}, {"limit": 101}, {"scope": "nope"}):
        with pytest.raises(ValueError):
            await svc.run_page(**invalid)


async def test_legacy_labels_and_project_helper_do_not_block_the_loop(svc, tmp_path, monkeypatch):
    from myorch.channels import relay

    main = threading.get_ident()
    original = relay.label_index

    def labels(*args):
        assert threading.get_ident() != main
        return original(*args)

    def projects():
        assert threading.get_ident() != main
        return []

    monkeypatch.setattr(relay, "label_index", labels)
    svc.relay.store.project_list = projects
    start(svc, "old-1", labels=["MD-7"])
    assert (await svc.relay.runs())[0]["labels"] == ["MD-7"]
    app = create_app(client=svc.relay.client, store=svc.relay.store, config=tmp_path, kb_root=tmp_path,
                     data_root=tmp_path, port=8800, relay=svc.relay)
    assert (await call(app, "GET", "/api/projects", host="localhost:8800"))["status"] == 200


async def test_detail_batches_volume_files_and_reuses_request(svc, tmp_path):
    store = svc.relay.store = DockerVolumeStore()
    calls = []

    def helper(script):
        calls.append(script)
        return subprocess.check_output(["sh", "-c", script.replace("/v/", f"{tmp_path}/")], text=True)

    store._sh = helper
    start(svc, "r-1")
    root = tmp_path / "runs/r-1"
    (root / ".myorch").mkdir(parents=True)
    (root / ".myorch/flow.yaml").write_text("flow: demo\nsteps: [{id: work, harness: script, profile: read-only}]")
    (root / "docs/external").mkdir(parents=True)
    text = "a.b\n@@FILE\n" * 40
    (root / "docs/external/request.md").write_text(text)
    for _ in range(2):
        detail = await svc.run_detail("r-1")
        assert detail["knowledge"] == []
        assert (await svc.conversation("r-1", detail))["items"][0]["text"] == text
    assert len(calls) == 1


async def test_queue_and_overflow_are_unavailable_not_failed(svc, tmp_path):
    engine = svc.relay.client
    engine.add("1", "queued")
    engine.add("2", "legacy")
    start(svc, "legacy", flow_file="")
    engine.get_workflow_handle = lambda rid: SimpleNamespace(query=query)
    query = AsyncMock(side_effect=RPCError("consistent query buffer is full", RPCStatusCode.RESOURCE_EXHAUSTED, b""))
    svc.relay.store.run_records = lambda ids: []
    app = create_app(client=engine, store=svc.relay.store, config=tmp_path, kb_root=tmp_path,
                     data_root=tmp_path, port=8800, relay=svc.relay)

    async def get(path, params=""):
        return await call(app, "GET", path, host="localhost:8800", query=params)

    for params in ("scope=running", ""):
        listing = await get("/api/runs", params)
        assert [r["status"] for r in listing["json"]["runs"]] == ["RUNNING", "RUNNING"]
    queued = await get("/api/runs/queued")
    assert queued["status"] == 503 and "first run events" in queued["json"]["error"]
    query.assert_not_awaited()
    responses = await asyncio.gather(*(get("/api/runs/legacy") for _ in range(12)))
    query.assert_awaited_once()
    assert all(r["status"] == 503 and "status" not in r["json"] and "retry-after" in r["headers"] for r in responses)
    start(svc, "queued")
    assert (await get("/api/runs/queued"))["json"]["status"] == "running"
    assert (await get("/api/runs/absent"))["status"] == 404


async def test_detail_reads_are_bounded_and_finish_events_need_no_visibility(svc):
    peak = active = 0

    async def read(rid):
        nonlocal peak, active
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(.01)
        active -= 1
        return "RUNNING"

    svc.relay.run_status = AsyncMock(side_effect=read)
    svc.relay.runs = AsyncMock(side_effect=AssertionError("detail must not wait for list"))
    for i in range(10):
        start(svc, f"r-{i}")
    await asyncio.gather(*(svc.run_detail(f"r-{i}") for i in range(10)))
    assert 1 < peak <= 4
    svc.relay.events_log.append("r-0", [("finish", "run_finished", "", {"status": "failed"})])
    assert (await svc.run_detail("r-0"))["status"] == "failed"
    assert svc.relay.run_status.await_count == 10
    svc.relay.events_log.append("r-0", [("resume", "run_resumed", "", {"steps": ["work"]})])
    assert (await svc.run_detail("r-0"))["status"] == "running"
    assert svc.relay.run_status.await_count == 11


async def test_cli_waiting_hints_use_events_and_obey_permissions(svc, tmp_path, monkeypatch):
    from myorch.cli import _waiting_steps

    monkeypatch.setenv("MYORCH_EVENTS_DIRECT", "1")
    for rid in ("shown", "hidden", "restricted"):
        start(svc, rid, project="b" if rid == "hidden" else "a", deciders=[] if rid == "restricted" else None)
        svc.relay.events_log.append(rid, [("ask", "question", "work", {"question": "ok?"})])
    assert await _waiting_steps(tmp_path, ["shown"]) == {"shown": ["work"]}
    app = create_app(client=svc.relay.client, store=svc.relay.store, config=tmp_path, kb_root=tmp_path,
                     data_root=tmp_path, port=8800, relay=svc.relay, directory=SimpleNamespace(visible=lambda user, p: p == "a"))
    r = await call(app, "GET", "/api/waiting", host="localhost:8800", query="runs=shown,hidden,restricted")
    assert r["json"] == {"shown": ["work"]}


async def test_host_cli_batches_hints_and_warns_if_console_is_unavailable(tmp_path, monkeypatch, capsys):
    from myorch.channels import claude_code
    from myorch.cli import _waiting_steps
    from myorch.storage import events

    monkeypatch.setattr(events, "in_container", lambda: False)
    monkeypatch.delenv("MYORCH_EVENTS_DIRECT", raising=False)
    api = SimpleNamespace(get=AsyncMock(side_effect=[{"r-0": ["check"]}, {"r-50": ["approve"]}]), close=AsyncMock())
    monkeypatch.setattr(claude_code, "Myorch", lambda url: api)
    assert await _waiting_steps(tmp_path, [f"r-{n}" for n in range(51)]) == {"r-0": ["check"], "r-50": ["approve"]}
    assert api.get.await_count == 2
    api.get.side_effect = TimeoutError()
    assert await _waiting_steps(tmp_path, ["r-0"]) == {}
    assert "Waiting steps unavailable" in capsys.readouterr().err
    assert api.close.await_count == 2
