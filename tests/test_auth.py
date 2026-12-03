"""channels/auth.py: GitHub sign-in, sessions, personal tokens, profiles, and who a request acts as."""

import json
import time
from pathlib import Path

import pytest

from myorch.channels import relay as relay_mod
from myorch.channels.auth import (SESSION_COOKIE, STATE_COOKIE, AuthGate, AuthSettings, AuthStore, GitHub, GitHubUser,
                                  acting_kind, acting_user, clean_profile, person_for_github)
from myorch.channels.http import create_channel_app
from myorch.channels.model import ChannelsConfig
from myorch.channels.relay import NotAllowed, Relay
from myorch.storage.events import EventLog

HOST = "192.168.1.20"
CFG = ChannelsConfig(identities={"alice": {"github": "Alice-GH"}, "bob": {"github": "bobgh"}, "carol": {}})
ON = AuthSettings("cid", "secret", f"https://{HOST}")


async def call(app, method, path, *, host=HOST, body=None, headers=None, query="", cookies=None):
    """One request to an ASGI app: status, headers (lower-case name -> list of values), body."""
    sent, out = False, {"status": 0, "headers": {}, "body": b""}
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
            for k, v in msg.get("headers", []):
                out["headers"].setdefault(k.decode().lower(), []).append(v.decode())
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    hdrs = [(b"host", host.encode())] + [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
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


async def echo(scope, receive, send):
    """The wrapped app: says who the request acts as."""
    body = json.dumps({"user": acting_user("host-user"), "kind": acting_kind(), "path": scope["path"]}).encode()
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": body})


class FakeGitHub:
    def __init__(self, login="alice-gh", fail=False, uid=101, name="Alice A.", avatar=b"\x89PNG\r\n\x1a\nfake"):
        self.login, self.fail, self.codes, self.uid, self.name, self.avatar = login, fail, [], uid, name, avatar

    def authorize_url(self, state):
        return f"https://github.example/authorize?state={state}"

    async def login_of(self, code):
        self.codes.append(code)
        if self.fail:
            raise ValueError("GitHub did not accept the sign-in")
        return GitHubUser(self.login, self.uid, self.name, self.avatar)


def gate(tmp_path: Path, settings=ON, github=None, cfg=CFG):
    store = AuthStore(tmp_path / "auth.db")
    return AuthGate(echo, settings=settings, store=store, cfg=cfg, default_user="host-user",
                    allowed_hosts={HOST, "127.0.0.1:8800"}, github=github or FakeGitHub()), store


def cookie_of(resp, name):
    for c in resp["headers"].get("set-cookie", []):
        if c.startswith(name + "="):
            return c.split(";", 1)[0].split("=", 1)[1], c
    return None, None


# ---- settings, store ----------------------------------------------------------------------


def test_settings_from_env():
    assert not AuthSettings.from_env({}).enabled
    s = AuthSettings.from_env({"MYORCH_GITHUB_CLIENT_ID": "a", "MYORCH_GITHUB_CLIENT_SECRET": "b",
                               "MYORCH_PUBLIC_URL": "https://h/"})
    assert s.enabled and s.secure and s.callback == "https://h/auth/callback"
    with pytest.raises(RuntimeError):  # half a configuration never means "no login"
        AuthSettings.from_env({"MYORCH_GITHUB_CLIENT_ID": "a"})
    with pytest.raises(RuntimeError):  # published at an address, but the secrets file is missing
        AuthSettings.from_env({"MYORCH_PUBLIC_URL": "https://192.168.11.15"})


def test_github_login_maps_to_a_registered_person_only():
    assert person_for_github(CFG, "alice-gh") == "alice"  # case-insensitive
    assert person_for_github(CFG, "mallory") is None
    assert person_for_github(CFG, "") is None


def test_store_sessions_tokens_profiles(tmp_path):
    st = AuthStore(tmp_path / "auth.db")
    raw = st.new_session("alice", now=1000.0)
    assert st.session_person(raw, now=1001.0) == "alice"
    assert st.session_person(raw, now=1000.0 + 31 * 86400) is None  # expired, and removed
    assert st.session_person(raw, now=1002.0) is None
    raw = st.new_session("alice")
    st.end_session(raw)
    assert st.session_person(raw) is None

    t = st.new_token("alice", "laptop cli")
    assert t["token"].startswith("mo_") and st.token_person(t["token"]) == "alice"
    assert st.token_person("mo_wrong") is None and st.token_person("not-a-token") is None
    assert [x["name"] for x in st.tokens("alice")] == ["laptop cli"] and "token" not in st.tokens("alice")[0]
    assert not st.revoke_token("bob", t["id"])  # someone else's token
    assert st.revoke_token("alice", t["id"]) and st.token_person(t["token"]) is None
    assert "mo_" not in (tmp_path / "auth.db").read_bytes().decode("latin-1")  # only hashes are stored

    assert st.profile("alice")["notify"] == {"question": True, "approval": True, "finished": True, "failed": True}
    p = st.save_profile("alice", {"display_name": " Alice ", "notify": {"finished": False, "bogus": True}, "slack": 0, "x": 1})
    assert p["display_name"] == "Alice" and p["notify"]["finished"] is False and p["slack"] is False and "x" not in p
    assert "bogus" not in p["notify"] and st.profile("alice") == p

    st.new_session("dave")
    st.new_token("dave", "t")
    assert st.end_sessions_of_unknown({"alice", "bob"}) == 1 and st.tokens("dave") == []


def test_clean_profile_truncates():
    assert len(clean_profile({"email": "x" * 500})["email"]) == 200


# ---- the gate -------------------------------------------------------------------------------


async def test_without_login_every_request_is_the_host_user(tmp_path):
    g, _ = gate(tmp_path, settings=AuthSettings())
    r = await call(g, "GET", "/api/runs")
    assert r["json"] == {"user": "host-user", "kind": "local", "path": "/api/runs"}
    assert (await call(g, "GET", "/auth/login"))["status"] == 303  # nothing to sign in to
    me = await call(g, "GET", "/auth/me")
    assert me["json"]["user"] == "host-user" and me["json"]["auth"] is False


async def test_signed_out_requests_are_refused(tmp_path):
    g, _ = gate(tmp_path)
    r = await call(g, "GET", "/")
    assert r["status"] == 303 and r["headers"]["location"] == ["/auth/login"]
    assert (await call(g, "GET", "/api/runs"))["status"] == 401
    assert (await call(g, "GET", "/channel/events.json"))["status"] == 401
    assert (await call(g, "GET", "/api/runs", host="127.0.0.1:8800"))["status"] == 401  # localhost too
    assert (await call(g, "GET", "/static/app.js"))["status"] == 200  # code only, no data
    assert (await call(g, "GET", "/api/runs", cookies={SESSION_COOKIE: "made-up"}))["status"] == 401
    assert (await call(g, "GET", "/api/runs", headers={"Authorization": "Bearer mo_made_up"}))["status"] == 401
    page = await call(g, "GET", "/auth/login")
    assert page["status"] == 200 and b"/auth/github" in page["body"]


async def test_sign_in_with_github(tmp_path):
    gh = FakeGitHub("Alice-GH")
    g, store = gate(tmp_path, github=gh)
    start = await call(g, "GET", "/auth/github")
    state, set_state = cookie_of(start, STATE_COOKIE)
    assert start["status"] == 303 and f"state={state}" in start["headers"]["location"][0]
    assert "HttpOnly" in set_state and "Secure" in set_state and "SameSite=Lax" in set_state

    bad = await call(g, "GET", "/auth/callback", query=f"code=c1&state=other", cookies={STATE_COOKIE: state})
    assert bad["status"] == 400 and gh.codes == []  # a forged or stale callback never reaches GitHub
    nocookie = await call(g, "GET", "/auth/callback", query=f"code=c1&state={state}")
    assert nocookie["status"] == 400

    ok = await call(g, "GET", "/auth/callback", query=f"code=c1&state={state}", cookies={STATE_COOKIE: state})
    raw, set_session = cookie_of(ok, SESSION_COOKIE)
    assert ok["status"] == 303 and ok["headers"]["location"] == ["/"] and raw
    assert "HttpOnly" in set_session and "Secure" in set_session
    r = await call(g, "GET", "/api/runs", cookies={SESSION_COOKIE: raw})
    assert r["json"]["user"] == "alice" and r["json"]["kind"] == "session"

    out = await call(g, "POST", "/auth/logout", headers={"X-Myorch-UI": "1"}, cookies={SESSION_COOKIE: raw})
    assert out["status"] == 200 and store.session_person(raw) is None
    assert (await call(g, "GET", "/api/runs", cookies={SESSION_COOKIE: raw}))["status"] == 401


async def test_unregistered_or_failed_github_sign_in(tmp_path):
    g, store = gate(tmp_path, github=FakeGitHub("mallory"))
    st = (await call(g, "GET", "/auth/github"))
    state, _ = cookie_of(st, STATE_COOKIE)
    r = await call(g, "GET", "/auth/callback", query=f"code=c&state={state}", cookies={STATE_COOKIE: state})
    assert r["status"] == 403 and b"mallory" in r["body"] and cookie_of(r, SESSION_COOKIE)[0] in (None, "")
    g2, _ = gate(tmp_path, github=FakeGitHub(fail=True))
    r = await call(g2, "GET", "/auth/callback", query=f"code=c&state={state}", cookies={STATE_COOKIE: state})
    assert r["status"] == 502


async def test_a_person_removed_from_identities_is_out(tmp_path):
    g, store = gate(tmp_path)
    raw = store.new_session("bob")
    tok = store.new_token("bob", "t")["token"]
    assert (await call(g, "GET", "/api/runs", cookies={SESSION_COOKIE: raw}))["json"]["user"] == "bob"
    without_bob = ChannelsConfig(identities={"alice": {"github": "alice-gh"}})
    g2 = AuthGate(echo, settings=ON, store=store, cfg=without_bob, default_user="x", allowed_hosts={HOST})
    assert (await call(g2, "GET", "/api/runs", cookies={SESSION_COOKIE: raw}))["status"] == 401
    assert (await call(g2, "GET", "/api/runs", headers={"Authorization": f"Bearer {tok}"}))["status"] == 401


async def test_tokens_and_profile_through_me(tmp_path):
    g, store = gate(tmp_path)
    raw = store.new_session("alice")
    s = {SESSION_COOKIE: raw}
    ui = {"X-Myorch-UI": "1"}
    assert (await call(g, "POST", "/auth/me/tokens", body={"name": "cli"}, cookies=s))["status"] == 403  # no header
    made = (await call(g, "POST", "/auth/me/tokens", body={"name": "cli"}, headers=ui, cookies=s))["json"]
    r = await call(g, "GET", "/api/runs", headers={"Authorization": f"Bearer {made['token']}"})
    assert r["json"]["user"] == "alice" and r["json"]["kind"] == "token"
    bearer = {"Authorization": f"Bearer {made['token']}", **ui}
    assert (await call(g, "POST", "/auth/me/tokens", body={"name": "more"}, headers=bearer))["status"] == 403
    me = (await call(g, "GET", "/auth/me", cookies=s))["json"]
    assert me["user"] == "alice" and me["auth"] and [t["name"] for t in me["tokens"]] == ["cli"]
    assert me["accounts"] == {"github": "Alice-GH"}
    saved = await call(g, "POST", "/auth/me/profile", body={"notify": {"failed": False}}, headers=ui, cookies=s)
    assert saved["json"]["profile"]["notify"]["failed"] is False
    assert (await call(g, "POST", f"/auth/me/tokens/{made['id']}/revoke", headers=ui, cookies=s))["status"] == 200
    assert (await call(g, "GET", "/api/runs", headers={"Authorization": f"Bearer {made['token']}"}))["status"] == 401
    assert (await call(g, "GET", "/auth/me", host="evil.example"))["status"] == 403


# ---- what a person may do ---------------------------------------------------------------------


class State:
    def __init__(self, deciders):
        self._d = deciders

    def deciders(self):
        return self._d

    def may_decide(self, person):
        return self._d is None or person in self._d


@pytest.fixture
def relay(tmp_path, monkeypatch):
    seen = []

    async def record(name, *a, **kw):
        seen.append((name, a[1:]))

    for name in ("approve", "reject", "reply", "cancel", "request_changes"):
        monkeypatch.setattr(relay_mod.tc, name, lambda *a, _n=name, **kw: record(_n, *a, **kw))

    async def get_status(client, run_id):
        return State({"alice", "carol"})

    monkeypatch.setattr(relay_mod.tc, "get_status", get_status)
    r = Relay(object(), object(), EventLog(tmp_path / "events.db"), tmp_path, tmp_path / "kb", CFG)
    r.seen = seen
    return r


async def test_relay_refuses_people_who_may_not_decide(relay):
    await relay.approve("r1", "human", via="web", account="carol")
    assert relay.seen == [("approve", ("r1", "human", "carol"))]
    for coro in (relay.approve("r1", "human", via="web", account="bob"),
                 relay.reject("r1", "human", via="web", account="bob"),
                 relay.reply("r1", "a", "go", via="web", account="bob"),
                 relay.cancel("r1", via="web", account="bob")):
        with pytest.raises(NotAllowed, match="alice, carol"):
            await coro
    assert len(relay.seen) == 1


async def test_channel_api_acts_as_the_signed_in_person_and_tokens_cannot_approve(tmp_path, relay, monkeypatch):
    monkeypatch.setenv("MYORCH_UI_ALLOWED_HOSTS", HOST)  # the relay's own Host check
    store = AuthStore(tmp_path / "auth.db")
    app = AuthGate(create_channel_app(relay, 8800), settings=ON, store=store, cfg=CFG, default_user="host-user",
                   allowed_hosts={HOST, "127.0.0.1:8800"})
    alice, bob = store.new_session("alice"), store.new_session("bob")
    ui = {"X-Myorch-UI": "1"}
    r = await call(app, "POST", "/runs/r1/approve", body={"step": "human"}, headers=ui, cookies={SESSION_COOKIE: alice})
    assert r["status"] == 200 and relay.seen[-1] == ("approve", ("r1", "human", "alice"))
    r = await call(app, "POST", "/runs/r1/approve", body={"step": "human"}, headers=ui, cookies={SESSION_COOKIE: bob})
    assert r["status"] == 403 and "may not act" in r["json"]["error"]
    tok = store.new_token("alice", "agent")["token"]
    r = await call(app, "POST", "/runs/r1/approve", body={"step": "human"}, headers={**ui, "Authorization": f"Bearer {tok}"})
    assert r["status"] == 403 and "token" in r["json"]["error"]
    r = await call(app, "POST", "/runs/r1/reply", body={"step": "a", "text": "yes"},
                   headers={**ui, "Authorization": f"Bearer {tok}"})
    assert r["status"] == 200 and relay.seen[-1] == ("reply", ("r1", "a", "yes"))


def test_sessions_use_the_clock(tmp_path):
    st = AuthStore(tmp_path / "auth.db")
    raw = st.new_session("alice")
    assert st.session_person(raw, now=time.time() + 60) == "alice"


async def sign_in(g, gh_login="Alice-GH"):
    st = await call(g, "GET", "/auth/github")
    state, _ = cookie_of(st, STATE_COOKIE)
    return await call(g, "GET", "/auth/callback", query=f"code=c&state={state}", cookies={STATE_COOKIE: state})


async def test_a_renamed_login_taken_by_someone_else_is_refused(tmp_path):
    gh = FakeGitHub("Alice-GH", uid=101)
    g, store = gate(tmp_path, github=gh)
    assert (await sign_in(g))["status"] == 303  # first sign-in pins alice to GitHub id 101
    gh.uid = 999  # alice renamed her account; a stranger registered "Alice-GH"
    r = await sign_in(g)
    assert r["status"] == 403 and b"Not this account" in r["body"]
    gh.uid = 101
    assert (await sign_in(g))["status"] == 303
    # The administrator gives alice another login in channels.yaml: the pin moves with it.
    cfg = ChannelsConfig(identities={"alice": {"github": "alice-new"}})
    g2 = AuthGate(echo, settings=ON, store=store, cfg=cfg, default_user="x", allowed_hosts={HOST},
                  github=FakeGitHub("alice-new", uid=202))
    assert (await sign_in(g2))["status"] == 303


async def test_odd_cookies_and_state_do_not_break_sign_in(tmp_path):
    g, store = gate(tmp_path)
    raw = store.new_session("alice")
    # Another app on the same host set a cookie SimpleCookie cannot parse: ours still counts.
    r = await call(g, "GET", "/api/runs", headers={"Cookie": f'x={{"a":1}}; {SESSION_COOKIE}={raw}'})
    assert r["json"]["user"] == "alice"
    r = await call(g, "GET", "/auth/callback", query="code=c&state=%C3%A9", cookies={STATE_COOKIE: "abc"})
    assert r["status"] == 400  # not a crash


async def test_a_token_changes_neither_profile_nor_tokens(tmp_path):
    g, store = gate(tmp_path)
    tok = store.new_token("alice", "agent")["token"]
    h = {"Authorization": f"Bearer {tok}", "X-Myorch-UI": "1"}
    r = await call(g, "POST", "/auth/me/profile", body={"slack": False, "browser": False}, headers=h)
    assert r["status"] == 403 and store.profile("alice")["slack"] is True
    assert (await call(g, "GET", "/auth/me", headers=h))["json"]["user"] == "alice"  # reading is fine


async def test_websockets_are_closed_when_sign_in_is_on(tmp_path):
    g, _ = gate(tmp_path)
    sent = []

    async def send(m):
        sent.append(m)

    await g({"type": "websocket", "path": "/x", "headers": []}, None, send)
    assert sent == [{"type": "websocket.close", "code": 1008}]


async def test_console_api_refuses_tokens_and_non_deciders(tmp_path, relay, monkeypatch):
    from myorch.ui.app import create_app

    monkeypatch.setenv("MYORCH_UI_ALLOWED_HOSTS", HOST)
    (tmp_path / "flows").mkdir(exist_ok=True)
    console = create_app(client=None, store=None, config=tmp_path, kb_root=tmp_path / "kb", data_root=tmp_path,
                         port=8800, relay=relay)
    store = AuthStore(tmp_path / "auth.db")
    app = AuthGate(console, settings=ON, store=store, cfg=CFG, default_user="host-user", allowed_hosts={HOST})
    ui = {"X-Myorch-UI": "1"}
    tok = store.new_token("alice", "agent")["token"]
    r = await call(app, "POST", "/api/runs/r1/do/approve", body={"step": "human"}, headers={**ui, "Authorization": f"Bearer {tok}"})
    assert r["status"] == 403 and "token" in r["json"]["error"]
    bob = store.new_session("bob")
    r = await call(app, "POST", "/api/runs/r1/do/approve", body={"step": "human"}, headers=ui, cookies={SESSION_COOKIE: bob})
    assert r["status"] == 403 and "may not act" in r["json"]["error"]
    carol = store.new_session("carol")
    r = await call(app, "POST", "/api/runs/r1/do/approve", body={"step": "human"}, headers=ui, cookies={SESSION_COOKIE: carol})
    assert r["status"] == 200 and relay.seen[-1] == ("approve", ("r1", "human", "carol"))
    meta = await call(app, "GET", "/api/meta", cookies={SESSION_COOKIE: carol})
    assert meta["json"]["user"] == "carol" and meta["json"]["auth"] is True


def test_channels_yaml_refuses_accounts_that_name_someone_else():
    with pytest.raises(ValueError, match="name of another person"):
        ChannelsConfig(identities={"alice": {"github": "bob"}, "bob": {}})
    with pytest.raises(ValueError, match="belongs to both"):
        ChannelsConfig(identities={"alice": {"github": "x"}, "bob": {"github": "X"}})
    ChannelsConfig(identities={"jakobhe": {"github": "leweii", "slack": "U1"}, "alice": {"github": "alice"}})  # own name is fine


async def test_sign_in_keeps_the_github_name_and_avatar_for_the_profile(tmp_path):
    g, store = gate(tmp_path, github=FakeGitHub("Alice-GH", uid=101))
    ok = await sign_in(g)
    raw, _ = cookie_of(ok, SESSION_COOKIE)
    me = (await call(g, "GET", "/auth/me", cookies={SESSION_COOKIE: raw}))["json"]
    assert me["github"] == {"login": "Alice-GH", "id": 101, "name": "Alice A.", "avatar": "/auth/me/avatar"}
    assert me["session"]["since"] <= me["session"]["seen"] < me["session"]["expires"]
    pic = await call(g, "GET", "/auth/me/avatar", cookies={SESSION_COOKIE: raw})
    assert pic["status"] == 200 and pic["body"].startswith(b"\x89PNG") and pic["headers"]["content-type"] == ["image/png"]
    assert pic["headers"]["content-security-policy"] == ["sandbox"]
    assert (await call(g, "GET", "/auth/me/avatar"))["status"] == 401  # signed out: nothing
    # A later sign-in without a picture keeps the one there is; the name follows GitHub.
    g.github = FakeGitHub("Alice-GH", uid=101, name="Alice B.", avatar=None)
    await sign_in(g)
    assert store.github("alice") == {"login": "Alice-GH", "id": 101, "name": "Alice B.", "avatar": True}
    tok = store.new_token("alice", "cli")["token"]
    me = (await call(g, "GET", "/auth/me", headers={"Authorization": f"Bearer {tok}"}))["json"]
    assert me["kind"] == "token" and me["session"] is None


async def test_without_sign_in_the_profile_has_no_github(tmp_path):
    g, _ = gate(tmp_path, settings=AuthSettings())
    me = (await call(g, "GET", "/auth/me"))["json"]
    assert me["github"] is None and me["session"] is None and me["user"] == "host-user"
    assert (await call(g, "GET", "/auth/me/avatar"))["status"] == 404


async def test_avatars_come_only_from_githubs_avatar_host():
    class Resp:
        def __init__(self, data):
            self.status, self.content = 200, self

        async def iter_chunked(self, n):  # arrives in pieces: all of it must be read
            for i in range(0, len(self.data), 7):
                yield self.data[i:i + 7]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class Http:
        def __init__(self, data):
            self.data, self.urls = data, []

        def get(self, url):
            self.urls.append(url)
            r = Resp(self.data)
            r.data = self.data
            return r

    png = b"\x89PNG\r\n\x1a\n" + b"x" * 10
    http = Http(png)
    assert await GitHub._avatar(http, "https://avatars.githubusercontent.com/u/1?v=4") == png
    assert http.urls == ["https://avatars.githubusercontent.com/u/1?v=4&s=128"]
    assert await GitHub._avatar(http, "https://evil.example/u/1") is None and len(http.urls) == 1  # never fetched
    assert await GitHub._avatar(Http(b"<svg onload=alert(1)>"), "https://avatars.githubusercontent.com/u/1") is None
    assert await GitHub._avatar(Http(b"\x89PNG\r\n\x1a\n" + b"x" * 400_000), "https://avatars.githubusercontent.com/u/1") is None


def test_an_auth_db_from_before_profiles_gains_the_new_columns(tmp_path):
    import sqlite3

    db = sqlite3.connect(tmp_path / "auth.db")
    db.execute("CREATE TABLE github (person TEXT PRIMARY KEY, login TEXT NOT NULL, id INTEGER NOT NULL)")
    db.execute("INSERT INTO github VALUES ('alice', 'alice-gh', 101)")
    db.commit(); db.close()
    st = AuthStore(tmp_path / "auth.db")
    assert st.github("alice") == {"login": "alice-gh", "id": 101, "name": "", "avatar": False}


def test_profile_language(tmp_path):
    st = AuthStore(tmp_path / "auth.db")
    assert st.profile("alice")["language"] == ""  # not chosen: English
    assert st.save_profile("alice", {"language": "zh"})["language"] == "zh"
    assert st.save_profile("alice", {"language": "klingon"})["language"] == "zh"  # unknown: kept as it was
    assert st.save_profile("alice", {"email": "a@x"})["language"] == "zh"
    assert st.save_profile("alice", {"language": ""})["language"] == ""
