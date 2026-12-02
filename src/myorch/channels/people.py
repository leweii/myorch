"""Who may sign in, who is an admin, and which projects each person sees (and approves).

People are kept in myorch-data/auth.db and managed on the console's admin page: an admin invites a
person by name and GitHub login and gives them projects, each as member (sees the project's runs,
starts runs, acts on their own) or approver (also decides others' runs). channels.yaml stays as the
bootstrap: the people listed there exist too (their Slack ids as well), and the admin page can give
them projects; only the file removes them. Admins are MYORCH_ADMINS (deploy/.env, so the page cannot
lock everyone out) plus whoever an admin makes one. Admins see every project and the runs without a
project, and alone create projects, register knowledge sources and manage schedules.

Visibility is checked where data leaves the server (ui/app.py, channels/http.py, channels/relay.py),
not only in the page. Without sign-in (one person, channels/auth.py off) everyone is an admin.
Design: docs/notes/2026-12-02-admin-and-projects.md.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from myorch.channels.auth import acting_kind
from myorch.channels.model import ChannelsConfig

log = logging.getLogger(__name__)

ROLES = ("member", "approver")
PERSON = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")  # a GitHub login, lowercased, is a valid name
GITHUB = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
SLACK = re.compile(r"^[UW][A-Z0-9]{5,20}$")


class PeopleError(ValueError):
    """An admin's change that cannot be made (bad name, an account someone else has, ...)."""


