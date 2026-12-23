"""Race independent SQLite connections through the real relay up to a fake Temporal RPC."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from temporalio.common import WorkflowIDReusePolicy
from temporalio.service import RPCError, RPCStatusCode

from myorch.core.chain import DAY, ChainLimits, FollowUpRequest, child_run_id
from myorch.engines.temporal.chain import FollowUpActivities
from myorch.storage.events import EventLog
from test_chain_workflow import write_flows


class Temporal:
    def __init__(self):
        self.started = {}
        self.payloads = {}
        self.calls = []
        self.barrier = None
        self.fail = False

    def get_workflow_handle(self, child):
        async def describe():
            if self.barrier:
                self.barrier.wait(timeout=30)
            if child not in self.started:
                raise RPCError("missing", RPCStatusCode.NOT_FOUND, b"")
            return SimpleNamespace(start_time=self.started[child])
        return SimpleNamespace(describe=describe)

    async def start_workflow(self, fn, inp, *, id, id_reuse_policy, **kwargs):
        assert id_reuse_policy == WorkflowIDReusePolicy.REJECT_DUPLICATE
        self.calls.append(id)
        self.payloads[id] = inp
        if self.fail:
            raise TimeoutError("lost reply")
        self.started[id] = datetime.now(timezone.utc)


def request(i, same_chain=False):
    parent = "root" if same_chain else f"root-{i}"
    return FollowUpRequest(index=i, resume=0, run_id=child_run_id("b", parent, 0, i), flow="b",
                           inputs={"ticket": "1"}, parent_run=parent, parent_flow="a", parent_ticket="T-1",
                           chain_id=parent, depth=1, initiator="alice")


@pytest.fixture
def follow(tmp_path):
    write_flows(tmp_path)
    return FollowUpActivities(Temporal(), None, tmp_path, tmp_path / "kb", EventLog(tmp_path / "events.db"),
                              ChainLimits(per_ticket_day=1))


async def test_final_ticket_precedence_and_payload(follow, tmp_path):
    (tmp_path / "flows/b.yaml").write_text("""
flow: b
inputs:
  ticket: {type: ticket, prefix: MD-, default: 77}
  from_run: {type: run, carry: [ticket], default: ""}
steps:
  - {id: s, harness: script, profile: p, prompt: x}
""")
    source = "a-11111111"
    follow.events.append(source, [
        ("started", "run_started", "", {"flow": "a", "inputs": {"ticket": "88"}, "labels": ["MD-12"]}),
        ("finished", "run_finished", "", {"status": "succeeded"}),
    ])
    for i, (inputs, expected) in enumerate([
        ({}, "77"),
        ({"from_run": source}, "88"),
        ({"from_run": source, "ticket": "MD-99"}, "99"),
    ]):
        pair = [request(i * 2 + j).model_copy(update={"inputs": inputs, "labels": ["MD-11"]}) for j in range(2)]
        results = await asyncio.gather(*(follow.start_follow_up(req) for req in pair))
        assert sorted(r.status for r in results) == ["blocked", "started"]
        assert {r.ticket for r in results} == {f"MD-{expected}"}
        child = next(r.run_id for r in results if r.status == "started")
        inp = follow.client.payloads[child]
        assert inp.inputs["ticket"] == expected
        assert inp.labels[0] == "MD-11" and f"MD-{expected}" in inp.labels
        assert follow.quota.get(child).ticket == f"MD-{expected}"
    assert len(follow.client.calls) == 3


async def test_ticket_falls_back_to_final_inherited_label(follow, tmp_path):
    (tmp_path / "flows/b.yaml").write_text("""
flow: b
inputs: {from_run: {type: run}}
steps:
  - {id: s, harness: script, profile: p, prompt: x}
""")
    for i in range(2):
        source = f"a-{i:08d}"
        follow.events.append(source, [
            ("started", "run_started", "", {"flow": "a", "labels": ["MD-42"]}),
            ("finished", "run_finished", "", {"status": "succeeded"}),
        ])
        req = request(i).model_copy(update={"inputs": {"from_run": source}})
        result = await follow.start_follow_up(req)
        assert result.ticket == "MD-42"
        assert result.status == ("started" if not i else "blocked")
    assert len(follow.client.calls) == 1


async def test_hidden_ticket_still_overrides_display_labels(follow, tmp_path):
    (tmp_path / "flows/b.yaml").write_text("""
flow: b
inputs: {ticket: {type: ticket, prefix: MD-, labels: false}}
steps:
  - {id: s, harness: script, profile: p, prompt: x}
