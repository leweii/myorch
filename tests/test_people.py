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
    d.update("boss", "alice", projects={"mdm": "approver", "blog": "member"}, known=KNOWN)  # an older "approver": a member
    assert d.memberships("alice") == {"mdm": "member", "blog": "member"}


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
    assert not d.managed  # project.yaml's approvers apply (Relay.start)


def test_project_yaml_approvers_are_taken_over_once(tmp_path):
    d = directory(tmp_path)
    assert d.seed_members({"mdm": ["boss-gh", "nobody"], "blog": []}) == ["boss:mdm"]  # a GitHub login maps to its person
    assert d.memberships("boss") == {"mdm": "member"}
    d.update("boss", "boss", projects={}, admin=True, known=KNOWN)  # the admin takes everyone off mdm
    assert d.seed_members({"mdm": ["boss-gh"]}) == [] and d.memberships("boss") == {}  # not overruled at the next start
    assert d.seed_members({"sp": ["boss"]}) == ["boss:sp"]  # a project added later is taken over once too


def test_people_list_for_the_admin_page(tmp_path):
    d = directory(tmp_path)
    d.invite("boss", "alice", "alice-gh", projects={"mdm": "member"}, known=KNOWN)
    rows = {r["person"]: r for r in d.people(KNOWN)}
    assert rows["boss"]["env_admin"] and rows["boss"]["in_file"] and not rows["boss"]["on_page"]
    assert rows["alice"]["projects"] == {"mdm": "member"} and rows["alice"]["invited_by"] == "boss"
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

    async def github_account(login):  # GitHub's public API, stubbed: ids from the login; "ghost" does not exist
        if login.lower() == "ghost":
            raise ValueError("There is no GitHub account 'ghost'")
        return login, 1000 + len(login)

    import myorch.channels.auth as auth_mod
    monkeypatch.setattr(auth_mod, "github_account", github_account)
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
    assert r["status"] == 200 and d.memberships("erin") == {"blog": "member"}
    bad = await call(app, "POST", "/api/admin/people", body={"person": "erin2", "github": "erin-gh"}, headers=ui, cookies=boss)
    assert bad["status"] == 400 and "already signs in as erin" in bad["json"]["error"]  # one GitHub account, one person
    r = await call(app, "POST", "/api/admin/people/erin", body={"projects": {"mdm": "member"}}, headers=ui, cookies=boss)
    assert r["status"] == 200 and d.memberships("erin") == {"mdm": "member"}
    r = await call(app, "POST", "/api/admin/people/erin/remove", headers=ui, cookies=boss)
    assert r["status"] == 200 and not d.exists("erin")
    # The new person signs in at once: no restart (sign-in reads the directory live).
    d.invite("boss", "fay", "fay-gh", known=KNOWN)
    assert d.config().person("github", "fay-gh") == "fay"


async def test_on_a_managed_server_the_projects_members_decide(world, monkeypatch):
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
    await relay.start("ask", "mdm", {}, "Add a button", via="web", account="alice")
    assert started["initiator"] == "alice" and started["project"]["deciders"] == "members"  # anyone who sees mdm decides


def _gate_run(project: dict | None, initiator: str = "alice"):
    from myorch.core.run import Mandate, RunState

    state = RunState.create("mdm-run", "flow: f\nsteps:\n  - id: gate\n    approval: {count: 1}\n", {}, project=project)
    state.mandate = Mandate(initiator=initiator, requested_at="t", request={}, flow={"name": "f", "sha256": "x"})
    state.deciders_on = True
    return state


