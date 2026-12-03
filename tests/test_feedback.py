"""feedback.py and the console's problem reports: anyone reports a problem with a run, admins review them."""

import pytest

from myorch.feedback import FeedbackError, FeedbackStore
from test_people import HOST, ON, SESSION_COOKIE, call, world  # noqa: F401  (world: a fixture)


def test_report_list_and_review(tmp_path):
    s = FeedbackStore(tmp_path / "feedback.db")
    a = s.add("alice", "  classify-risk failed: argument list too long  ", "development-53a93890", "classify-risk", "#run", {"status": "failed"})
    b = s.add("bob", "The log is empty", "", "", "", {})
    assert a["text"] == "classify-risk failed: argument list too long" and a["status"] == "open" and a["context"] == {"status": "failed"}
    assert [x["id"] for x in s.list()] == [b["id"], a["id"]]  # newest first
    assert s.counts() == {"open": 2, "reviewed": 0, "resolved": 0}
    r = s.review(a["id"], "boss", "resolved", "Prompt goes on stdin now")
    assert r["status"] == "resolved" and r["reviewed_by"] == "boss" and r["note"] == "Prompt goes on stdin now" and r["reviewed_at"]
    assert [x["id"] for x in s.list("open")] == [b["id"]] and s.counts()["resolved"] == 1
    assert s.review(a["id"], "boss", "open")["note"] == "Prompt goes on stdin now"  # reopening keeps the note
    with pytest.raises(FeedbackError):
        s.add("alice", "   ", "", "", "", {})
    with pytest.raises(FeedbackError):
        s.review(a["id"], "boss", "done")
    with pytest.raises(FeedbackError):
        s.review(999, "boss", "reviewed")


async def test_reports_carry_the_run_only_when_you_see_it_and_only_admins_review(world, monkeypatch):
    from myorch.channels.auth import AuthGate
    from myorch.ui.app import create_app
    from myorch.ui.service import Service

    tmp_path, d, relay = world
    runs = {"mdm-run": {"status": "failed", "flow": "development", "project": "mdm", "mandate": {"initiator": "alice"},
                        "tree": [{"kind": "step", "instances": [{"id": "classify-risk", "step": "classify-risk", "status": "failed",
                                                                 "attempts": 2, "error": "argument list too long"}]}]},
            "blog-run": {"status": "running", "flow": "development", "project": "blog", "tree": []}}

    async def run_detail(self, run_id):
        return runs.get(run_id)

    monkeypatch.setattr(Service, "run_detail", run_detail)
    console = create_app(client=None, store=None, config=tmp_path, kb_root=tmp_path / "kb", data_root=tmp_path,
                         port=8800, relay=relay, directory=d)
    app = AuthGate(console, settings=ON, store=d.store, directory=d, default_user="x", allowed_hosts={HOST})
    ui = {"X-Myorch-UI": "1"}
    alice, boss = {SESSION_COOKIE: d.store.new_session("alice")}, {SESSION_COOKIE: d.store.new_session("boss")}

    mine = await call(app, "POST", "/api/feedback", headers=ui, cookies=alice,
                      body={"run_id": "mdm-run", "step": "classify-risk", "text": "Sandbox create fails", "page": "#run/mdm-run"})
    assert mine["status"] == 200
    c = mine["json"]["issue"]["context"]
    assert c["step_status"] == "failed" and c["attempts"] == 2 and c["step_error"] == "argument list too long"
    assert c["initiator"] == "alice" and c["failed_steps"] == ["classify-risk"]
    other = await call(app, "POST", "/api/feedback", headers=ui, cookies=alice, body={"run_id": "blog-run", "text": "?"})
    assert other["status"] == 200 and other["json"]["issue"]["context"] == {}  # not her project: no state of it
    assert (await call(app, "POST", "/api/feedback", headers=ui, cookies=alice, body={"run_id": "a b", "text": "x"}))["status"] == 400
    assert (await call(app, "POST", "/api/feedback", headers=ui, cookies=alice, body={"text": " "}))["status"] == 400
    assert (await call(app, "POST", "/api/feedback", cookies=alice, body={"text": "no UI header"}))["status"] == 403

    assert (await call(app, "GET", "/api/admin/feedback", cookies=alice))["status"] == 403
    iid = mine["json"]["issue"]["id"]
    assert (await call(app, "POST", f"/api/admin/feedback/{iid}", headers=ui, cookies=alice, body={"status": "resolved"}))["status"] == 403
    page = (await call(app, "GET", "/api/admin/feedback", cookies=boss, query="status=open"))["json"]
    assert page["counts"]["open"] == 2 and {x["by"] for x in page["issues"]} == {"alice"}
    done = await call(app, "POST", f"/api/admin/feedback/{iid}", headers=ui, cookies=boss, body={"status": "resolved", "note": "fixed"})
    assert done["status"] == 200 and done["json"]["counts"] == {"open": 1, "reviewed": 0, "resolved": 1}
