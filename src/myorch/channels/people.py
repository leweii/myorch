"""Who may sign in, who is an admin, and which projects each person sees (and approves).

People are kept in myorch-data/auth.db and managed on the console's admin page: an admin invites a
person by their GitHub login and gives them projects (they see the project's runs and start runs).
Who decides a run is who started it: only the initiator answers its questions, approves, rejects,
cancels or re-runs it (the user's rule, 2026-12-02), so the page names no approvers. channels.yaml stays as the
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

ROLES = ("member",)  # a project gives access; deciding a run is its initiator's ("approver": an older record, read as member)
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
        self.managed = managed  # sign-in on: the admin page decides who sees which project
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
        version = self.store._q("PRAGMA data_version")[0][0]  # moves when another process wrote (CLI, a script)
        if version != getattr(self, "_version", None):
            self._cfg, self._version = None, version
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
        """Approvers besides a run's initiator: none on a managed server (who starts a run decides it);
        None without sign-in, where the pack's project.yaml approvers apply."""
        return [] if self.managed else None

    def seed_members(self, packs: dict[str, list[str]]) -> list[str]:
        """Once per project: a project the admin page has not seen yet gives its project.yaml approvers
        (people who exist) access, so turning the page on takes nobody's project away. Remembered, so an
        admin who later takes everyone off a project is not overruled at the next start."""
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
                    self.store._q("INSERT OR IGNORE INTO memberships VALUES (?, ?, 'member')", (person, project))
                    done.append(f"{person}:{project}")
        return done

    # ---- the admin page ---------------------------------------------------------------------------

    def people(self, projects: list[str]) -> list[dict[str, Any]]:
        """Everyone, for the admin page: accounts, where they come from, admin, projects, last seen."""
        db, cfg = self._db_people(), self.config()
        seen = dict(self.store._q("SELECT person, MAX(seen) FROM sessions GROUP BY person"))
        pins = {p: (i, n, bool(a)) for p, i, n, a in self.store._q("SELECT person, id, name, avatar IS NOT NULL FROM github")}
        tokens = dict(self.store._q("SELECT person, COUNT(*) FROM tokens GROUP BY person"))
        out = []
        for person, accounts in sorted(cfg.identities.items()):
            row = db.get(person, {})
            gid, gname, avatar = pins.get(person, (None, "", False))
            out.append({"person": person, "github": accounts.get("github", ""), "slack": accounts.get("slack", ""),
                        "former": accounts.get("former", ""), "github_id": gid, "github_name": gname or "", "avatar": avatar,
                        "display_name": self.store.profile(person).get("display_name", ""), "tokens": tokens.get(person, 0),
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
            if role not in (*ROLES, "approver"):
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
        for project in projects:
            self.store._q("INSERT INTO memberships VALUES (?, ?, 'member')", (person, project))
        self._cfg = None

    _STATE = ("github", "memberships", "tokens", "sessions", "profiles")  # what auth.db keeps per person

    def _clear(self, person: str) -> None:
        """Everything auth.db keeps for a name, so a later person of that name starts clean."""
        for table in self._STATE:
            self.store._q(f"DELETE FROM {table} WHERE person = ?", (person,))
        self.store._q("DELETE FROM people WHERE person = ?", (person,))

    def purge_unknown(self) -> list[str]:
        """At start: names that are no longer people (taken out of channels.yaml, or left over) lose all
        their state, so reusing a name never brings an old person's access back."""
        people = set(self.config().identities)
        names = set()
        for table in (*self._STATE, "people"):
            names |= {p for (p,) in self.store._q(f"SELECT DISTINCT person FROM {table}")}
        gone = sorted(names - people)
        for p in gone:
            self._clear(p)
        # A pin made for a login the person is no longer configured with (channels.yaml edited): the old
        # account must not sign in as them any more.
        for person, login in self.store._q("SELECT person, login FROM github"):
            configured = (self.config().identities.get(person) or {}).get("github", "")
            if configured.lower() != login.lower():
                self.store.drop_github_pin(person)
        stale = sorted(self.env_admins - people)
        if stale and self.managed:
            log.warning("MYORCH_ADMINS names %s, not a person in channels.yaml: no one gets admin through it", ", ".join(stale))
        self._cfg = None
        return gone

    def invite(self, by: str, person: str, github: str, slack: str = "", projects: dict[str, str] | None = None,
               admin: bool = False, known: list[str] = (), github_id: int | None = None) -> str:
        """Add a person; returns their name (by default their GitHub login, lowercased). `github_id`: the
        account's numeric id, looked up when inviting, so only that account signs in as them."""
        github, slack = github.strip(), slack.strip()
        person = (person.strip() or github).lower()
        projects = dict(projects or {})
        if self.exists(person):
            raise PeopleError(f"{person} is already a person here: edit them instead")
        if person in self.env_admins:  # would be an admin no one can remove on the page
            raise PeopleError(f"{person} is listed in MYORCH_ADMINS (deploy/.env): pick another name, or add them to channels.yaml")
        if not github:
            raise PeopleError("A GitHub login is needed: it is how they sign in")
        self._check(person, github, slack, projects, list(known))
        self.check_pin(person, github_id)
        self._clear(person)  # leftovers of an earlier person of this name
        self._write(person, github, slack, admin, projects, by, new=True)
        if github_id:
            self.store.pin_github(person, github, github_id)
        return person

    def check_pin(self, person: str, github_id: int | None) -> None:
        """A GitHub account belongs to one person: refuse an id already tied to someone else."""
        if not github_id:
            return
        owner = self.store.person_of_github_id(github_id)
        if owner and owner != person and self.exists(owner):
            raise PeopleError(f"That GitHub account already signs in as {owner}")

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
        changed = github.lower() != cur.get("github", "").lower()
        self._write(person, github, slack, admin, projects, by, new=False)
        if changed:  # another account: the old one no longer signs in as them (the caller pins the new one)
            self.store.drop_github_pin(person)

    def remove(self, by: str, person: str) -> None:
        if person in self.env_admins:
            raise PeopleError(f"{person} is an admin in deploy/.env (MYORCH_ADMINS); change it there")
        if person == by:
            raise PeopleError("You cannot remove yourself")
        if person in self.file_cfg.identities:
            raise PeopleError(f"{person} is listed in channels.yaml: remove them there (you can take their projects away here)")
        if not self.exists(person):
            raise PeopleError(f"No person {person!r}")
        self._clear(person)  # signed out, tokens gone; a later invite of the name starts clean
        self._cfg = None

    def github_renamed(self, person: str, login: str) -> None:
        """A pinned account signed in under a new login: the page's record follows (channels.yaml people
        get an override until the file is updated)."""
        if (self.config().identities.get(person) or {}).get("github", "").lower() == login.lower():
            return
        db = self._db_people()
        db[person] = {**db.get(person, {"slack": "", "admin": False}), "github": login}
        try:
            self._merge(db)  # the new login must not be another person's name or account
        except ValueError:
            log.warning("people: %s signed in as GitHub %s, which clashes with another person; not recorded", person, login)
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
        if new == old:
            raise PeopleError("The new name is the same")
        # Allowed: the new name is not a person yet, or channels.yaml already lists it in place of the old
        # one (the file edited first). Refused: two people (both exist), or a person made on the page.
        if self.exists(old) and self.exists(new):
            raise PeopleError(f"{old} and {new} are both people: two people cannot be merged")
        if self.exists(new) and new not in self.file_cfg.identities:
            raise PeopleError(f"{new} is already a person on the admin page: two people cannot be merged")
        tables = (*self._STATE, "people")
        if any(self.store._q(f"SELECT 1 FROM {t} WHERE person = ? LIMIT 1", (new,)) for t in tables):
            raise PeopleError(f"Something is already stored for {new}: two people cannot be merged")
        if not any(self.store._q(f"SELECT 1 FROM {t} WHERE person = ? LIMIT 1", (old,)) for t in tables):
            raise PeopleError(f"Nothing is stored for {old}")
        out = {}
        for table, col in (("sessions", "person"), ("tokens", "person"), ("profiles", "person"), ("github", "person"),
                           ("people", "person"), ("memberships", "person"), ("people", "invited_by")):
            n = self.store._q(f"SELECT COUNT(*) FROM {table} WHERE {col} = ?", (old,))[0][0]
            if n:
                out[f"{table}.{col}"] = n
        for key in out:
            table, col = key.split(".")
            self.store._q(f"UPDATE {table} SET {col} = ? WHERE {col} = ?", (new, old))
        self._cfg = None
        return out