class Directory:
    """The people of this myorch: channels.yaml merged with the admin page's (auth.db, via store)."""

    def __init__(self, store, file_cfg: ChannelsConfig, admins: set[str] | None = None, managed: bool = True) -> None:
        self.store, self.file_cfg = store, file_cfg
        self.env_admins = set(admins or ())
        self.managed = managed  # sign-in on: the admin page decides projects and approvers
        self._cfg: ChannelsConfig | None = None
        with store._lock:
            store._db.executescript("""
                CREATE TABLE IF NOT EXISTS people (person TEXT PRIMARY KEY, github TEXT NOT NULL DEFAULT '',
                    slack TEXT NOT NULL DEFAULT '', admin INTEGER NOT NULL DEFAULT 0,
                    invited_by TEXT NOT NULL DEFAULT '', invited_at REAL NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS memberships (person TEXT NOT NULL, project TEXT NOT NULL,
                    role TEXT NOT NULL, PRIMARY KEY (person, project));
                CREATE TABLE IF NOT EXISTS seeded (project TEXT PRIMARY KEY);
            """)
            # origin: "page" (invited here; removed here) or "file" (a channels.yaml person edited here: only
            # what the page overrides is kept, and the row counts only while the file still lists them).
            have = {r[1] for r in store._db.execute("PRAGMA table_info(people)")}
            if "origin" not in have:
                store._db.execute("ALTER TABLE people ADD COLUMN origin TEXT NOT NULL DEFAULT 'page'")

    # ---- who exists ---------------------------------------------------------------------------

    def _db_people(self) -> dict[str, dict[str, Any]]:
        """The page's rows that count: invited people, and edits of people channels.yaml still lists."""
        rows = self.store._q("SELECT person, github, slack, admin, invited_by, invited_at, origin FROM people")
        return {p: {"github": g, "slack": s, "admin": bool(a), "invited_by": b, "invited_at": t, "origin": o}
                for p, g, s, a, b, t, o in rows if o == "page" or p in self.file_cfg.identities}

    def _merge(self, db: dict[str, dict[str, Any]]) -> ChannelsConfig:
        ids = {p: dict(a or {}) for p, a in self.file_cfg.identities.items()}
        for p, row in db.items():
            accounts = ids.setdefault(p, {})
            for k in ("github", "slack"):
                if row[k]:
                    accounts[k] = row[k]
        return ChannelsConfig(identities=ids, watchdog=self.file_cfg.watchdog)  # validates: no shared accounts

    def config(self) -> ChannelsConfig:
        """channels.yaml with the admin page's people: what sign-in, Slack and the relay look people up in.
        A page row that clashes with the file (an account added there later) is left out and logged, so
        one bad row does not stop everyone from signing in."""
        if self._cfg is None:
            db = self._db_people()
            try:
                self._cfg = self._merge(db)
            except ValueError:
                kept: dict[str, dict[str, Any]] = {}
                for person, row in db.items():
                    try:
                        self._merge({**kept, person: row})
                        kept[person] = row
                    except ValueError as e:
                        log.error("people: %s left out, it clashes with channels.yaml or another person: %s", person, e)
                self._cfg = self._merge(kept)
        return self._cfg

    def exists(self, person: str) -> bool:
        return person in self.config().identities

    def is_admin(self, person: str | None) -> bool:
        if not self.managed:
            return True
        if not person:
            return False
        if person in self.env_admins:
            return True
        row = self._db_people().get(person)
        return bool(row and row["admin"])

    def _admin_view(self, person: str | None) -> bool:
        """Sees every project: an admin, but never through a personal token (an agent may hold it)."""
        return self.is_admin(person) and acting_kind() != "token"

    # ---- projects -----------------------------------------------------------------------------

    def memberships(self, person: str) -> dict[str, str]:
        """A person's projects and roles; none for someone who no longer exists (taken out of channels.yaml)."""
        if not self.exists(person):
            return {}
        return {p: r for p, r in self.store._q("SELECT project, role FROM memberships WHERE person = ?", (person,))}

    def visible_projects(self, person: str | None) -> set[str] | None:
        """The projects a person sees; None: all (an admin at a browser, or no sign-in)."""
        if self._admin_view(person):
            return None
        return set(self.memberships(person or ""))

    def visible(self, person: str | None, project: str | None) -> bool:
        """Whether a person sees a project's runs (project None: runs without a project, admins only)."""
        seen = self.visible_projects(person)
        return seen is None or (bool(project) and project in seen)

    def approvers_of(self, project: str) -> list[str] | None:
        """The project's approvers from the admin page; None when the page does not decide (no sign-in):
        the pack's project.yaml approvers apply then."""
        if not self.managed:
            return None
        return sorted(p for (p,) in self.store._q("SELECT person FROM memberships WHERE project = ? AND role = 'approver'", (project,))
                      if self.exists(p))

    def seed_approvers(self, packs: dict[str, list[str]]) -> list[str]:
        """Once per project: a project the admin page has not seen yet takes its project.yaml approvers
        (people who exist) as approvers, so turning the page on changes nobody's rights. Remembered, so
        an admin who later takes everyone off a project is not overruled at the next start."""
        done = []
        for project, approvers in packs.items():
            if self.store._q("SELECT 1 FROM seeded WHERE project = ?", (project,)):
                continue
            self.store._q("INSERT INTO seeded VALUES (?)", (project,))
            if self.store._q("SELECT 1 FROM memberships WHERE project = ? LIMIT 1", (project,)):
                continue
            for a in approvers:
                person = a if self.exists(a) else self.config().person("github", a)
                if self.exists(person):
                    self.store._q("INSERT OR IGNORE INTO memberships VALUES (?, ?, 'approver')", (person, project))
                    done.append(f"{person}:{project}")
        return done

    # ---- the admin page ---------------------------------------------------------------------------

    def people(self, projects: list[str]) -> list[dict[str, Any]]:
        """Everyone, for the admin page: accounts, where they come from, admin, projects, last seen."""
        db, cfg = self._db_people(), self.config()
        seen = dict(self.store._q("SELECT person, MAX(seen) FROM sessions GROUP BY person"))
        out = []
        for person, accounts in sorted(cfg.identities.items()):
            row = db.get(person, {})
            out.append({"person": person, "github": accounts.get("github", ""), "slack": accounts.get("slack", ""),
                        "admin": self.is_admin(person), "env_admin": person in self.env_admins,
                        "in_file": person in self.file_cfg.identities, "on_page": person in db,
                        "invited_by": row.get("invited_by", ""), "invited_at": row.get("invited_at", 0),
                        "last_seen": seen.get(person), "projects": {p: r for p, r in self.memberships(person).items() if p in projects}})
        return out

    def _check(self, person: str, github: str, slack: str, projects: dict[str, str], known: list[str]) -> None:
        if not PERSON.match(person):
            raise PeopleError("Name: lowercase letters, digits, . _ -, starting with a letter (e.g. alice or li.wei)")
        if github and not GITHUB.match(github):
            raise PeopleError(f"{github!r} is not a GitHub login")
        if slack and not SLACK.match(slack):
            raise PeopleError(f"{slack!r} is not a Slack member id (U… from the person's Slack profile)")
        for project, role in projects.items():
            if project not in known:
                raise PeopleError(f"No project {project!r}")
            if role not in ROLES:
                raise PeopleError(f"Role must be one of {', '.join(ROLES)}, not {role!r}")

    def _write(self, person: str, github: str, slack: str, admin: bool, projects: dict[str, str], by: str, new: bool) -> None:
        db = self._db_people()
        in_file = person in self.file_cfg.identities
        if in_file:  # keep only what the page overrides: the file stays the source of the rest
            accounts = self.file_cfg.identities[person] or {}
            github = "" if github == accounts.get("github", "") else github
            slack = "" if slack == accounts.get("slack", "") else slack
        db[person] = {**db.get(person, {"invited_by": by, "invited_at": time.time()}), "github": github, "slack": slack, "admin": admin}
        try:
            self._merge(db)  # the same account for two people, or someone's account as another's name
        except ValueError as e:  # pydantic's ValidationError: the validator's own message
            errors = getattr(e, "errors", None)
            msg = errors()[0]["msg"] if callable(errors) else str(e)
            raise PeopleError(msg.removeprefix("Value error, ")) from e
        origin = "file" if in_file else "page"
        if new:
            self.store._q("INSERT INTO people (person, github, slack, admin, invited_by, invited_at, origin) VALUES (?, ?, ?, ?, ?, ?, ?)",
                          (person, github, slack, int(admin), by, time.time(), origin))
        else:
            self.store._q("INSERT INTO people (person, github, slack, admin, invited_by, invited_at, origin) VALUES (?, ?, ?, ?, ?, ?, ?) "
                          "ON CONFLICT(person) DO UPDATE SET github = excluded.github, slack = excluded.slack, admin = excluded.admin, "
                          "origin = excluded.origin", (person, github, slack, int(admin), "" if in_file else by, 0 if in_file else time.time(), origin))
        self.store._q("DELETE FROM memberships WHERE person = ?", (person,))
        for project, role in projects.items():
            self.store._q("INSERT INTO memberships VALUES (?, ?, ?)", (person, project, role))
        self._cfg = None

    def invite(self, by: str, person: str, github: str, slack: str = "", projects: dict[str, str] | None = None,
               admin: bool = False, known: list[str] = (), github_id: int | None = None) -> str:
        """Add a person; returns their name (by default their GitHub login, lowercased). `github_id`: the
        account's numeric id, looked up when inviting, so only that account signs in as them."""
        github, slack = github.strip(), slack.strip()
        person = (person.strip() or github).lower()
        projects = dict(projects or {})
        if self.exists(person):
            raise PeopleError(f"{person} is already a person here: edit them instead")
        if not github:
            raise PeopleError("A GitHub login is needed: it is how they sign in")
        self._check(person, github, slack, projects, list(known))
        self._write(person, github, slack, admin, projects, by, new=True)
        if github_id:
            self.store.pin_github(person, github, github_id)
        return person

    def update(self, by: str, person: str, github: str | None = None, slack: str | None = None,
               projects: dict[str, str] | None = None, admin: bool | None = None, known: list[str] = ()) -> None:
        if not self.exists(person):
            raise PeopleError(f"No person {person!r}")
        cur = self.config().identities.get(person, {})
        db = self._db_people().get(person, {})
        github = cur.get("github", "") if github is None else github.strip()
        slack = cur.get("slack", "") if slack is None else slack.strip()
        projects = self.memberships(person) if projects is None else dict(projects)
        if person in self.env_admins:
            if admin is False:
                raise PeopleError(f"{person} is an admin in deploy/.env (MYORCH_ADMINS); change it there")
            admin = db.get("admin", False)  # .env makes them admin; nothing of it is saved here
        admin = db.get("admin", False) if admin is None else admin
        if person == by and not admin and by not in self.env_admins:
            raise PeopleError("You cannot take away your own admin rights")
        if not github and person not in self.file_cfg.identities:
            raise PeopleError("A GitHub login is needed: it is how they sign in")
        self._check(person, github, slack, projects, list(known))
        self._write(person, github, slack, admin, projects, by, new=False)

    def remove(self, by: str, person: str) -> None:
        if person in self.env_admins:
            raise PeopleError(f"{person} is an admin in deploy/.env (MYORCH_ADMINS); change it there")
        if person == by:
            raise PeopleError("You cannot remove yourself")
        if person in self.file_cfg.identities:
            raise PeopleError(f"{person} is listed in channels.yaml: remove them there (you can take their projects away here)")
        if not self.exists(person):
            raise PeopleError(f"No person {person!r}")
        for table in ("people", "memberships", "github", "profiles"):  # a later invite of the name starts clean
            self.store._q(f"DELETE FROM {table} WHERE person = ?", (person,))
        self.store.end_sessions_of(person)
        self._cfg = None

    def github_renamed(self, person: str, login: str) -> None:
        """A pinned account signed in under a new login: the page's record follows (channels.yaml people
        get an override until the file is updated)."""
        if (self.config().identities.get(person) or {}).get("github", "").lower() == login.lower():
            return
        origin = "file" if person in self.file_cfg.identities else "page"
        self.store._q("INSERT INTO people (person, github, origin) VALUES (?, ?, ?) "
                      "ON CONFLICT(person) DO UPDATE SET github = excluded.github", (person, login, origin))
        self._cfg = None
        log.info("people: %s signed in as GitHub %s (renamed); recorded", person, login)

    def rename(self, old: str, new: str) -> dict[str, int]:
        """Rename a person everywhere the store keeps them (sessions, tokens, profile, GitHub pin, the page's
        row and roles). channels.yaml, MYORCH_ADMINS and MYORCH_USER are edited by hand; runs keep the
        old name in their records, and `former: <old>` in channels.yaml makes it resolve to the new one."""
        if not PERSON.match(new):
            raise PeopleError(f"{new!r} is not a valid name")
        out = {}
        for table, col in (("sessions", "person"), ("tokens", "person"), ("profiles", "person"), ("github", "person"),
                           ("people", "person"), ("memberships", "person"), ("people", "invited_by")):
            n = self.store._q(f"SELECT COUNT(*) FROM {table} WHERE {col} = ?", (old,))[0][0]
            if n:
                if col == "person" and self.store._q(f"SELECT 1 FROM {table} WHERE person = ? LIMIT 1", (new,)) and table != "sessions" and table != "tokens":
                    raise PeopleError(f"{new} already has rows in {table}; nothing renamed")
                out[f"{table}.{col}"] = n
        for key in out:
            table, col = key.split(".")
            self.store._q(f"UPDATE {table} SET {col} = ? WHERE {col} = ?", (new, old))
        self._cfg = None
        return out