async def test_someone_with_the_project_approves_a_run_they_did_not_start(world, monkeypatch):
    """The user's rule, 2026-12-02: PM and QA answer and approve runs others started; people without the
    project are refused, by the relay (who sees the run) and the engine alike."""
    tmp_path, d, relay = world
    d.invite("boss", "carol", "carol-gh", projects={"mdm": "member"}, known=KNOWN)  # QA, did not start mdm-run
    d.invite("boss", "dan", "dan-gh", projects={"blog": "member"}, known=KNOWN)     # not in mdm
    state = _gate_run({"name": "mdm", "approvers": [], "deciders": "members"})
    sent = []

    async def get_status(client, run_id):
        return state

    async def approve(client, run_id, step, who):
        sent.append(("approve", who))

    async def reply(client, run_id, step, text):
        sent.append(("reply", text))

    monkeypatch.setattr(relay_mod.tc, "get_status", get_status)
    monkeypatch.setattr(relay_mod.tc, "approve", approve)
    monkeypatch.setattr(relay_mod.tc, "reply", reply)
    await relay.approve("mdm-run", "gate", via="web", account="carol")
    await relay.reply("mdm-run", "gate", "yes", via="web", account="carol")
    assert sent == [("approve", "carol"), ("reply", "yes")]
    assert state.deciders() is None and state.may_decide("carol")  # the engine accepts her approval too
    assert state.approval_missing("gate", {"carol"}) is None  # and it satisfies the gate without the initiator
    for coro in (relay.approve("mdm-run", "gate", via="web", account="dan"),
                 relay.reply("mdm-run", "gate", "no", via="web", account="dan")):
        with pytest.raises(NotAllowed, match="not in one of their projects"):
            await coro
    assert len(sent) == 2


def test_older_runs_and_runs_without_sign_in_keep_their_deciders():
    old = _gate_run({"name": "mdm", "approvers": []})  # started under "who starts a run decides it"
    assert old.deciders() == {"alice"} and not old.may_decide("carol")
    local = _gate_run({"name": "mdm", "approvers": ["carol"]})  # no sign-in: project.yaml's approvers
    assert local.deciders() == {"alice", "carol"} and not local.may_decide("dan")



# ---- review findings (2026-12-02) and GitHub identity ------------------------------------------------


async def test_an_admins_token_sees_only_their_projects(world):
    tmp_path, d, relay = world
    app = AuthGate(create_channel_app(relay, 8800), settings=ON, store=d.store, directory=d, default_user="x", allowed_hosts={HOST})
    d.update("boss", "boss", projects={"mdm": "approver"}, admin=True, known=KNOWN)
    tok = {"Authorization": f"Bearer {d.store.new_token('boss', 'agent')['token']}"}
    assert [r["run_id"] for r in (await call(app, "GET", "/runs", headers=tok))["json"]] == ["mdm-run"]
    assert (await call(app, "GET", "/runs/smoke-run/files", headers=tok))["status"] == 404
    boss = {SESSION_COOKIE: d.store.new_session("boss")}
    assert len((await call(app, "GET", "/runs", cookies=boss))["json"]) == 3  # at a browser: everything


async def test_runs_named_in_inputs_must_be_in_the_project(world):
    _, d, relay = world
    with pytest.raises(NotAllowed, match="No such run: blog-run"):
        await relay.check_run_refs({"runs": "mdm-run, blog-run"}, "mdm", "alice")
    with pytest.raises(NotAllowed, match="No such run: blog-run"):  # even an admin: not into another project's run
        await relay.check_run_refs({"from_run": "blog-run"}, "mdm", "boss")
    await relay.check_run_refs({"runs": "mdm-run"}, "mdm", "alice")
    await relay.check_run_refs({"runs": "blog-run"}, None, "boss")  # a run without a project (admins) may name any
    await relay.check_run_refs({"task": "fix development-00000000"}, "mdm", "alice")  # unknown ids: the flow decides


def test_file_people_and_env_admins_are_changed_in_their_files(tmp_path):
    store = AuthStore(tmp_path / "auth.db")
    d = Directory(store, FILE, admins={"boss"})
    d.update("boss", "old", projects={"mdm": "member"}, admin=True, known=KNOWN)
    d.update("boss", "boss", projects={"mdm": "approver"}, admin=True, known=KNOWN)  # the page sends admin for .env admins
    gone = Directory(store, ChannelsConfig(identities={"boss": {"github": "boss-gh"}}), admins=set())  # both taken out of the files
    assert not gone.exists("old") and not gone.is_admin("old") and not gone.visible("old", "mdm")
    assert not gone.is_admin("boss")  # out of MYORCH_ADMINS: no longer admin, whatever the page did
    assert d.config().identities["old"] == {"github": "old-gh"}  # nothing duplicated from the file


