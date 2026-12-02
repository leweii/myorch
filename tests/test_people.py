"""channels/people.py: people on the admin page, admins, and which projects each person sees; and that
visibility holds where data leaves the server (relay, /channel, the console)."""

import json
from pathlib import Path

import pytest

from myorch.channels import relay as relay_mod
from myorch.channels.auth import SESSION_COOKIE, AuthGate, AuthSettings, AuthStore
from myorch.channels.http import create_channel_app
from myorch.channels.model import ChannelsConfig
from myorch.channels.people import Directory, PeopleError
from myorch.channels.relay import NotAllowed, Relay
from myorch.storage.events import EventLog

HOST = "192.168.1.20"
ON = AuthSettings("cid", "secret", f"https://{HOST}")
FILE = ChannelsConfig(identities={"boss": {"github": "boss-gh", "slack": "U0BOSS1"}, "old": {"github": "old-gh"}})
KNOWN = ["mdm", "blog"]


def directory(tmp_path: Path, managed=True) -> Directory:
    return Directory(AuthStore(tmp_path / "auth.db"), FILE, admins={"boss"}, managed=managed)


# ---- the directory ------------------------------------------------------------------------------


def test_invite_and_see_only_your_projects(tmp_path):
    d = directory(tmp_path)
    d.invite("boss", "alice", "Alice-GH", projects={"mdm": "member"}, known=KNOWN)
    assert d.config().identities["alice"] == {"github": "Alice-GH"} and d.config().person("github", "alice-gh") == "alice"
    assert d.visible("alice", "mdm") and not d.visible("alice", "blog") and not d.visible("alice", None)
    assert d.visible("boss", "blog") and d.visible("boss", None) and d.visible_projects("boss") is None  # admin: all
    assert not d.visible("old", "mdm")  # in channels.yaml, but no projects yet
    assert d.approvers_of("mdm") == []
    d.update("boss", "alice", projects={"mdm": "approver", "blog": "member"}, known=KNOWN)
    assert d.approvers_of("mdm") == ["alice"] and d.memberships("alice") == {"mdm": "approver", "blog": "member"}


def test_invites_are_checked(tmp_path):
    d = directory(tmp_path)
    with pytest.raises(PeopleError, match="lowercase"):
        d.invite("boss", "Bad Name", "x", known=KNOWN)
    with pytest.raises(PeopleError, match="not a GitHub login"):
        d.invite("boss", "bob", "no spaces please", known=KNOWN)
    with pytest.raises(PeopleError, match="GitHub login is needed"):
        d.invite("boss", "bob", "", known=KNOWN)
    with pytest.raises(PeopleError, match="belongs to both"):  # boss already signs in as boss-gh
        d.invite("boss", "bob", "BOSS-GH", known=KNOWN)
    with pytest.raises(PeopleError, match="name of another person"):
        d.invite("boss", "bob", "old", known=KNOWN)
    with pytest.raises(PeopleError, match="already a person"):
        d.invite("boss", "old", "old-two", known=KNOWN)
    with pytest.raises(PeopleError, match="No project"):
        d.invite("boss", "bob", "bob-gh", projects={"nope": "member"}, known=KNOWN)
    with pytest.raises(PeopleError, match="Role"):
        d.invite("boss", "bob", "bob-gh", projects={"mdm": "owner"}, known=KNOWN)
    with pytest.raises(PeopleError, match="Slack member id"):
        d.invite("boss", "bob", "bob-gh", slack="not-an-id", known=KNOWN)
    assert not d.exists("bob")  # nothing half-written