""")
    for i, (ticket, label, status) in enumerate([("1", "MD-10", "started"),
                                                ("MD-1", "MD-11", "blocked"),
                                                ("2", "MD-10", "started")]):
        req = request(i).model_copy(update={"inputs": {"ticket": ticket}, "labels": [label]})
        result = await follow.start_follow_up(req)
        assert (result.status, result.ticket) == (status, "MD-2" if i == 2 else "MD-1")
        if status == "started":
            assert follow.client.payloads[result.run_id].labels == [label]
    assert len(follow.client.calls) == 2


@pytest.mark.parametrize("limit", [1, 10])
@pytest.mark.parametrize("same_chain", [False, True])
def test_100_simultaneous_starts(follow, limit, same_chain):
    follow.limits = (ChainLimits(max_repeats=limit, per_ticket_day=100) if same_chain
                     else ChainLimits(per_ticket_day=limit))
    follow.client.barrier = threading.Barrier(100)

    def start(i):
        return asyncio.run(follow.start_follow_up(request(i, same_chain)))

    with ThreadPoolExecutor(100) as pool:
        results = list(pool.map(start, range(100)))
    assert len(follow.client.calls) == len(follow.client.started) == limit
    assert sum(r.status == "started" for r in results) == limit
    assert not follow.events.read()


async def test_retries_without_projection_and_after_temporal_retention(follow, monkeypatch):
    def broken(*args):
        raise OSError("event log unavailable")

    monkeypatch.setattr(follow.events, "append", broken)
    monkeypatch.setattr(follow.events, "read_kind", broken)
    req = request(1)
    await follow.start_follow_up(req)
    follow.client.started.clear()
    retries = await asyncio.gather(*(follow.start_follow_up(req) for _ in range(100)))
    assert all(r.run_id == req.run_id for r in retries)
    assert follow.client.calls == [req.run_id]
    assert (await follow.start_follow_up(request(2))).status == "blocked"


def test_100_overlapping_attempts_only_one_sender(follow):
    follow.client.barrier = threading.Barrier(100)
    req = request(1)

    def start(_):
        try:
            return asyncio.run(follow.start_follow_up(req)).run_id
        except RuntimeError as e:
            assert "quota held" in str(e)
            return None

    with ThreadPoolExecutor(100) as pool:
        results = list(pool.map(start, range(100)))
    assert req.run_id in results
    assert follow.client.calls == [req.run_id]
    assert follow.quota.get(req.run_id).state == "started"


async def test_crash_before_send_fences_late_attempt_and_validation_failure_releases(follow):
    req = request(1)
    stale, _, _ = follow.quota.reserve(req, "T-1", follow.limits)
    await follow.reconcile()
    replacement, _, _ = follow.quota.reserve(req, "T-1", follow.limits)
    with pytest.raises(RuntimeError, match="no longer available"):
        follow.quota.begin_send(stale)
    follow.quota.release(stale)
    assert follow.quota.get(req.run_id) == replacement
    follow.quota.release(replacement)
    req.inputs.clear()
    assert (await follow.start_follow_up(req)).status == "blocked"
    assert not follow.quota.pending()
    assert (await follow.start_follow_up(request(2))).status == "started"


async def test_unknown_never_ages_out_and_late_start_counts_from_start(follow, monkeypatch):
    req = request(1)
    follow.client.fail = True
    with pytest.raises(TimeoutError):
        await follow.start_follow_up(req)
    now = time.time() + DAY * 2
    monkeypatch.setattr(time, "time", lambda: now)
    await follow.reconcile()
    with pytest.raises(RuntimeError, match="quota held"):
        await follow.start_follow_up(req)
    assert (await follow.start_follow_up(request(2))).status == "blocked"
    follow.client.started[req.run_id] = datetime.fromtimestamp(now, timezone.utc)
    await follow.reconcile()
    assert (await follow.start_follow_up(request(2))).status == "blocked"
    now += DAY + 1
    follow.client.fail = False
    assert (await follow.start_follow_up(request(2))).status == "started"


async def test_crash_after_start_and_reconciliation_racing_confirmation(follow, monkeypatch):
    req = request(1)
    with monkeypatch.context() as m:
        def crash(*args):
            raise OSError("confirmation lost")
        m.setattr(follow.quota, "confirm", crash)
        with pytest.raises(OSError):
            await follow.start_follow_up(req)
    claim = follow.quota.get(req.run_id)
    assert claim.state == "sending"
    assert (await follow.start_follow_up(request(2))).status == "blocked"
    follow.client.barrier = threading.Barrier(2)
    with ThreadPoolExecutor(2) as pool:
        recovery = pool.submit(asyncio.run, follow.reconcile())
        follow.client.barrier.wait(timeout=10)
        follow.quota.confirm(claim, time.time())
        recovery.result()
    follow.quota.release(claim)
    assert follow.quota.get(req.run_id).state == "started"
    assert (await follow.start_follow_up(req)).run_id == req.run_id
    assert len(follow.client.calls) == 1


async def test_import_legacy_once_including_root_and_ticket(tmp_path):
    write_flows(tmp_path)
    log = EventLog(tmp_path / "events.db")
    req = request(1)
    data = dict(next_run=req.run_id, flow="b", ticket="T-1", chain_id=req.chain_id,
                parent_flow="a", parent_ticket="T-1")
    log.append(req.parent_run, [("old", "chain_started", "", data)])
    follow = FollowUpActivities(Temporal(), None, tmp_path, tmp_path / "kb", log, ChainLimits(per_ticket_day=1))
    assert (await follow.start_follow_up(req)).status == "started"
    assert (await follow.start_follow_up(request(2))).status == "blocked"
    follow.limits = ChainLimits(max_repeats=1)
    back = request(2).model_copy(update=dict(flow="a", parent_run=req.run_id, chain_id=req.chain_id, depth=2))
    assert "a already ran" in (await follow.start_follow_up(back)).reason
    log.append("other", [("late", "chain_started", "", {**data, "next_run": "ignored"})])
    restarted = FollowUpActivities(follow.client, None, tmp_path, tmp_path / "kb", log, ChainLimits(per_ticket_day=2))
    assert (await restarted.start_follow_up(request(2))).status == "started"