def test_a_clashing_row_does_not_lock_everyone_out(tmp_path):
    store = AuthStore(tmp_path / "auth.db")
    Directory(store, FILE, admins={"boss"}).invite("boss", "zed", "zed-gh", known=KNOWN)
    later = Directory(store, ChannelsConfig(identities={**FILE.identities, "zoe": {"github": "zed-gh"}}), admins={"boss"})
    cfg = later.config()  # channels.yaml gained zed's account for someone else
    assert "zoe" in cfg.identities and "zed" not in cfg.identities and "boss" in cfg.identities


def test_removing_clears_the_github_pin_and_profile(tmp_path):
    d = directory(tmp_path)
    d.invite("boss", "", "Hal-GH", known=KNOWN, github_id=42)
    assert d.exists("hal-gh") and d.store.person_of_github_id(42) == "hal-gh"  # the name defaults to the login
    d.store.save_profile("hal-gh", {"email": "h@x"})
    d.remove("boss", "hal-gh")
    assert d.store.person_of_github_id(42) is None and d.store.profile("hal-gh")["email"] == ""


def test_former_names_resolve_and_rename_moves_everything(tmp_path):
    cfg = ChannelsConfig(identities={"leweii": {"github": "leweii", "former": "jakobhe"}})
    assert cfg.resolve("jakobhe") == "leweii" and cfg.resolve("leweii") == "leweii" and cfg.resolve("x") == "x"
    assert "jakobhe" in cfg.aliases("leweii")  # new runs record the old name as the initiator's alias
    store = AuthStore(tmp_path / "auth.db")
    d = Directory(store, ChannelsConfig(identities={"jakobhe": {"github": "leweii"}}), admins={"jakobhe"})
    raw = store.new_session("jakobhe")
    store.save_profile("jakobhe", {"display_name": "Jakob He"})
    store.pin_github("jakobhe", "leweii", 7)
    d.update("jakobhe", "jakobhe", projects={"mdm": "approver"}, admin=True, known=KNOWN)
    moved = d.rename("jakobhe", "leweii")
    assert moved["sessions.person"] == 1 and moved["memberships.person"] == 1
    assert store.session_person(raw) == "leweii" and store.profile("leweii")["display_name"] == "Jakob He"
    assert store.person_of_github_id(7) == "leweii"
    after = Directory(store, cfg, admins={"leweii"})
    assert after.memberships("leweii") == {"mdm": "member"} and after.is_admin("leweii")


async def test_relay_maps_a_former_name_to_its_person(tmp_path):
    cfg = ChannelsConfig(identities={"leweii": {"github": "leweii", "former": "jakobhe"}})
    relay = Relay(object(), object(), EventLog(tmp_path / "e.db"), tmp_path, tmp_path, cfg)
    assert relay.person("schedule", "jakobhe") == "leweii" and relay.person("github", "leweii") == "leweii"


async def test_sign_in_matches_the_numeric_github_id(tmp_path):
    """An invite pins the account's numeric id: the same account signs in after renaming its login; a
    stranger who registers the old login does not."""
    from myorch.channels.auth import STATE_COOKIE, GitHubUser

    class GH:
        def __init__(self):
            self.user = None

        def authorize_url(self, state):
            return f"https://github.example/?state={state}"

        async def login_of(self, code):
            return self.user

    gh = GH()
    d = directory(tmp_path)
    d.invite("boss", "ivy", "ivy-gh", known=KNOWN, github_id=555)
    gate = AuthGate(lambda *a: None, settings=ON, store=d.store, directory=d, default_user="x", allowed_hosts={HOST}, github=gh)

    async def callback(user):
        gh.user = user
        st = await raw(gate, "GET", "/auth/github")
        state = next(v.split(";")[0].split("=", 1)[1] for k, v in st if k == "set-cookie" and v.startswith(STATE_COOKIE))
        res = await raw(gate, "GET", "/auth/callback", query=f"code=c&state={state}", cookie=f"{STATE_COOKIE}={state}")
        return dict(res).get(":status"), [v for k, v in res if k == "set-cookie" and v.startswith(SESSION_COOKIE + "=") and len(v.split(";")[0]) > len(SESSION_COOKIE) + 1]

    assert (await callback(GitHubUser("ivy-renamed", 555)))[0] == 303  # renamed login, same account
    assert d.config().identities["ivy"]["github"] == "ivy-renamed"
    status, cookies = await callback(GitHubUser("ivy-gh", 999))  # a stranger registered the old login
    assert status == 403 and not cookies