def test_admins_cannot_lock_themselves_out(tmp_path):
    d = directory(tmp_path)
    d.invite("boss", "carol", "carol-gh", admin=True, known=KNOWN)
    assert d.is_admin("carol") and d.is_admin("boss") and not d.is_admin("old") and not d.is_admin(None)
    with pytest.raises(PeopleError, match="MYORCH_ADMINS"):
        d.update("carol", "boss", admin=False, known=KNOWN)
    with pytest.raises(PeopleError, match="MYORCH_ADMINS"):
        d.remove("carol", "boss")
    with pytest.raises(PeopleError, match="your own admin"):
        d.update("carol", "carol", admin=False, known=KNOWN)
    with pytest.raises(PeopleError, match="yourself"):
        d.remove("carol", "carol")
    with pytest.raises(PeopleError, match="channels.yaml"):
        d.remove("carol", "old")
    d.update("boss", "carol", admin=False, known=KNOWN)
    assert not d.is_admin("carol")


def test_removing_someone_signs_them_out(tmp_path):
    d = directory(tmp_path)
    d.invite("boss", "dave", "dave-gh", projects={"mdm": "member"}, known=KNOWN)
    raw, tok = d.store.new_session("dave"), d.store.new_token("dave", "cli")["token"]
    d.remove("boss", "dave")
    assert not d.exists("dave") and d.store.session_person(raw) is None and d.store.token_person(tok) is None
    assert d.memberships("dave") == {}


def test_without_sign_in_everyone_sees_everything(tmp_path):
    d = directory(tmp_path, managed=False)
    assert d.is_admin("anyone") and d.visible("anyone", "mdm") and d.visible("anyone", None)
    assert d.approvers_of("mdm") is None  # project.yaml's approvers apply


def test_project_yaml_approvers_are_taken_over_once(tmp_path):
    d = directory(tmp_path)
    assert d.seed_approvers({"mdm": ["boss-gh", "nobody"], "blog": []}) == ["boss:mdm"]  # a GitHub login maps to its person
    assert d.approvers_of("mdm") == ["boss"]
    d.update("boss", "boss", projects={}, admin=True, known=KNOWN)  # the admin takes everyone off mdm
    assert d.seed_approvers({"mdm": ["boss-gh"]}) == [] and d.approvers_of("mdm") == []  # not overruled at the next start
    assert d.seed_approvers({"sp": ["boss"]}) == ["boss:sp"]  # a project added later is taken over once too


def test_people_list_for_the_admin_page(tmp_path):
    d = directory(tmp_path)
    d.invite("boss", "alice", "alice-gh", projects={"mdm": "approver"}, known=KNOWN)
    rows = {r["person"]: r for r in d.people(KNOWN)}
    assert rows["boss"]["env_admin"] and rows["boss"]["in_file"] and not rows["boss"]["on_page"]
    assert rows["alice"]["projects"] == {"mdm": "approver"} and rows["alice"]["invited_by"] == "boss"
    assert rows["old"]["projects"] == {}


