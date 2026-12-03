"""Login for the console and the relay: GitHub sign-in, sessions, personal tokens, profiles.

With GitHub OAuth configured (MYORCH_GITHUB_CLIENT_ID, MYORCH_GITHUB_CLIENT_SECRET and MYORCH_PUBLIC_URL,
the address people open), every request needs a person: a browser session from signing in with GitHub,
or a personal token (`Authorization: Bearer mo_...`) for the host CLI, the Claude Code channel and
deploy/update.sh. A GitHub login is a person only when channels.yaml identities lists it (`github:`);
nobody else gets in. Without OAuth (a single-user machine) there is no sign-in: every request acts as the
host's user (MYORCH_USER), as before. Who may decide a run (RunState.deciders) applies either way.

- Sessions and tokens are stored hashed in myorch-data/auth.db; the GitHub access token is used once to
  read the login and then revoked, never stored.
- A token can do what its person can, except approve, reject and request changes (HUMAN_ONLY in
  channels/http.py): approvals come from a person at a browser or in Slack, not from a program
  holding a token, so an agent given a token still cannot approve.
- Profiles (display name, email, notification settings) are per person, in the same database.

The OAuth client secret is a channel credential (docs/09-principles.md, 1): only the ui service gets it
(deploy/secrets/github-oauth.env). Design: docs/notes/2026-12-01-console-login.md.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from myorch.channels.model import ChannelsConfig

log = logging.getLogger(__name__)

# Who the current request acts as, and how they were authenticated: "session" (signed in with GitHub),
# "token" (a personal token) or "local" (no login configured: the host's user). Set per request by
# AuthGate; asyncio tasks and to_thread copy it.
CURRENT_USER: contextvars.ContextVar[str | None] = contextvars.ContextVar("myorch_user", default=None)
CURRENT_KIND: contextvars.ContextVar[str] = contextvars.ContextVar("myorch_auth_kind", default="local")

SESSION_COOKIE = "myorch_session"
STATE_COOKIE = "myorch_oauth_state"
SESSION_DAYS = 30
TOKEN_PREFIX = "mo_"
GITHUB_AUTHORIZE = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN = "https://github.com/login/oauth/access_token"
GITHUB_API = "https://api.github.com"
NOTIFY_KINDS = ("question", "approval", "finished", "failed")
# The language agents write their messages in (questions, options, summaries) for the runs a person starts
# (core/prompt.py). "": not chosen, English.
LANGUAGES = {"en": "English", "zh": "Chinese (Simplified)"}
DEFAULT_PROFILE: dict[str, Any] = {"display_name": "", "email": "", "browser": True, "slack": True, "language": "",
                                   "notify": {k: True for k in NOTIFY_KINDS}}
CSP = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def acting_user(default: str) -> str:
    """The person the current request acts as; `default` outside a request (or without login)."""
    return CURRENT_USER.get() or default


def acting_kind() -> str:
    return CURRENT_KIND.get()


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class GitHubUser:
    """What a sign-in learns about the GitHub account; the avatar is fetched once and kept (the page's
    CSP loads images only from the console itself)."""
    login: str
    id: int
    name: str = ""
    avatar: bytes | None = None


AVATAR_HOST = "https://avatars.githubusercontent.com/"
AVATAR_MAX = 300_000
AVATAR_TYPES = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}


@dataclass(frozen=True)
class AuthSettings:
    client_id: str = ""
    client_secret: str = ""
    public_url: str = ""  # e.g. https://192.168.11.15: the callback is <public_url>/auth/callback

    @property
    def enabled(self) -> bool:
        return bool(self.client_id)

    @property
    def secure(self) -> bool:
        return self.public_url.startswith("https://")

    @property
    def callback(self) -> str:
        return self.public_url.rstrip("/") + "/auth/callback"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> AuthSettings:
        e = os.environ if env is None else env
        s = cls(e.get("MYORCH_GITHUB_CLIENT_ID", "").strip(), e.get("MYORCH_GITHUB_CLIENT_SECRET", "").strip(),
                e.get("MYORCH_PUBLIC_URL", "").strip())
        if (s.client_id or s.client_secret or s.public_url) and not (s.client_id and s.client_secret and s.public_url):
            # Half a configuration must not silently mean "no login" (e.g. a missing secrets file while the
            # console is published at MYORCH_PUBLIC_URL): refuse to start instead.
            raise RuntimeError("GitHub login needs MYORCH_GITHUB_CLIENT_ID, MYORCH_GITHUB_CLIENT_SECRET (deploy/secrets/github-oauth.env) "
                               "and MYORCH_PUBLIC_URL together; with MYORCH_PUBLIC_URL set, the other two are missing")
        return s


async def github_account(login: str) -> tuple[str, int]:
    """A GitHub account's canonical login and numeric id, from GitHub's public API (no token; inviting
    someone pins their account before they first sign in). ValueError: no such account; RuntimeError:
    GitHub could not be asked (the invite then pins at first sign-in)."""
    import aiohttp

    if not re.match(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$", login or ""):
        raise ValueError(f"{login!r} is not a GitHub login")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
            async with http.get(f"{GITHUB_API}/users/{login}", headers={"Accept": "application/vnd.github+json"}) as r:
                if r.status == 404:
                    raise ValueError(f"There is no GitHub account {login!r}")
                if r.status != 200:
                    raise RuntimeError(f"GitHub answered {r.status}")
                data = await r.json(content_type=None) or {}
    except aiohttp.ClientError as e:
        raise RuntimeError(f"cannot reach GitHub: {e}") from e
    if not data.get("login") or not data.get("id"):
        raise RuntimeError("GitHub's answer has no login or id")
    return str(data["login"]), int(data["id"])


def person_for_github(cfg: ChannelsConfig, login: str) -> str | None:
    """The person whose identities list this GitHub login; None: not registered."""
    for person, accounts in cfg.identities.items():
        if login and (accounts or {}).get("github", "").lower() == login.lower():
            return person
    return None


def clean_profile(data: dict[str, Any], base: dict[str, Any] | None = None) -> dict[str, Any]:
    """A profile from user input: known keys only, right types, short strings."""
    out = json.loads(json.dumps(base or DEFAULT_PROFILE))
    for k in ("display_name", "email"):
        if k in data:
            out[k] = str(data.get(k) or "").strip()[:200]
    for k in ("browser", "slack"):
        if k in data:
            out[k] = bool(data[k])
    if str(data.get("language", "?") or "") in ("", *LANGUAGES):  # an unknown one keeps what was there
        out["language"] = str(data.get("language") or "")
    notify = data.get("notify")
    if isinstance(notify, dict):
        for k in NOTIFY_KINDS:
            if k in notify:
                out["notify"][k] = bool(notify[k])
    return out


class AuthStore:
    """Sessions, personal tokens and profiles in one SQLite file (myorch-data/auth.db)."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (hash TEXT PRIMARY KEY, person TEXT NOT NULL,
                    created REAL NOT NULL, expires REAL NOT NULL, seen REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS tokens (id TEXT PRIMARY KEY, hash TEXT UNIQUE NOT NULL,
                    person TEXT NOT NULL, name TEXT NOT NULL, created REAL NOT NULL, used REAL);
                CREATE TABLE IF NOT EXISTS profiles (person TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS github (person TEXT PRIMARY KEY, login TEXT NOT NULL, id INTEGER NOT NULL);
            """)
            have = {r[1] for r in self._db.execute("PRAGMA table_info(github)")}
            for col, kind in (("name", "TEXT NOT NULL DEFAULT ''"), ("avatar", "BLOB")):
                if col not in have:  # added after the table first shipped
                    self._db.execute(f"ALTER TABLE github ADD COLUMN {col} {kind}")

    def _q(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # sessions
    def new_session(self, person: str, now: float | None = None) -> str:
        raw, now = secrets.token_urlsafe(32), now or time.time()
        self._q("INSERT INTO sessions VALUES (?, ?, ?, ?, ?)", (_hash(raw), person, now, now + SESSION_DAYS * 86400, now))
        return raw

    def session_person(self, raw: str, now: float | None = None) -> str | None:
        now = now or time.time()
        rows = self._q("SELECT person, expires, seen FROM sessions WHERE hash = ?", (_hash(raw),)) if raw else []
        if not rows:
            return None
        person, expires, seen = rows[0]
        if expires < now:
            self._q("DELETE FROM sessions WHERE hash = ?", (_hash(raw),))
            return None
        if now - seen > 3600:
            self._q("UPDATE sessions SET seen = ? WHERE hash = ?", (now, _hash(raw)))
        return person

    def session_info(self, raw: str) -> dict[str, float] | None:
        rows = self._q("SELECT created, seen, expires FROM sessions WHERE hash = ?", (_hash(raw),)) if raw else []
        return {"since": rows[0][0], "seen": rows[0][1], "expires": rows[0][2]} if rows else None

    def end_session(self, raw: str) -> None:
        if raw:
            self._q("DELETE FROM sessions WHERE hash = ?", (_hash(raw),))

    def end_sessions_of(self, person: str) -> None:
        """Sign a person out everywhere and delete their tokens (removed by an admin)."""
        self._q("DELETE FROM sessions WHERE person = ?", (person,))
        self._q("DELETE FROM tokens WHERE person = ?", (person,))

    def end_sessions_of_unknown(self, people: set[str]) -> int:
        """Sign out people no longer in identities (run at start: removing someone takes effect)."""
        rows = self._q("SELECT DISTINCT person FROM sessions")
        gone = [p for (p,) in rows if p not in people]
        for p in gone:
            self._q("DELETE FROM sessions WHERE person = ?", (p,))
            self._q("DELETE FROM tokens WHERE person = ?", (p,))
        return len(gone)

    # personal tokens
    def new_token(self, person: str, name: str) -> dict[str, Any]:
        name = (name or "").strip()[:80] or "token"
        tid, raw = secrets.token_hex(6), TOKEN_PREFIX + secrets.token_urlsafe(32)
        self._q("INSERT INTO tokens VALUES (?, ?, ?, ?, ?, NULL)", (tid, _hash(raw), person, name, time.time()))
        return {"id": tid, "name": name, "token": raw}

    def tokens(self, person: str) -> list[dict[str, Any]]:
        rows = self._q("SELECT id, name, created, used FROM tokens WHERE person = ? ORDER BY created", (person,))
        return [{"id": i, "name": n, "created": c, "used": u} for i, n, c, u in rows]

    def revoke_token(self, person: str, tid: str) -> bool:
        before = len(self._q("SELECT 1 FROM tokens WHERE id = ? AND person = ?", (tid, person)))
        self._q("DELETE FROM tokens WHERE id = ? AND person = ?", (tid, person))
        return before > 0

    def token_person(self, raw: str) -> str | None:
        if not raw.startswith(TOKEN_PREFIX):
            return None
        rows = self._q("SELECT id, person, used FROM tokens WHERE hash = ?", (_hash(raw),))
        if not rows:
            return None
        tid, person, used = rows[0]
        now = time.time()
        if not used or now - used > 3600:
            self._q("UPDATE tokens SET used = ? WHERE id = ?", (now, tid))
        return person

    # GitHub accounts: a login can be renamed and the old name registered by someone else, so the
    # numeric id of the first sign-in is kept. The administrator changing the person's login in
    # channels.yaml (a different login) moves the pin.
    def pin_github(self, person: str, login: str, uid: int) -> bool:
        rows = self._q("SELECT login, id FROM github WHERE person = ?", (person,))
        if rows and rows[0][0].lower() == login.lower() and rows[0][1] != uid:
            return False
        self._q("INSERT INTO github (person, login, id) VALUES (?, ?, ?) "
                "ON CONFLICT(person) DO UPDATE SET login = excluded.login, id = excluded.id", (person, login, uid))
        return True

    def person_of_github_id(self, uid: int) -> str | None:
        """The person pinned to this GitHub account (its numeric id never changes, its login can)."""
        pin = self.github_pin(uid)
        return pin[0] if pin else None

    def github_pin(self, uid: int) -> tuple[str, str] | None:
        """(person, the login the pin was made for) of this GitHub account."""
        rows = self._q("SELECT person, login FROM github WHERE id = ?", (uid,))
        return (rows[0][0], rows[0][1]) if rows else None

    def drop_github_pin(self, person: str) -> None:
        """The person's GitHub account changed (by an admin): the old account no longer signs in as them."""
        self._q("DELETE FROM github WHERE person = ?", (person,))

    def save_github(self, person: str, user: GitHubUser) -> None:
        """The account's display name and avatar, as of this sign-in (after pin_github accepted it)."""
        self._q("UPDATE github SET name = ?, avatar = COALESCE(?, avatar) WHERE person = ?", (user.name, user.avatar, person))

    def github(self, person: str) -> dict[str, Any] | None:
        rows = self._q("SELECT login, id, name, avatar IS NOT NULL FROM github WHERE person = ?", (person,))
        return {"login": rows[0][0], "id": rows[0][1], "name": rows[0][2], "avatar": bool(rows[0][3])} if rows else None

    def avatar(self, person: str) -> bytes | None:
        rows = self._q("SELECT avatar FROM github WHERE person = ?", (person,))
        return rows[0][0] if rows and rows[0][0] else None

    # profiles
    def profile(self, person: str) -> dict[str, Any]:
        rows = self._q("SELECT data FROM profiles WHERE person = ?", (person,))
        try:
            return clean_profile(json.loads(rows[0][0]) if rows else {})
        except ValueError:
            return clean_profile({})

    def save_profile(self, person: str, data: dict[str, Any]) -> dict[str, Any]:
        prof = clean_profile(data, self.profile(person))
        self._q("INSERT INTO profiles VALUES (?, ?) ON CONFLICT(person) DO UPDATE SET data = excluded.data",
                (person, json.dumps(prof)))
        return prof


class GitHub:
    """The OAuth web flow against github.com (aiohttp; tests replace `login_of`)."""

    def __init__(self, settings: AuthSettings) -> None:
        self.s = settings

    def authorize_url(self, state: str) -> str:
        return GITHUB_AUTHORIZE + "?" + urlencode({"client_id": self.s.client_id, "redirect_uri": self.s.callback,
                                                   "state": state, "allow_signup": "false"})

    async def login_of(self, code: str) -> GitHubUser:
        """Exchange the code, read the account, revoke the token, fetch the avatar (best effort).
        ValueError when the account cannot be read."""
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.post(GITHUB_TOKEN, headers={"Accept": "application/json"}, data={
                    "client_id": self.s.client_id, "client_secret": self.s.client_secret,
                    "code": code, "redirect_uri": self.s.callback}) as r:
                tok = (await r.json(content_type=None) or {}).get("access_token") if r.status == 200 else None
            if not tok:
                raise ValueError("GitHub did not accept the sign-in (expired or reused code); try again")
            try:
                async with http.get(GITHUB_API + "/user", headers={"Authorization": f"Bearer {tok}",
                                                                  "Accept": "application/vnd.github+json"}) as r:
                    user = (await r.json(content_type=None) or {}) if r.status == 200 else {}
                    login, uid, name, avatar_url = user.get("login"), user.get("id"), user.get("name"), user.get("avatar_url")
            finally:
                try:  # we only needed the login: the token is not kept
                    async with http.delete(f"{GITHUB_API}/applications/{self.s.client_id}/token",
                                           auth=aiohttp.BasicAuth(self.s.client_id, self.s.client_secret),
                                           json={"access_token": tok}):
                        pass
                except aiohttp.ClientError:
                    log.warning("could not revoke the GitHub token after sign-in")
            avatar = await self._avatar(http, str(avatar_url or "")) if login and uid else None
        if not login or not uid:
            raise ValueError("could not read the GitHub account")
        return GitHubUser(str(login), int(uid), str(name or "")[:200], avatar)

    @staticmethod
    async def _avatar(http, url: str) -> bytes | None:
        """The avatar picture, only from GitHub's avatar host, bounded, and only a known image type."""
        import aiohttp

        if not url.startswith(AVATAR_HOST):
            return None
        try:
            async with http.get(url + ("&" if "?" in url else "?") + "s=128") as r:
                if r.status != 200:
                    return None
                data = b""  # all of it: content.read(n) returns only what has arrived so far (a cut-off picture)
                async for chunk in r.content.iter_chunked(65536):
                    data += chunk
                    if len(data) > AVATAR_MAX:
                        return None
        except (aiohttp.ClientError, TimeoutError):
            return None
        from myorch.attachments import sniff_image

        return data if data and len(data) <= AVATAR_MAX and sniff_image(data) in AVATAR_TYPES else None


def _cookies(scope) -> dict[str, str]:
    """Cookies as browsers send them. Lenient (Starlette's parser): one malformed cookie of another app
    on the same host does not hide ours."""
    from starlette.requests import cookie_parser

    return cookie_parser("; ".join(v.decode("latin-1") for k, v in scope.get("headers", []) if k == b"cookie"))


def _cookie(name: str, value: str, *, max_age: int, path: str, secure: bool) -> str:
    parts = [f"{name}={value}", f"Path={path}", f"Max-Age={max_age}", "HttpOnly", "SameSite=Lax"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def _page(title: str, body: str, status: int = 200, headers: list[tuple[bytes, bytes]] | None = None):
    html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{escape(title)} · myorch</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
body{{font:15px/1.5 system-ui,sans-serif;background:#0f1115;color:#e6e6e6;display:grid;place-items:center;min-height:100vh;margin:0}}
main{{max-width:440px;padding:32px;border:1px solid #2a2e36;border-radius:10px;background:#161920}}
h1{{font-size:18px;margin:0 0 12px}} p{{color:#b8bcc6}} code{{background:#22262e;padding:1px 5px;border-radius:4px}}
a.btn{{display:inline-block;margin-top:8px;padding:9px 16px;border-radius:7px;background:#2f6feb;color:#fff;text-decoration:none;font-weight:600}}
</style></head><body><main>{body}</main></body></html>"""
    return status, html.encode(), [(b"content-type", b"text/html; charset=utf-8"),
                                   (b"content-security-policy", CSP.encode()), *(headers or [])]


class AuthGate:
    """ASGI wrapper around `myorch serve`'s app (the console and /channel): /auth/* routes, and the
    person of every other request. Host checks stay in the wrapped apps; /auth/* checks Host itself."""

    PUBLIC_PREFIXES = ("/static/",)

    def __init__(self, app, *, settings: AuthSettings, store: AuthStore, cfg: ChannelsConfig | None = None,
                 default_user: str, allowed_hosts: set[str], github: GitHub | None = None, directory=None) -> None:
        # `directory` (channels/people.py): channels.yaml and the admin page's people, read live, so an
        # invite or a removal takes effect at once. `cfg`: a fixed set of people (tests, no admin page).
        self.app, self.s, self.store, self._cfg, self.directory = app, settings, store, cfg, directory
        self.default_user, self.allowed_hosts = default_user, allowed_hosts
        self.github = github or GitHub(settings)
        cfg = self.cfg
        if settings.enabled:
            n = store.end_sessions_of_unknown(set(cfg.identities))
            if n:
                log.info("signed out %d person(s) no longer in channels.yaml identities", n)
            if not any((a or {}).get("github") for a in cfg.identities.values()):
                log.warning("GitHub login is on but no identity in channels.yaml has a github: login; nobody can sign in")

    @property
    def cfg(self) -> ChannelsConfig:
        return self.directory.config() if self.directory is not None else (self._cfg or ChannelsConfig())

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket" and self.s.enabled:  # no websocket routes; none unauthenticated either
            return await send({"type": "websocket.close", "code": 1008})
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if path.startswith("/auth/"):
            return await self._auth_route(scope, receive, send, path)
        person, kind = self._who(scope)
        if person is None and not path.startswith(self.PUBLIC_PREFIXES):
            if scope.get("method") == "GET" and path == "/":
                return await self._respond(send, 303, b"", [(b"location", b"/auth/login")])
            return await self._json(send, 401, {"error": "Sign in first.", "login": "/auth/login"})
        tu, tk = CURRENT_USER.set(person), CURRENT_KIND.set(kind)
        try:
            return await self.app(scope, receive, send)
        finally:
            CURRENT_USER.reset(tu)
            CURRENT_KIND.reset(tk)

    def _who(self, scope) -> tuple[str | None, str]:
        if not self.s.enabled:
            return self.default_user, "local"
        headers = {k.decode().lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            person = self.store.token_person(auth[7:].strip())
            return (person, "token") if person in self.cfg.identities else (None, "token")
        person = self.store.session_person(_cookies(scope).get(SESSION_COOKIE, ""))
        return (person, "session") if person in self.cfg.identities else (None, "session")

    # ---- /auth/* -----------------------------------------------------------------------

    async def _auth_route(self, scope, receive, send, path: str):
        headers = {k.decode().lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        if headers.get("host", "") not in self.allowed_hosts:
            return await self._respond(send, 403, b"bad host", [(b"content-type", b"text/plain")])
        method = scope.get("method", "GET")
        if method not in ("GET", "HEAD") and headers.get("x-myorch-ui") != "1":
            return await self._respond(send, 403, b"missing X-Myorch-UI header", [(b"content-type", b"text/plain")])
        q = dict(p.split("=", 1) if "=" in p else (p, "") for p in scope.get("query_string", b"").decode().split("&") if p)
        if path == "/auth/login":
            return await self._login_page(send)
        if path == "/auth/github" and self.s.enabled:
            state = secrets.token_urlsafe(24)
            cookie = _cookie(STATE_COOKIE, state, max_age=600, path="/auth/", secure=self.s.secure)
            return await self._respond(send, 303, b"", [(b"location", self.github.authorize_url(state).encode()),
                                                        (b"set-cookie", cookie.encode())])
        if path == "/auth/callback" and self.s.enabled:
            return await self._callback(scope, send, q)
        if path == "/auth/logout" and method == "POST":
            raw = _cookies(scope).get(SESSION_COOKIE, "")
            self.store.end_session(raw)
            gone = _cookie(SESSION_COOKIE, "", max_age=0, path="/", secure=self.s.secure)
            return await self._json(send, 200, {"ok": True, "login": "/auth/login"}, [(b"set-cookie", gone.encode())])
        if path.startswith("/auth/me"):
            person, kind = self._who(scope)
            if person is None:
                return await self._json(send, 401, {"error": "Sign in first.", "login": "/auth/login"})
            return await self._me(scope, receive, send, path, method, person, kind)
        return await self._json(send, 404, {"error": "not found"})

    async def _login_page(self, send):
        if not self.s.enabled:
            return await self._respond(send, 303, b"", [(b"location", b"/")])
        body = ("<h1>myorch</h1><p>Sign in with your GitHub account. Only accounts listed in "
                "<code>channels.yaml</code> can enter.</p><a class=\"btn\" href=\"/auth/github\">Sign in with GitHub</a>")
        return await self._respond(send, *_page("Sign in", body))

    async def _callback(self, scope, send, q: dict[str, str]):
        from urllib.parse import unquote_plus

        state, code = unquote_plus(q.get("state", "")), unquote_plus(q.get("code", ""))
        expected = _cookies(scope).get(STATE_COOKIE, "")
        clear_state = (b"set-cookie", _cookie(STATE_COOKIE, "", max_age=0, path="/auth/", secure=self.s.secure).encode())
        again = "<p><a class=\"btn\" href=\"/auth/github\">Try again</a></p>"
        if not code or not expected or not secrets.compare_digest(state.encode(), expected.encode()):
            return await self._respond(send, *_page("Sign-in failed", "<h1>Sign-in failed</h1><p>The sign-in link "
                                                      "expired or did not come from this page.</p>" + again, 400, [clear_state]))
        try:
            gh = await self.github.login_of(code)
            login, uid = gh.login, gh.id
        except Exception as e:  # network, GitHub refusal
            log.warning("GitHub sign-in failed: %s", e)
            return await self._respond(send, *_page("Sign-in failed", f"<h1>Sign-in failed</h1><p>{escape(str(e))}</p>"
                                                      + again, 502, [clear_state]))
        # The account's numeric id first: pinned at the first sign-in or when an admin invited it, it stays
        # right when the login is renamed (and a login someone else registers later does not match it).
        person = None
        pin = self.store.github_pin(uid)
        if pin is not None and pin[0] in self.cfg.identities:
            configured = (self.cfg.identities[pin[0]] or {}).get("github", "")
            if configured.lower() == pin[1].lower():  # the pin is for the account the person is configured with
                person = pin[0]
                if login.lower() != configured.lower() and self.directory is not None:
                    self.directory.github_renamed(person, login)  # the same account, renamed on GitHub
            else:  # an admin changed the person's account since: the pinned (old) account no longer counts
                self.store.drop_github_pin(pin[0])
        if person is None:
            person = person_for_github(self.cfg, login)
        if person is None:
            log.info("GitHub login %s is not in channels.yaml identities: refused", login)
            return await self._respond(send, *_page("Not registered", f"<h1>Not registered</h1><p>The GitHub account "
                                                      f"<code>{escape(login)}</code> is not a person in myorch. Ask the "
                                                      "administrator to add it to <code>channels.yaml</code> identities "
                                                      f"(<code>github: {escape(login)}</code>).</p>", 403, [clear_state]))
        if not self.store.pin_github(person, login, uid):
            # Same login, another account: the login was renamed and taken by someone else.
            log.warning("GitHub login %s (id %s) is not the account %s first signed in with: refused", login, uid, person)
            return await self._respond(send, *_page("Not this account", f"<h1>Not this account</h1><p><code>{escape(login)}</code> "
                                                      "is not the GitHub account this person first signed in with (the name may have "
                                                      "changed hands). Ask the administrator.</p>", 403, [clear_state]))
        self.store.save_github(person, gh)
        raw = self.store.new_session(person)
        log.info("%s signed in (GitHub %s)", person, login)
        cookie = _cookie(SESSION_COOKIE, raw, max_age=SESSION_DAYS * 86400, path="/", secure=self.s.secure)
        return await self._respond(send, 303, b"", [(b"location", b"/"), (b"set-cookie", cookie.encode()), clear_state])

    async def _me(self, scope, receive, send, path: str, method: str, person: str, kind: str):
        """GET /auth/me; POST /auth/me/profile {..}; POST /auth/me/tokens {name}; POST /auth/me/tokens/<id>/revoke.
        A token can only read: profile and tokens change from a signed-in browser (or without sign-in)."""
        if method == "GET" and path == "/auth/me":
            gh = self.store.github(person)
            session = self.store.session_info(_cookies(scope).get(SESSION_COOKIE, "")) if kind == "session" else None
            return await self._json(send, 200, {
                "user": person, "auth": self.s.enabled, "kind": kind, "profile": self.store.profile(person),
                "accounts": self.cfg.identities.get(person, {}), "tokens": self.store.tokens(person),
                "admin": self.directory.is_admin(person) if self.directory is not None else not self.s.enabled,
                "projects": self.directory.memberships(person) if self.directory is not None else {},
                "github": {**gh, "avatar": "/auth/me/avatar" if gh["avatar"] else None} if gh else None,
                "session": session})
        if method == "GET" and path == "/auth/me/avatar":
            from myorch.attachments import sniff_image

            data = self.store.avatar(person)
            if not data:
                return await self._json(send, 404, {"error": "no avatar"})
            # An image only: no script even when opened on its own; private to the signed-in browser.
            return await self._respond(send, 200, data, [(b"content-type", AVATAR_TYPES[sniff_image(data) or "png"].encode()),
                                                         (b"content-security-policy", b"sandbox"),
                                                         (b"x-content-type-options", b"nosniff")])
        if method != "POST":
            return await self._json(send, 405, {"error": "method not allowed"})
        if kind == "token":  # a program holding a token (maybe an agent) changes neither tokens nor notifications
            return await self._json(send, 403, {"error": "Change your profile and tokens in the console, signed in."})
        body = await self._body(receive)
        if path == "/auth/me/profile":
            return await self._json(send, 200, {"profile": self.store.save_profile(person, body)})
        if path == "/auth/me/tokens":
            return await self._json(send, 200, self.store.new_token(person, str(body.get("name") or "")))
        parts = path.split("/")
        if len(parts) == 6 and parts[3] == "tokens" and parts[5] == "revoke":
            if self.store.revoke_token(person, parts[4]):
                return await self._json(send, 200, {"ok": True})
            return await self._json(send, 404, {"error": "No such token."})
        return await self._json(send, 404, {"error": "not found"})

    # ---- ASGI helpers ------------------------------------------------------------------

    @staticmethod
    async def _body(receive, limit: int = 64_000) -> dict[str, Any]:
        chunks, size = [], 0
        while True:
            m = await receive()
            chunks.append(m.get("body", b""))
            size += len(chunks[-1])
            if size > limit or not m.get("more_body"):
                break
        try:
            d = json.loads(b"".join(chunks) or b"{}")
        except ValueError:
            return {}
        return d if isinstance(d, dict) else {}

    @staticmethod
    async def _respond(send, status: int, body: bytes, headers: list[tuple[bytes, bytes]]):
        await send({"type": "http.response.start", "status": status,
                    "headers": [*headers, (b"cache-control", b"no-store"), (b"referrer-policy", b"no-referrer")]})
        await send({"type": "http.response.body", "body": body})

    async def _json(self, send, status: int, data: Any, headers: list[tuple[bytes, bytes]] | None = None):
        await self._respond(send, status, json.dumps(data).encode(), [(b"content-type", b"application/json"), *(headers or [])])