async def raw(app, method, path, query="", cookie=""):
    """One request; the response as (name, value) pairs, with ":status"."""
    out, sent = [], False

    async def receive():
        nonlocal sent
        sent = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out.append((":status", msg["status"]))
            out.extend((k.decode(), v.decode()) for k, v in msg.get("headers", []))

    hdrs = [(b"host", HOST.encode())] + ([(b"cookie", cookie.encode())] if cookie else [])
    await app({"type": "http", "method": method, "path": path, "raw_path": path.encode(), "root_path": "",
               "query_string": query.encode(), "headers": hdrs, "scheme": "http"}, receive, send)
    return out


def test_a_step_mounts_only_its_projects_observed_runs():
    """Defense in depth: postmortem's observed runs come from an agent's output; another project's run is
    not mounted even if named (runner.StepRunner._same_project)."""
    from myorch.runner.runner import StepRunner

    class Store:
        def read_file(self, rel):
            return {"runs/mdm-run/.myorch/mandate.json": json.dumps({"project": {"name": "mdm"}}),
                    "runs/blog-run/.myorch/mandate.json": json.dumps({"project": {"name": "blog"}})}.get(rel)

    runner = StepRunner.__new__(StepRunner)
    runner.store = Store()
    assert runner._same_project("mdm-run", "mdm") and not runner._same_project("blog-run", "mdm")
    assert not runner._same_project("nope-run", "mdm")  # unknown: not mounted
    assert runner._same_project("blog-run", None)  # a run without a project (admins only) observes any



# ---- second review (2026-12-02) ------------------------------------------------------------------------


def test_reusing_a_name_never_brings_back_the_old_persons_access(tmp_path):
    store = AuthStore(tmp_path / "auth.db")
    file_with_bob = ChannelsConfig(identities={**FILE.identities, "bob": {"github": "bob-old"}})
    d = Directory(store, file_with_bob, admins={"boss"})
    d.update("boss", "bob", projects={"mdm": "member"}, admin=True, known=KNOWN)
    store.pin_github("bob", "bob-old", 11)
    old_token = store.new_token("bob", "cli")["token"]
    restarted = Directory(store, FILE, admins={"boss"})  # bob taken out of channels.yaml, then a restart
    assert "bob" in restarted.purge_unknown()
    assert store.person_of_github_id(11) is None and store.token_person(old_token) is None
    new_bob = Directory(store, FILE, admins={"boss"})
    new_bob.invite("boss", "bob", "bob-new", known=KNOWN, github_id=22)
    assert new_bob.memberships("bob") == {} and not new_bob.is_admin("bob") and store.person_of_github_id(22) == "bob"


def test_invites_refuse_admin_names_and_taken_accounts(tmp_path):
    d = Directory(AuthStore(tmp_path / "auth.db"), FILE, admins={"boss", "ghostadmin"})
    with pytest.raises(PeopleError, match="MYORCH_ADMINS"):
        d.invite("boss", "", "GhostAdmin", known=KNOWN)  # would become an admin nobody can remove
    d.invite("boss", "amy", "amy-gh", known=KNOWN, github_id=5)
    with pytest.raises(PeopleError, match="already signs in as amy"):
        d.invite("boss", "amy2", "amy-other", known=KNOWN, github_id=5)


def test_rename_refuses_to_merge_two_people(tmp_path):
    store = AuthStore(tmp_path / "auth.db")
    d = Directory(store, FILE, admins={"boss"})
    d.invite("boss", "carol", "carol-gh", known=KNOWN)
    store.new_session("carol")
    with pytest.raises(PeopleError, match="both people"):
        d.rename("carol", "boss")
    with pytest.raises(PeopleError, match="Nothing is stored"):
        d.rename("nobody", "fresh")
    d.invite("boss", "dan", "dan-gh", known=KNOWN)
    store.new_session("dan")
    with pytest.raises(PeopleError, match="both people|already a person"):
        d.rename("carol", "dan")