# ---- where data leaves the server ------------------------------------------------------------------


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Two runs, one per project; alice sees mdm, boss (admin) sees everything."""
    (tmp_path / "flows").mkdir()
    log = EventLog(tmp_path / "events.db")
    log.append("mdm-run", [("started", "run_started", "", {"flow": "development", "project": "mdm", "initiator": "alice"})])
    log.append("blog-run", [("started", "run_started", "", {"flow": "development", "project": "blog", "initiator": "boss"})])
    log.append("smoke-run", [("started", "run_started", "", {"flow": "smoke", "project": "", "initiator": "boss"})])

    async def list_runs(client, limit=20):
        return [("mdm-run", "RUNNING"), ("blog-run", "RUNNING"), ("smoke-run", "COMPLETED")]

    async def get_status(client, run_id):
        return None

    monkeypatch.setattr(relay_mod.tc, "list_runs", list_runs)
    monkeypatch.setattr(relay_mod.tc, "get_status", get_status)
    monkeypatch.setenv("MYORCH_UI_ALLOWED_HOSTS", HOST)
    d = directory(tmp_path)
    d.invite("boss", "alice", "alice-gh", projects={"mdm": "member"}, known=KNOWN)
    relay = Relay(object(), object(), log, tmp_path, tmp_path / "kb", FILE, directory=d)
    return tmp_path, d, relay


async def call(app, method, path, *, body=None, headers=None, cookies=None, query=""):
    """One request to an ASGI app: status and JSON (as in test_auth.py)."""
    sent, out = False, {"status": 0, "body": b""}
    raw = json.dumps(body).encode() if body is not None else b""

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    hdrs = [(b"host", HOST.encode())] + [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if cookies:
        hdrs.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    await app({"type": "http", "method": method, "path": path, "raw_path": path.encode(), "root_path": "",
               "query_string": query.encode(), "headers": hdrs, "scheme": "http", "server": ("127.0.0.1", 443),
               "client": ("127.0.0.1", 1)}, receive, send)
    try:
        out["json"] = json.loads(out["body"])
    except ValueError:
        out["json"] = None
    return out


async def test_relay_refuses_starts_and_actions_outside_your_projects(world):
    _, d, relay = world
    assert await relay.sees_run("mdm-run", "alice") and not await relay.sees_run("blog-run", "alice")
    assert not await relay.sees_run("smoke-run", "alice") and await relay.sees_run("smoke-run", "boss")
    with pytest.raises(NotAllowed, match="not one of their projects"):
        await relay.start("development", "blog", {}, "x", via="web", account="alice")
    with pytest.raises(NotAllowed, match="only admins"):
        await relay.start("smoke", None, {}, "x", via="web", account="alice")
    with pytest.raises(NotAllowed, match="not in one of their projects"):
        await relay.approve("blog-run", "human", via="web", account="alice")


async def test_the_channel_api_shows_only_your_runs(world):
    tmp_path, d, relay = world
    app = AuthGate(create_channel_app(relay, 8800), settings=ON, store=d.store, directory=d, default_user="x",
                   allowed_hosts={HOST})
    alice, boss = {SESSION_COOKIE: d.store.new_session("alice")}, {SESSION_COOKIE: d.store.new_session("boss")}
    runs = await call(app, "GET", "/runs", cookies=alice)
    assert [r["run_id"] for r in runs["json"]] == ["mdm-run"]
    assert len((await call(app, "GET", "/runs", cookies=boss))["json"]) == 3
    evs = await call(app, "GET", "/events.json", cookies=alice)
    assert {e["run_id"] for e in evs["json"]} == {"mdm-run"}
    assert (await call(app, "GET", "/runs/blog-run/files", cookies=alice))["status"] == 404
    assert (await call(app, "GET", "/events.json", cookies=alice, query="run=blog-run"))["json"] == []
    assert (await call(app, "GET", "/events", cookies=alice, query="run=blog-run"))["status"] == 404
    assert (await call(app, "GET", "/output", cookies=alice, query="run=blog-run&step=a"))["status"] == 404
    started = await call(app, "POST", "/runs", body={"flow": "development", "project": "blog"},
                         headers={"X-Myorch-UI": "1"}, cookies=alice)
    assert started["status"] == 403


async def test_the_console_hides_other_projects_and_guards_the_admin_page(world):
    from myorch.ui.app import create_app

    tmp_path, d, relay = world
    console = create_app(client=None, store=None, config=tmp_path, kb_root=tmp_path / "kb", data_root=tmp_path,
                         port=8800, relay=relay, directory=d)
    app = AuthGate(console, settings=ON, store=d.store, directory=d, default_user="x", allowed_hosts={HOST})
    ui = {"X-Myorch-UI": "1"}
    alice, boss = {SESSION_COOKIE: d.store.new_session("alice")}, {SESSION_COOKIE: d.store.new_session("boss")}
    assert (await call(app, "GET", "/api/runs/blog-run", cookies=alice))["status"] == 404
    assert (await call(app, "GET", "/api/runs/blog-run/changes", cookies=alice))["status"] == 404
    assert (await call(app, "POST", "/api/runs/blog-run/do/cancel", headers=ui, cookies=alice))["status"] == 404
    meta = (await call(app, "GET", "/api/meta", cookies=alice))["json"]
    assert meta["admin"] is False and (await call(app, "GET", "/api/meta", cookies=boss))["json"]["admin"] is True
    for path in ("/api/admin/people", "/api/schedules", "/api/evals", "/api/templates"):
        assert (await call(app, "GET", path, cookies=alice))["status"] == 403, path
    assert (await call(app, "POST", "/api/knowledge/register", body={}, headers=ui, cookies=alice))["status"] == 403
    tok = d.store.new_token("boss", "cli")["token"]
    assert (await call(app, "GET", "/api/admin/people", headers={"Authorization": f"Bearer {tok}"}))["status"] == 403
    page = await call(app, "GET", "/api/admin/people", cookies=boss)
    assert page["status"] == 200 and {p["person"] for p in page["json"]["people"]} == {"boss", "old", "alice"}


async def test_an_admin_invites_and_changes_people_on_the_page(world, monkeypatch):
    from myorch.ui.app import create_app

    tmp_path, d, relay = world
    for p in KNOWN:
        (tmp_path / "kb" / p).mkdir(parents=True, exist_ok=True)
        (tmp_path / "kb" / p / "project.yaml").write_text(f"repo: o/{p}\n")
    console = create_app(client=None, store=None, config=tmp_path, kb_root=tmp_path / "kb", data_root=tmp_path,
                         port=8800, relay=relay, directory=d)
    app = AuthGate(console, settings=ON, store=d.store, directory=d, default_user="x", allowed_hosts={HOST})
    ui, boss = {"X-Myorch-UI": "1"}, {SESSION_COOKIE: d.store.new_session("boss")}
    r = await call(app, "POST", "/api/admin/people", body={"person": "erin", "github": "erin-gh", "projects": {"blog": "approver", "mdm": ""}},
                   headers=ui, cookies=boss)
    assert r["status"] == 200 and d.memberships("erin") == {"blog": "approver"}
    bad = await call(app, "POST", "/api/admin/people", body={"person": "erin2", "github": "erin-gh"}, headers=ui, cookies=boss)
    assert bad["status"] == 400 and "belongs to both" in bad["json"]["error"]
    r = await call(app, "POST", "/api/admin/people/erin", body={"projects": {"mdm": "member"}}, headers=ui, cookies=boss)
    assert r["status"] == 200 and d.memberships("erin") == {"mdm": "member"}
    r = await call(app, "POST", "/api/admin/people/erin/remove", headers=ui, cookies=boss)
    assert r["status"] == 200 and not d.exists("erin")
    # The new person signs in at once: no restart (sign-in reads the directory live).
    d.invite("boss", "fay", "fay-gh", known=KNOWN)
    assert d.config().person("github", "fay-gh") == "fay"


async def test_a_run_takes_its_approvers_from_the_admin_page(world, monkeypatch):
    tmp_path, d, relay = world
    (tmp_path / "flows" / "ask.yaml").write_text(
        "flow: ask\ninputs:\n  task: {type: message, from_message: first_line}\n"
        "steps:\n  - {id: a, harness: script, profile: p, prompt: \"echo {{inputs.task}}\"}\n")
    (tmp_path / "kb" / "mdm").mkdir(parents=True, exist_ok=True)
    (tmp_path / "kb" / "mdm" / "project.yaml").write_text("repo: o/mdm\nimage: x:latest\nidentity: {account: bot, git_name: Bot, git_email: bot@example.com}\napprovers: [old]\n")
    started = {}

    async def start_run(client, flow_yaml, inputs, initiator, aliases, project, **kw):
        started.update(project=project, initiator=initiator)
        return "ask-1"

    monkeypatch.setattr(relay_mod.tc, "start_run", start_run)
    d.update("boss", "alice", projects={"mdm": "approver"}, known=KNOWN)
    await relay.start("ask", "mdm", {}, "Add a button", via="web", account="alice")
    assert started["initiator"] == "alice" and started["project"]["approvers"] == ["alice"]  # not project.yaml's "old"
    d.update("boss", "alice", projects={"mdm": "member"}, known=KNOWN)
    await relay.start("ask", "mdm", {}, "Again", via="web", account="alice")
    assert started["project"]["approvers"] == []  # the page decides, even when it names nobody
