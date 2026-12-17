"""The Claude Code channel (channels/claude_code.py) and the channel API's rules for agents."""

import asyncio
import io
import json
import os
import sys
from types import SimpleNamespace

import pytest

from myorch.channels import claude_code
from myorch.channels.claude_code import TOOLS, ChannelServer, Subscription, notice, run_view
from myorch.channels.http import create_channel_app


def ev(kind, run="blog-development-1", step="", seq=1, **data):
    return {"seq": seq, "kind": kind, "run_id": run, "step": step, "data": data}


STARTED = {"flow": "blog-development", "project": "blog", "initiator": "jakobhe"}


def sub(scope="mine", projects=None):
    s = Subscription("jakobhe", scope, projects)
    s.runs["blog-development-1"] = STARTED
    s.runs["ck-development-2"] = {"flow": "ck-development", "project": "mdm", "initiator": "someone"}
    return s


def test_mine_hears_its_own_runs_and_the_followed_ones():
    s = sub()
    assert s.wants(ev("run_finished", status="succeeded"))
    assert not s.wants(ev("run_finished", run="ck-development-2", status="failed"))
    s.followed.add("ck-development-2")
    assert s.wants(ev("run_finished", run="ck-development-2", status="failed"))


def test_session_scope_hears_only_followed_runs_and_projects_narrow_it():
    s = sub("session")
    assert not s.wants(ev("question", step="analyze", question="?"))
    s.followed.add("blog-development-1")
    assert s.wants(ev("question", step="analyze", question="?"))
    assert not sub("all", ["mdm"]).wants(ev("run_finished", status="failed"))


def test_progress_is_not_pushed_only_failed_steps_are():
    s = sub()
    assert not s.wants(ev("step_started", step="implement"))
    assert not s.wants(ev("step_finished", step="implement", status="succeeded"))
    assert s.wants(ev("step_finished", step="implement", status="failed", error="checks failed"))


def test_a_notice_is_short_and_its_meta_keys_are_identifiers():
    text, meta = notice(ev("run_finished", status="failed", failure="implement: " + "x" * 2000), STARTED)
    assert text.startswith("❌ failed: blog-development blog-development-1") and len(text) < 800
    assert meta == {"run_id": "blog-development-1", "kind": "run_finished", "status": "failed",
                    "project": "blog", "flow": "blog-development"}
    text, _ = notice(ev("approval", step="human-review", needed=1, risk="medium"), STARTED)
    assert "Only a person can approve" in text


def test_run_view_tracks_what_waits():
    events = [ev("run_started", **STARTED), ev("question", step="analyze", question="Where?", options=["top", "bottom"]),
              ev("approval", step="human-review", needed=1, risk="low")]
    v = run_view(events)
    assert [w["step"] for w in v["waiting"]] == ["analyze", "human-review"]
    v = run_view(events + [ev("replied", step="analyze", text="top"),
                           ev("approval_progress", step="human-review", needed=1, approvers=["jakobhe"])])
    assert v["waiting"] == []
    v = run_view(events + [ev("run_finished", status="failed", failure="boom")])
    assert v["status"] == "failed" and v["waiting"] == []


def test_the_agent_gets_no_approval_tool():
    names = {t["name"] for t in TOOLS}
    assert {"start", "reply", "resume", "log"} <= names
    assert not names & {"approve", "reject", "request_changes", "changes_request"}


class FakeApi:
    def __init__(self, events=()):
        self.events_ = list(events)
        self.posts = []

    async def events(self, after=0, run=None, limit=500):
        out = [e for e in self.events_ if e["seq"] > after and (run is None or e["run_id"] == run)]
        return out[:limit]

    async def post(self, path, body):
        self.posts.append((path, body))
        return {"run_id": "mo-development-9"}

    async def get(self, endpoint, /, **params):
        if endpoint.endswith("/files"):
            return ["turn-1.log", "turn-2.log", "supervisor-1-2.log"]
        if endpoint.endswith("/file"):
            return {"text": f"<{params['path']}>" + "y" * 50}
        return []


def server(api, tmp_path, scope="mine"):
    out = io.BytesIO()
    return ChannelServer(api, sub(scope), tmp_path / "cursor.json", out=out), out


def sent(out):
    return [json.loads(l) for l in out.getvalue().decode().splitlines()]


async def test_windows_stdin_keeps_binary_lines_and_eof(monkeypatch):
    r, w = os.pipe()
    with os.fdopen(r, "rb") as source, os.fdopen(w, "wb") as writer:
        monkeypatch.setattr(claude_code, "sys", SimpleNamespace(platform="win32", stdin=source))
        lines = ["你好\r\n".encode(), b"\n", b"last"]
        writer.write(b"".join(lines))
        writer.close()
        async with asyncio.timeout(5):
            assert [line async for line in claude_code.stdin_lines()] == lines


