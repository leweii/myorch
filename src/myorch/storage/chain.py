"""Cumulative follow-up starts, in the worker's events.db but independent of event publication."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass

from myorch.core.chain import DAY, ChainLimits, FollowUpRequest, check
from myorch.storage.events import EventLog


@dataclass(frozen=True)
class Claim:
    generation: int
    state: str
    ticket: str


class ChainQuota:
    def __init__(self, events: EventLog) -> None:
        self.events = events
        with events._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='chain_quota'").fetchone():
                return
            db.execute("""CREATE TABLE chain_quota (
                generation INTEGER PRIMARY KEY AUTOINCREMENT, child TEXT NOT NULL UNIQUE,
                parent TEXT NOT NULL, chain_id TEXT NOT NULL, ticket TEXT NOT NULL,
                data TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('reserved','sending','started')),
                started REAL)""")
            db.execute("CREATE INDEX quota_chain ON chain_quota(chain_id)")
            db.execute("CREATE INDEX quota_ticket ON chain_quota(ticket, started)")
            # One transactional cutover, not a second source of truth on each admission.
            db.execute("""INSERT INTO chain_quota(child,parent,chain_id,ticket,data,state,started)
                SELECT json_extract(data,'$.next_run'),run_id,json_extract(data,'$.chain_id'),
                       coalesce(json_extract(data,'$.ticket'),''),data,'started',at
                FROM events WHERE kind='chain_started' ORDER BY seq
                ON CONFLICT(child) DO NOTHING""")
            db.execute("CREATE TABLE chain_history_import (complete INTEGER PRIMARY KEY)")

    def needs_import(self) -> bool:
        with self.events._db() as db:
            return not db.execute("SELECT 1 FROM chain_history_import").fetchone()

    def finish_import(self) -> None:
        with self.events._db() as db:
            db.execute("INSERT OR IGNORE INTO chain_history_import VALUES (1)")

    def get(self, child: str) -> Claim | None:
        with self.events._db() as db:
            row = db.execute("SELECT generation,state,ticket FROM chain_quota WHERE child=?", (child,)).fetchone()
            return Claim(*row) if row else None

    def pending(self) -> list[tuple[str, Claim]]:
        with self.events._db() as db:
            return [(child, Claim(*row)) for child, *row in db.execute(
                "SELECT child,generation,state,ticket FROM chain_quota WHERE state!='started'")]

    @staticmethod
    def _insert(db: sqlite3.Connection, req: FollowUpRequest, ticket: str, state: str, at: float | None) -> Claim:
        data = dict(chain_id=req.chain_id, next_run=req.run_id, flow=req.flow, ticket=ticket,
                    parent_flow=req.parent_flow, parent_ticket=req.parent_ticket)
        cur = db.execute("""INSERT INTO chain_quota(child,parent,chain_id,ticket,data,state,started)
            VALUES (?,?,?,?,?,?,?)""", (req.run_id, req.parent_run, req.chain_id, ticket, json.dumps(data), state, at))
        assert cur.lastrowid is not None
        return Claim(cur.lastrowid, state, ticket)

    def inherit(self, req: FollowUpRequest, ticket: str, at: float | None) -> None:
        """An old attempt already passed admission. Without a positive result hold its place indefinitely."""
        with self.events._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM chain_quota WHERE child=?", (req.run_id,)).fetchone():
                self._insert(db, req, ticket, "started" if at is not None else "sending", at)
            elif at is not None:
                db.execute("UPDATE chain_quota SET state='started',started=? WHERE child=? AND state!='started'",
                           (at, req.run_id))

    def reserve(self, req: FollowUpRequest, ticket: str, limits: ChainLimits) -> tuple[Claim | None, str, list[str]]:
        with self.events._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT generation,state,ticket,parent,chain_id FROM chain_quota WHERE child=?",
                             (req.run_id,)).fetchone()
            if row:
                if row[3:] != (req.parent_run, req.chain_id) or row[2] != ticket:
                    raise ValueError(f"conflicting follow-up identity: {req.run_id}")
                if row[1] != "started":
                    raise RuntimeError(f"start outcome unknown for {req.run_id}; quota held")
                return Claim(*row[:3]), "", []
            now = time.time()
            rows = db.execute("""SELECT parent,coalesce(started,?),data FROM chain_quota
                WHERE chain_id=? OR (ticket=? AND ?!='' AND (started IS NULL OR started>?))
                ORDER BY generation""", (now, req.chain_id, ticket, ticket, now - DAY))
            reason, chain = check(limits, req, ticket, ((p, at, json.loads(d)) for p, at, d in rows), now)
            if reason:
                return None, reason, chain
            return self._insert(db, req, ticket, "reserved", None), "", chain

    def begin_send(self, claim: Claim) -> None:
        # A released reservation cannot authorize a late RPC, even if the child has been reserved again.
        with self.events._db() as db:
            if not db.execute("UPDATE chain_quota SET state='sending' WHERE generation=? AND state='reserved'",
                              (claim.generation,)).rowcount:
                raise RuntimeError("follow-up reservation no longer available")

    def release(self, claim: Claim) -> None:
        with self.events._db() as db:
            db.execute("DELETE FROM chain_quota WHERE generation=? AND state='reserved'", (claim.generation,))

    def confirm(self, claim: Claim, at: float) -> None:
        with self.events._db() as db:
            db.execute("UPDATE chain_quota SET state='started',started=? WHERE generation=? AND state='sending'",
                       (at, claim.generation))
