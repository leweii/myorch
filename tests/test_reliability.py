import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from myorch.ui.service import Service


async def test_concurrent_reads(tmp_path):
    def read(after, *_):
        time.sleep(.02)
        return [] if after else [SimpleNamespace(seq=1)]

    svc = Service(SimpleNamespace(events=read), tmp_path, tmp_path, "me")
    await asyncio.gather(svc.events("r"), svc.events("r"))
    assert [e.seq for e in await svc.events("r")] == [1]


async def test_old_approval(tmp_path):
    rows = [dict(run_id=str(i), status="COMPLETED", initiator="me", flow="dev") for i in range(80)]
    rows.append(dict(run_id="old", status="RUNNING", initiator="me", flow="dev"))
    approval = SimpleNamespace(kind="approval", step="gate", data={"needed": 1})
    relay = SimpleNamespace(runs=AsyncMock(return_value=rows), activity_events=AsyncMock(return_value={"old": [approval]}))
    svc = Service(relay, tmp_path, tmp_path, "me")
    svc.run_detail = AsyncMock(side_effect=AssertionError("listing must not query workflow state"))
    result = await svc.runs(limit=80)
    assert len(result["runs"]) == 80
    assert result["inbox"][0]["run_id"] == "old"
    relay.activity_events.assert_awaited_once_with(["old"])