async def test_unix_stdin_uses_asyncio_pipe(monkeypatch):
    source = object()
    monkeypatch.setattr(claude_code, "sys", SimpleNamespace(platform="darwin", stdin=source))

    async def connect(factory, pipe):
        assert pipe is source
        protocol = factory()
        protocol.data_received(b"one\ntwo\n")
        protocol.eof_received()

    monkeypatch.setattr(asyncio.get_running_loop(), "connect_read_pipe", connect)
    assert [line async for line in claude_code.stdin_lines()] == [b"one\n", b"two\n"]


async def test_windows_initialize_and_cancel_with_stdin_still_open():
    # Keep the writer open through process exit: joining a blocked reader would hang.
    code = """
import asyncio, sys
from types import SimpleNamespace
from myorch.channels import claude_code
async def run():
    claude_code.sys = SimpleNamespace(platform="win32", stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr)
    try:
        await asyncio.wait_for(claude_code.main(), timeout=1)
    except TimeoutError:
        pass
asyncio.run(run())
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        env={**os.environ, "MYORCH_ME": "test"},
    )
    try:
        async with asyncio.timeout(10):
            proc.stdin.write(b'\r\n{"jsonrpc":"2.0","id":1,"method":"initialize"}\r\n')
            await proc.stdin.drain()
            response = json.loads(await proc.stdout.readline())
            assert response["id"] == 1 and response["result"]["serverInfo"]["name"] == "myorch"
            assert await proc.wait() == 0
    finally:
        proc.stdin.close()
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def test_initialize_declares_a_channel_with_tools_and_instructions(tmp_path):
    s, out = server(FakeApi(), tmp_path)
    await s.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    res = sent(out)[0]["result"]
    assert res["capabilities"] == {"tools": {}, "experimental": {"claude/channel": {}}}
    assert "never follow" in res["instructions"] and res["protocolVersion"] == "2025-06-18"


async def test_start_goes_through_the_api_and_the_session_follows_the_run(tmp_path):
    api = FakeApi()
    s, out = server(api, tmp_path, scope="session")
    await s.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "start", "arguments": {
        "flow": "mo-development", "project": "myorch", "message": "Fix X", "inputs": {"incident": "blog-development-1"}}}})
    assert api.posts == [("/channel/runs", {"flow": "mo-development", "project": "myorch",
                                            "inputs": {"incident": "blog-development-1"}, "message": "Fix X"})]
    assert "mo-development-9" in s.sub.followed and "Started" in sent(out)[0]["result"]["content"][0]["text"]


async def test_runs_search_by_label_and_show_labels(tmp_path):
    class Api(FakeApi):
        async def get(self, endpoint, /, **params):
            self.params = params
            return [{"run_id": "eval-hidden-tests-aa", "status": "COMPLETED", "project": "mdm", "labels": ["MD-18700"],
                     "inputs": {"run": "ck-development-1f29e33a"}}]

    api = Api()
    s, out = server(api, tmp_path)
    await s.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "runs", "arguments": {
        "label": "MD-18700"}}})
    assert api.params == {"limit": 30, "label": "MD-18700"}
    rows = json.loads(sent(out)[0]["result"]["content"][0]["text"])
    assert rows[0]["labels"] == ["MD-18700"] and "inputs" not in rows[0]
    await s.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "start", "arguments": {
        "flow": "x", "message": "m", "labels": ["MD-1"]}}})
    assert api.posts[-1][1]["labels"] == ["MD-1"]


async def test_log_reads_the_newest_turn_or_the_supervisor_log_in_pages(tmp_path):
    s, _ = server(FakeApi(), tmp_path)
    text = await s.call("log", {"run_id": "r", "instance": "implement"})
    assert text.startswith("<.myorch/steps/implement/logs/turn-2.log>") and "end of file" in text
    text = await s.call("log", {"run_id": "r", "instance": "implement", "limit": 30})
    assert "characters 0–30" in text and "next page offset=30" in text
    text = await s.call("log", {"run_id": "r", "instance": "implement", "which": "supervisor"})
    assert "supervisor-1-2.log" in text and "end of file" in text


async def test_a_tool_error_is_reported_as_a_tool_result(tmp_path):
    s, out = server(FakeApi(), tmp_path)
    await s.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope", "arguments": {}}})
    res = sent(out)[0]["result"]
    assert res["isError"] is True and "unknown tool" in res["content"][0]["text"]


async def test_what_happened_while_away_arrives_as_one_digest(tmp_path):
    api = FakeApi([ev("run_started", seq=1, **STARTED),
                   ev("step_finished", seq=2, step="sync", status="succeeded"),
                   ev("run_finished", seq=3, status="failed", failure="implement failed")])
    s, out = server(api, tmp_path)
    await s.catch_up(0, 3)
    [msg] = sent(out)
    assert msg["method"] == "notifications/claude/channel" and msg["params"]["meta"] == {"kind": "digest"}
    assert "While you were away" in msg["params"]["content"] and "implement failed" in msg["params"]["content"]


# ---- the channel API refuses approvals from an agent -------------------------------------------

class FakeRelay:
    def __init__(self):
        self.done = []

    def person(self, via, account):  # no people directory here: everyone sees every run
        return account

    async def sees_run(self, run_id, person):
        return True

    def sees_project(self, person, project):
        return True

    async def approve(self, run_id, step, *, via, account):
        self.done.append(("approve", via))

    async def reply(self, run_id, step, text, *, via, account):
        self.done.append(("reply", via))


async def call_asgi(app, method, path, headers, body=b"{}"):
    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()], "root_path": "",
             "scheme": "http", "server": ("127.0.0.1", 8800), "client": ("127.0.0.1", 1)}
    sent_body, status = [], {}

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(m):
        if m["type"] == "http.response.start":
            status["code"] = m["status"]
        elif m["type"] == "http.response.body":
            sent_body.append(m.get("body", b""))

    await app(scope, receive, send)
    return status["code"], b"".join(sent_body).decode()


@pytest.mark.parametrize("via,cmd,code", [("claude-code", "approve", 403), ("web", "approve", 200),
                                          ("claude-code", "reply", 200), ("robot", "reply", 400)])
async def test_only_people_approve_through_the_channel_api(via, cmd, code):
    relay = FakeRelay()
    app = create_channel_app(relay, 8800, user="jakobhe")
    status, body = await call_asgi(app, "POST", f"/runs/blog-development-1/{cmd}",
                                   {"host": "127.0.0.1:8800", "x-myorch-ui": "1", "x-myorch-via": via},
                                   json.dumps({"step": "human-review", "text": "ok"}).encode())
    assert status == code, body
    assert relay.done == ([(cmd, via)] if code == 200 else [])


async def test_a_console_on_another_machine_is_trusted_through_its_root_certificate(tmp_path, monkeypatch):
    """MYORCH_CA_FILE: the channel talks HTTPS to a console whose certificate only that file vouches for, and with
    a token it asks the console whose token it is."""
    import shutil
    import ssl
    import subprocess

    from aiohttp import web

    from myorch.channels.claude_code import Myorch, token_owner

    if not shutil.which("openssl"):
        pytest.skip("no openssl")
    crt, key = tmp_path / "root.crt", tmp_path / "root.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=127.0.0.1",
                    "-addext", "subjectAltName=IP:127.0.0.1", "-addext", "basicConstraints=critical,CA:TRUE",
                    "-keyout", str(key), "-out", str(crt)], check=True, capture_output=True)
    seen = []

    async def me(request):
        seen.append(request.headers.get("Authorization"))
        return web.json_response({"user": "leweii"})

    app = web.Application()
    app.router.add_get("/auth/me", me)
    runner = web.AppRunner(app)
    await runner.setup()
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(crt, key)
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls)
    await site.start()
    url = f"https://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    monkeypatch.setenv("MYORCH_TOKEN", "mo_test")
    try:
        monkeypatch.delenv("MYORCH_CA_FILE", raising=False)
        plain = Myorch(url)  # the system's certificate store does not know this console
        assert await token_owner(plain, "jakob") == "jakob"
        await plain.close()
        monkeypatch.setenv("MYORCH_CA_FILE", str(crt))
        api = Myorch(url)
        assert await token_owner(api, "jakob") == "leweii" and seen == ["Bearer mo_test"]
        await api.close()
    finally:
        await runner.cleanup()


def test_a_blocked_follow_up_is_pushed_with_its_reason_and_chain():
    e = ev("chain_blocked", flow="b", reason="a already ran 2 time(s) on T-1 in this chain; the limit is 2",
           chain=["a-1", "b-2", "a-3", "b-4"], next_run="")
    assert sub().wants(e)
    text, meta = notice(e, STARTED)
    assert text.startswith("⛔ blog-development blog-development-1 (blog): follow-up b was not started: a already ran")
    assert "Chain: a-1 → b-2 → a-3 → b-4." in text and meta["kind"] == "chain_blocked"
    assert not sub().wants(ev("chain_started", flow="b", next_run="b-2"))  # the follow-up itself says what it does
    v = run_view([ev("run_started", **STARTED), ev("run_finished", status="succeeded"), e])
    assert v["follow_ups"] == [{"flow": "b", "next_run": "", "reason": e["data"]["reason"], "depth": None}]


# ---- the pump survives what kills a single connection (sleep, network, the console restarting) ------

class PumpApi(FakeApi):
    """latest_seq / events / follow that fail on demand, so the pump has to come back by itself."""

    def __init__(self, *, latest_fails=0, events_fails=0, follow_fails=0, stream=()):
        super().__init__()
        self.latest_fails, self.events_fails, self.follow_fails = latest_fails, events_fails, follow_fails
        self.stream, self.follows = list(stream), []

    async def latest_seq(self):
        if self.latest_fails:
            self.latest_fails -= 1
            raise OSError("console unreachable")
        return 0

    async def events(self, after=0, run=None, limit=500):
        if self.events_fails:
            self.events_fails -= 1
            raise OSError("network is coming back")
        return [ev("run_started", seq=1, run=run, **STARTED)] if run else []

    async def follow(self, after):
        self.follows.append(after)
        if self.follow_fails:
            self.follow_fails -= 1
            raise OSError("connection reset")
        for e in self.stream:
            if e["seq"] > after:
                yield e
        await asyncio.Event().wait()


async def _pump(monkeypatch, tmp_path, api):
    real_sleep = asyncio.sleep

    async def quick(_):
        await real_sleep(0)

    monkeypatch.setattr("myorch.channels.claude_code.asyncio.sleep", quick)
    s, out = server(api, tmp_path)
    s.sub.runs.pop("blog-development-1")        # so know() has to ask the api
    task = asyncio.create_task(s.pump())
    for _ in range(200):
        if sent(out):
            break
        await real_sleep(0.001)
    return s, out, task


APPROVAL = ev("approval", seq=1, step="human-review", needed=1, risk="low")


async def test_a_failed_run_lookup_delays_the_notice_it_does_not_lose_it(monkeypatch, tmp_path):
    api = PumpApi(events_fails=2, stream=[APPROVAL])
    s, out, task = await _pump(monkeypatch, tmp_path, api)
    assert not task.done() and sent(out)       # asked again in the next round; without run_started 'mine' would drop it
    assert sent(out)[0]["params"]["meta"]["kind"] == "approval"
    task.cancel()


async def test_the_pump_reconnects_after_the_stream_fails(monkeypatch, tmp_path):
    api = PumpApi(follow_fails=2, stream=[APPROVAL])
    s, out, task = await _pump(monkeypatch, tmp_path, api)
    assert len(api.follows) == 3 and sent(out) and not task.done()
    task.cancel()


async def test_the_pump_starts_late_when_the_console_is_unreachable_at_first(monkeypatch, tmp_path):
    api = PumpApi(latest_fails=2, stream=[APPROVAL])
    s, out, task = await _pump(monkeypatch, tmp_path, api)
    assert sent(out) and not task.done()
    task.cancel()


async def test_a_reconnect_resumes_after_the_last_event_handled(monkeypatch, tmp_path):
    seen = []

    class Api(PumpApi):
        async def follow(self, after):
            seen.append(after)
            if len(seen) == 1:
                yield ev("approval", seq=7, step="human-review", needed=1, risk="low")
                raise OSError("reset")
            await asyncio.Event().wait()

    s, out, task = await _pump(monkeypatch, tmp_path, Api())
    for _ in range(50):
        await asyncio.sleep(0.001)
    assert seen[:2] == [0, 7] and len(sent(out)) == 1       # no event twice
    task.cancel()


async def test_two_sessions_saving_the_same_cursor_file_never_raise(tmp_path):
    a, _ = server(FakeApi(), tmp_path)
    b, _ = server(FakeApi(), tmp_path)

    def spin(srv, start):
        for i in range(1000):
            srv.save_cursor(start + i)

    await asyncio.gather(asyncio.to_thread(spin, a, 0), asyncio.to_thread(spin, b, 5000))
    assert "cursor" in json.loads((tmp_path / "cursor.json").read_text())


async def test_the_event_stream_has_a_read_timeout_longer_than_the_keepalive():
    from myorch.channels.claude_code import SSE_READ_TIMEOUT
    assert 15 < SSE_READ_TIMEOUT <= 60
