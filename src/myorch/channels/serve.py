"""`myorch serve`: one local process for the channel relay and its platform adapters.

    /channel/...   the relay over HTTP and SSE (channels/http.py), for the web adapter
    /              the console (src/myorch/ui/), the web adapter's page
    Slack          channels/slack.py, when SLACK_BOT_TOKEN and SLACK_APP_TOKEN are set (Socket Mode)

It replaces `myorch ui` and `python -m myorch.channels`. The watchdog (myorch/watchdog.py) runs here, once per
process; the console only shows its alerts. Run one `myorch serve` at a time. Design:
docs/notes/2026-11-02-channel-layer.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import logging
import os
from pathlib import Path

from starlette.applications import Starlette
from starlette.routing import Mount

from myorch.channels.auth import AuthGate, AuthSettings, AuthStore
from myorch.channels.http import allowed_hosts, create_channel_app
from myorch.channels.model import load_config
from myorch.channels.people import Directory
from myorch.channels.relay import Relay
from myorch.channels.slack import SlackAdapter, tokens_from_env
from myorch.watchdog import Watchdog, WatchdogConfig
from myorch.storage.events import EventLog

log = logging.getLogger("myorch.serve")


def create_serve_app(*, client, store, config: Path, kb_root: Path, data_root: Path, port: int) -> Starlette:
    from myorch.ui.app import create_app as create_console_app

    cfg = load_config(config / "channels.yaml")
    settings = AuthSettings.from_env()  # GitHub login when configured (channels/auth.py); raises on half a config
    auth = AuthStore(data_root / "auth.db")
    # People, admins and their projects (channels/people.py). The admin page decides only with sign-in on.
    admins = {a.strip() for a in os.environ.get("MYORCH_ADMINS", "").split(",") if a.strip()}
    directory = Directory(auth, cfg, admins, managed=settings.enabled)
    if settings.enabled:
        if not admins:
            log.warning("MYORCH_ADMINS is empty: nobody can open the admin page")
        gone = directory.purge_unknown()  # names no longer people lose their state (no access comes back with a name)
        if gone:
            log.info("cleared what was stored for %s: no longer people", ", ".join(gone))
        seeded = directory.seed_members(_pack_approvers(kb_root))
        if seeded:
            log.info("projects given to their project.yaml approvers: %s", ", ".join(seeded))
    events = EventLog(data_root / "events.db")
    relay = Relay(client, store, events, config, kb_root, cfg, directory=directory)
    watchdog = Watchdog(relay, store, data_root / "watchdog.json", WatchdogConfig(**cfg.watchdog))
    console = create_console_app(client=client, store=store, config=config, kb_root=kb_root,
                                 data_root=data_root, port=port, relay=relay, watchdog=watchdog, directory=directory)

    slack = None
    tokens = tokens_from_env()
    if tokens:  # the Slack adapter (channels/slack.py), only with both tokens (deploy/secrets/slack.env)
        slack = SlackAdapter(relay, data_root, config, kb_root, bot_token=tokens[0], app_token=tokens[1],
                             console_url=os.environ.get("MYORCH_CONSOLE_URL", settings.public_url or f"http://127.0.0.1:{port}/"),
                             profiles=auth)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        tasks = [asyncio.create_task(watchdog.loop())]
        if slack is not None:
            tasks.append(asyncio.create_task(slack.run()))
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()

    app = Starlette(routes=[Mount("/channel", app=create_channel_app(relay, port)), Mount("/", app=console)],
                    lifespan=lifespan)
    if settings.enabled:
        log.info("GitHub login on: %s", settings.public_url)
    # Always wrapped: without login it only serves /auth/me (profile, notification settings) for the host's user.
    return AuthGate(app, settings=settings, store=auth, directory=directory,
                    default_user=os.environ.get("MYORCH_USER") or getpass.getuser(),
                    allowed_hosts=allowed_hosts(port))  # type: ignore[return-value]


def _pack_approvers(kb_root: Path) -> dict[str, list[str]]:
    """Each project's approvers as its project.yaml lists them (for Directory.seed_members)."""
    from myorch import project as projects

    out = {}
    for name in projects.list_projects(kb_root):
        try:
            out[name] = list(projects.load_project(kb_root, name).approvers)
        except Exception:  # a broken pack: the project list reports it
            continue
    return out