def test_a_github_rename_that_clashes_is_not_recorded(tmp_path):
    d = directory(tmp_path)
    d.invite("boss", "alice", "alice-gh", known=KNOWN, github_id=1)
    d.invite("boss", "carol", "carol-gh", known=KNOWN, github_id=2)
    d.github_renamed("alice", "carol")  # alice took the login "carol" on GitHub: another person's name
    assert d.config().identities["alice"]["github"] == "alice-gh" and d.exists("carol")


def test_former_names_must_not_be_someone_elses_account():
    with pytest.raises(ValueError, match="former name"):
        ChannelsConfig(identities={"a": {"github": "a-gh"}, "b": {"github": "b-gh", "former": "a-gh"}})
    with pytest.raises(ValueError, match="not a valid name"):
        ChannelsConfig(identities={"b": {"github": "b-gh", "former": "Not A Name"}})


async def test_a_renamed_person_still_decides_their_older_runs(world, monkeypatch):
    tmp_path, d, relay = world
    from myorch.core.run import Mandate, RunState

    flow = "flow: f\nsteps:\n  - id: gate\n    approval: {count: 1}\n"
    state = RunState.create("old-run", flow, {})
    state.mandate, state.deciders_on = Mandate(initiator="jakobhe", requested_at="t", request={}, flow={"name": "f", "sha256": "x"}), True

    async def get_status(client, run_id):
        return state

    monkeypatch.setattr(relay_mod.tc, "get_status", get_status)
    relay.directory = None  # visibility is not the question here
    relay.cfg = ChannelsConfig(identities={"leweii": {"github": "leweii", "former": "jakobhe"}})
    assert await relay.decider("old-run", via="web", account="leweii") == "jakobhe"  # acts as the name the run records
    with pytest.raises(NotAllowed, match="its initiator and the project's approvers"):
        relay.cfg = ChannelsConfig(identities={"zed": {"github": "zed"}})
        await relay.decider("old-run", via="web", account="zed")


def test_changes_by_another_process_are_seen(tmp_path):
    """The console caches the people; a rename or invite from the CLI (another connection) shows at once."""
    console = Directory(AuthStore(tmp_path / "auth.db"), FILE, admins={"boss"})
    assert not console.exists("kim")
    cli = Directory(AuthStore(tmp_path / "auth.db"), FILE, admins={"boss"})
    cli.invite("boss", "kim", "kim-gh", known=KNOWN)
    assert console.exists("kim")



# ---- final review (2026-12-02) ---------------------------------------------------------------------------


def test_changing_someones_github_account_drops_the_old_pin(tmp_path):
    store = AuthStore(tmp_path / "auth.db")
    d = Directory(store, FILE, admins={"boss"})
    d.invite("boss", "bob", "bob-old", known=KNOWN, github_id=77)
    d.update("boss", "bob", github="bob-new", known=KNOWN)  # an admin swaps bob's account on the page
    assert store.person_of_github_id(77) is None
    store.pin_github("old", "old-gh", 88)  # channels.yaml: old's account edited by hand afterwards
    edited = Directory(store, ChannelsConfig(identities={**FILE.identities, "old": {"github": "old-new"}}), admins={"boss"})
    edited.purge_unknown()
    assert store.person_of_github_id(88) is None


def test_runs_started_outside_the_relay_also_let_the_projects_members_decide(monkeypatch):
    from myorch.project import members_decide

    monkeypatch.delenv("MYORCH_PUBLIC_URL", raising=False)
    assert members_decide({"approvers": ["a"]}) == {"approvers": ["a"]}  # no sign-in: project.yaml applies
    monkeypatch.setenv("MYORCH_PUBLIC_URL", "https://x")
    assert members_decide({"approvers": ["a"], "name": "mdm"}) == {"approvers": ["a"], "name": "mdm", "deciders": "members"}
    assert members_decide(None) is None


def test_the_relay_reads_the_initiators_language(world):
    _, d, relay = world
    assert relay.language_of("alice") == ""
    d.store.save_profile("alice", {"language": "zh"})
    assert relay.language_of("alice") == "zh" and relay.language_of("nobody") == ""
