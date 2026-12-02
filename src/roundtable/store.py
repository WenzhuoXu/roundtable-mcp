"""SQLite mailbox: one append-only event log per discussion, a per-seat read cursor, and an immutable charter.

The room model follows chatnut (shared room, monotonically numbered messages, per-reader cursors, long-poll
reads). Two things are enforced by the database itself rather than by convention:

* the charter (topic, goal, rules) cannot be updated once the discussion row exists;
* events cannot be updated or deleted, so evidence, proposals and votes are an append-only record.

Evidence, proposals and votes are not separate tables: they are events with a ``kind``, and the current state
(``board``) is a fold over the log.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HOME = Path(os.environ.get("ROUNDTABLE_HOME") or (Path.home() / ".roundtable"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS discussions(
  id TEXT PRIMARY KEY,
  topic TEXT NOT NULL, goal TEXT NOT NULL, rules TEXT NOT NULL,
  workdir TEXT, config TEXT NOT NULL,
  status TEXT NOT NULL, created_at REAL NOT NULL, concluded_at REAL, result TEXT);
CREATE TABLE IF NOT EXISTS seats(
  discussion_id TEXT NOT NULL, name TEXT NOT NULL, adapter TEXT NOT NULL, model TEXT, effort TEXT,
  state TEXT NOT NULL DEFAULT 'idle', cursor INTEGER NOT NULL DEFAULT 0, turns INTEGER NOT NULL DEFAULT 0,
  failures INTEGER NOT NULL DEFAULT 0, session_ref TEXT,
  PRIMARY KEY(discussion_id, name));
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  discussion_id TEXT NOT NULL, ts REAL NOT NULL, author TEXT NOT NULL, kind TEXT NOT NULL,
  body TEXT NOT NULL, meta TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS events_by_discussion ON events(discussion_id, seq);
CREATE TRIGGER IF NOT EXISTS charter_is_immutable BEFORE UPDATE OF topic, goal, rules ON discussions
  BEGIN SELECT RAISE(ABORT, 'the charter (topic, goal, rules) is fixed for the whole discussion'); END;
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'the event log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'the event log is append-only'); END;
"""

# kinds: message | evidence | proposal | vote | withdraw | system
ACTIVE = "active"
FINAL_STATUSES = ("consensus", "partial_consensus", "unresolved", "stopped", "failed")


@dataclass
class Event:
    seq: int
    discussion_id: str
    ts: float
    author: str
    kind: str
    body: str
    meta: dict[str, Any] = field(default_factory=dict)

    def brief(self) -> dict[str, Any]:
        d: dict[str, Any] = {"seq": self.seq, "author": self.author, "kind": self.kind, "text": self.body}
        for k in ("n", "ref", "proposal", "stance"):
            if k in self.meta:
                d[k] = self.meta[k]
        return d


@dataclass
class Seat:
    name: str
    adapter: str
    model: str | None
    effort: str | None
    state: str
    cursor: int
    turns: int
    failures: int
    session_ref: str | None


@dataclass
class Proposal:
    n: int
    author: str
    text: str
    seq: int
    superseded: bool = False   # its author posted a newer proposal
    withdrawn: bool = False    # its author took it back
    yielded: bool = False      # its author voted agree on a later open proposal (written with this one in view)

    @property
    def open(self) -> bool:
        return not (self.superseded or self.withdrawn or self.yielded)

    @property
    def state(self) -> str:
        return ("withdrawn" if self.withdrawn else "superseded" if self.superseded
                else "yielded" if self.yielded else "open")
    votes: dict[str, tuple[str, str, int]] = field(default_factory=dict)  # seat -> (stance, rationale, seq)


@dataclass
class Board:
    evidence: list[dict[str, Any]]
    proposals: list[Proposal]
    messages_by: dict[str, int]
    last_message: dict[str, int] = field(default_factory=dict)   # seat -> seq of its latest message
    challenge: tuple[int, int] | None = None                     # (proposal number, seq of the challenge call)


class Store:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else HOME / "roundtable.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript(SCHEMA)

    # ---- discussions -------------------------------------------------------------------------------------
    def create_discussion(self, topic: str, goal: str, rules: str, workdir: str | None,
                          config: dict[str, Any], seats: list[dict[str, Any]]) -> str:
        did = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                "INSERT INTO discussions(id,topic,goal,rules,workdir,config,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (did, topic, goal, rules, workdir, json.dumps(config), ACTIVE, time.time()))
            for s in seats:
                self._conn.execute(
                    "INSERT INTO seats(discussion_id,name,adapter,model,effort) VALUES(?,?,?,?,?)",
                    (did, s["name"], s["adapter"], s.get("model"), s.get("effort")))
            self._conn.execute("COMMIT")
        return did

    def discussion(self, did: str) -> dict[str, Any]:
        row = self._conn.execute("SELECT * FROM discussions WHERE id=?", (did,)).fetchone()
        if row is None:
            raise KeyError(f"no discussion {did!r}")
        d = dict(row)
        d["config"] = json.loads(d["config"])
        d["result"] = json.loads(d["result"]) if d["result"] else None
        return d

    def list_discussions(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id,topic,status,created_at,concluded_at FROM discussions ORDER BY created_at DESC LIMIT ?",
            (limit,)).fetchall()
        return [dict(r) for r in rows]

    def conclude(self, did: str, status: str, result: dict[str, Any]) -> bool:
        """Set the final status once. Returns False when the discussion was already concluded."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE discussions SET status=?, concluded_at=?, result=? WHERE id=? AND status=?",
                (status, time.time(), json.dumps(result, ensure_ascii=False), did, ACTIVE))
            return cur.rowcount == 1

    # ---- seats -------------------------------------------------------------------------------------------
    def seats(self, did: str) -> list[Seat]:
        rows = self._conn.execute(
            "SELECT name,adapter,model,effort,state,cursor,turns,failures,session_ref FROM seats "
            "WHERE discussion_id=? ORDER BY rowid", (did,)).fetchall()
        return [Seat(**dict(r)) for r in rows]

    def update_seat(self, did: str, name: str, **fields: Any) -> None:
        allowed = {"state", "cursor", "turns", "failures", "session_ref"}
        assert set(fields) <= allowed, fields
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            self._conn.execute(f"UPDATE seats SET {sets} WHERE discussion_id=? AND name=?",
                               (*fields.values(), did, name))

    # ---- events ------------------------------------------------------------------------------------------
    def append(self, did: str, author: str, kind: str, body: str, meta: dict[str, Any] | None = None) -> Event:
        meta = dict(meta or {})
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if kind in ("evidence", "proposal"):
                    n = self._conn.execute(
                        "SELECT COUNT(*) FROM events WHERE discussion_id=? AND kind=?", (did, kind)).fetchone()[0]
                    meta["n"] = n + 1
                ts = time.time()
                cur = self._conn.execute(
                    "INSERT INTO events(discussion_id,ts,author,kind,body,meta) VALUES(?,?,?,?,?,?)",
                    (did, ts, author, kind, body, json.dumps(meta, ensure_ascii=False)))
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
        return Event(cur.lastrowid, did, ts, author, kind, body, meta)

    def events(self, did: str, after_seq: int = 0, upto_seq: int | None = None) -> list[Event]:
        q = "SELECT seq,discussion_id,ts,author,kind,body,meta FROM events WHERE discussion_id=? AND seq>?"
        args: list[Any] = [did, after_seq]
        if upto_seq is not None:
            q += " AND seq<=?"
            args.append(upto_seq)
        rows = self._conn.execute(q + " ORDER BY seq", args).fetchall()
        return [Event(r["seq"], r["discussion_id"], r["ts"], r["author"], r["kind"], r["body"],
                      json.loads(r["meta"])) for r in rows]

    def last_seq(self, did: str) -> int:
        row = self._conn.execute("SELECT MAX(seq) FROM events WHERE discussion_id=?", (did,)).fetchone()
        return row[0] or 0

    # ---- derived state -----------------------------------------------------------------------------------
    def board(self, did: str, upto_seq: int | None = None) -> Board:
        evidence: list[dict[str, Any]] = []
        proposals: dict[int, Proposal] = {}
        messages_by: dict[str, int] = {}
        last_message: dict[str, int] = {}
        challenge: tuple[int, int] | None = None
        for e in self.events(did, 0, upto_seq):
            if e.kind == "evidence":
                evidence.append({"id": f"E{e.meta['n']}", "ref": e.meta.get("ref", ""), "description": e.body,
                                 "added_by": e.author, "seq": e.seq})
            elif e.kind == "proposal":
                for p in proposals.values():  # a new proposal replaces the same author's earlier ones
                    if p.author == e.author:
                        p.superseded = True
                proposals[e.meta["n"]] = Proposal(e.meta["n"], e.author, e.body, e.seq)
            elif e.kind == "withdraw":
                p = proposals.get(e.meta.get("proposal"))
                if p is not None and p.author == e.author:
                    p.withdrawn = True
            elif e.kind == "vote":
                p = proposals.get(e.meta.get("proposal"))
                if p is not None:
                    p.votes[e.author] = (e.meta.get("stance", ""), e.body, e.seq)
            elif e.kind == "message":
                messages_by[e.author] = messages_by.get(e.author, 0) + 1
                last_message[e.author] = e.seq
            elif e.kind == "system" and "challenge" in e.meta:
                challenge = (e.meta["challenge"], e.seq)
        ordered = sorted(proposals.values(), key=lambda p: p.n)
        for p in reversed(ordered):  # newest first, so a later proposal's own state is settled before it is used
            p.yielded = any(q.n > p.n and q.open and q.votes.get(p.author, ("", "", 0))[0] == "agree" for q in ordered)
        return Board(evidence, ordered, messages_by, last_message, challenge)
