"""Operations shared by the MCP tools and the command line."""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Awaitable, Callable

from . import adapters
from .engine import DEFAULTS, Engine, build_result, write_transcript
from .prompts import render_board
from .store import ACTIVE, Store

CONVENER = "convener"
HEADLESS = {"claude": "claude", "gpt": "codex", "gemini": "agy"}  # seat name -> adapter


class RoundtableError(Exception):
    pass


class Service:
    def __init__(self, store: Store | None = None) -> None:
        self.store = store or Store()
        self.engine = Engine(self.store)

    # ---- opening -----------------------------------------------------------------------------------------
    def open(self, topic: str, goal: str, rules: str = "", evidence: list[Any] | None = None,
             workdir: str | None = None, read_dirs: list[str] | None = None, claude_seat: str = "headless",
             models: dict[str, str] | None = None, efforts: dict[str, str] | None = None,
             **limits: Any) -> dict[str, Any]:
        if not topic.strip() or not goal.strip():
            raise RoundtableError("topic and goal are both required")
        if claude_seat not in ("headless", "host", "none"):
            raise RoundtableError("claude_seat must be 'headless', 'host' or 'none'")
        if workdir and not os.path.isdir(workdir):
            raise RoundtableError(f"workdir does not exist: {workdir}")
        models, efforts = models or {}, efforts or {}
        unknown = (set(models) | set(efforts)) - set(HEADLESS)
        if unknown:
            raise RoundtableError(f"unknown seat(s) {sorted(unknown)}; seats are {sorted(HEADLESS)}")
        seats = []
        for name, adapter in HEADLESS.items():
            if name == "claude" and claude_seat != "headless":
                if claude_seat == "host":
                    seats.append({"name": "claude", "adapter": "host"})
                continue
            if not adapters.find_executable(adapter):
                raise RoundtableError(f"the {adapter} CLI was not found (seat {name!r}); see `roundtable doctor`")
            seats.append({"name": name, "adapter": adapter,
                          "model": models.get(name) or adapters.DEFAULT_MODELS[adapter],
                          "effort": efforts.get(name)})
        bad = set(limits) - set(DEFAULTS)
        if bad:
            raise RoundtableError(f"unknown option(s) {sorted(bad)}")
        config = {k: v for k, v in limits.items() if v is not None}
        config["read_dirs"] = [d for d in (read_dirs or []) if d]
        did = self.store.create_discussion(topic.strip(), goal.strip(), rules.strip(), workdir, config, seats)
        for item in evidence or []:
            ref, desc = (item, "") if isinstance(item, str) else (item.get("ref", ""), item.get("description", ""))
            if str(ref).strip():
                self.store.append(did, CONVENER, "evidence", str(desc).strip(), {"ref": str(ref).strip()})
        self.engine.start(did)
        return {"discussion_id": did, "seats": seats, "transcript": str(write_transcript(self.store, did)),
                "limits": {**DEFAULTS, **config}}

    # ---- acting in the room ------------------------------------------------------------------------------
    def _active(self, did: str) -> dict[str, Any]:
        disc = self.store.discussion(did)
        if disc["status"] != ACTIVE:
            raise RoundtableError(f"discussion {did} is {disc['status']}; it no longer accepts posts")
        return disc

    def _host(self, did: str) -> str | None:
        return next((s.name for s in self.store.seats(did) if s.adapter == "host"), None)

    def post(self, did: str, content: str) -> dict[str, Any]:
        self._active(did)
        if not content.strip():
            raise RoundtableError("empty message")
        e = self.store.append(did, self._host(did) or CONVENER, "message", content.strip())
        return {"seq": e.seq, "posted_as": e.author}

    def add_evidence(self, did: str, ref: str, description: str) -> dict[str, Any]:
        self._active(did)
        if not ref.strip():
            raise RoundtableError("ref is required (a path or URL)")
        e = self.store.append(did, self._host(did) or CONVENER, "evidence", description.strip(), {"ref": ref.strip()})
        return {"seq": e.seq, "evidence_id": f"E{e.meta['n']}"}

    def propose(self, did: str, text: str) -> dict[str, Any]:
        self._active(did)
        host = self._host(did)
        if not host:
            raise RoundtableError("only seated participants propose; open with claude_seat='host' to hold a seat, "
                                  "or post a message asking a participant to propose")
        e = self.store.append(did, host, "proposal", text.strip())
        return {"seq": e.seq, "proposal": e.meta["n"]}

    def vote(self, did: str, proposal: int, stance: str, rationale: str) -> dict[str, Any]:
        self._active(did)
        host = self._host(did)
        if not host:
            raise RoundtableError("only seated participants vote; open with claude_seat='host' to hold a seat")
        if stance not in ("agree", "disagree"):
            raise RoundtableError("stance must be 'agree' or 'disagree'")
        open_now = {p.n for p in self.store.board(did).proposals if p.open}
        if proposal not in open_now:
            raise RoundtableError(f"P{proposal} is not an open proposal (open: {sorted(open_now)})")
        e = self.store.append(did, host, "vote", rationale.strip(), {"proposal": proposal, "stance": stance})
        return {"seq": e.seq}

    def withdraw(self, did: str, reason: str = "") -> dict[str, Any]:
        self._active(did)
        host = self._host(did)
        mine = [p.n for p in self.store.board(did).proposals if p.open and p.author == host] if host else []
        if not mine:
            raise RoundtableError("you have no open proposal to withdraw")
        e = self.store.append(did, host, "withdraw", reason.strip(), {"proposal": mine[-1]})
        return {"seq": e.seq, "withdrawn": mine[-1]}

    # ---- reading -----------------------------------------------------------------------------------------
    def snapshot(self, did: str, after_seq: int = 0) -> dict[str, Any]:
        disc = self.store.discussion(did)
        seats = self.store.seats(did)
        events = self.store.events(did, after_seq)
        out: dict[str, Any] = {
            "discussion_id": did, "status": disc["status"],
            "events": [e.brief() for e in events],
            "next_seq": events[-1].seq if events else after_seq,
            "board": render_board(self.store.board(did), seats),
            "seats": [{"name": s.name, "state": s.state if s.adapter != "host" else "host", "turns": s.turns}
                      for s in seats],
        }
        if disc["status"] == ACTIVE and not self.engine.is_running(did):
            out["warning"] = ("no engine is driving this discussion in this process "
                              "(it was opened elsewhere or the server restarted); call resume_discussion")
        if disc["result"]:
            out["result"] = disc["result"]
        return out

    async def wait(self, did: str, after_seq: int = 0, timeout_s: float = 300, until_concluded: bool = False,
                   progress: Callable[[float, str], Awaitable[None]] | None = None) -> dict[str, Any]:
        """Long-poll: return when there is something after ``after_seq`` (or, with ``until_concluded``, only
        when the discussion has ended), or at the timeout."""
        t0, last_report = time.time(), time.time()
        while True:
            disc = self.store.discussion(did)
            done = disc["status"] != ACTIVE
            if done or (not until_concluded and self.store.last_seq(did) > after_seq):
                break
            if time.time() - t0 >= timeout_s:
                break
            if progress and time.time() - last_report >= 30:
                last_report = time.time()
                seats = ", ".join(f"{s.name}:{s.state}/{s.turns}" for s in self.store.seats(did))
                await progress(time.time() - t0, f"{did} active, {self.store.last_seq(did)} events ({seats})")
            await asyncio.sleep(0.5)
        snap = self.snapshot(did, after_seq)
        snap["timed_out"] = snap["status"] == ACTIVE and (until_concluded or not snap["events"])
        return snap

    # ---- lifecycle ---------------------------------------------------------------------------------------
    def stop(self, did: str, reason: str = "") -> dict[str, Any]:
        self._active(did)
        return self.engine.stop(did, reason or "stopped by the convener")

    def resume(self, did: str) -> dict[str, Any]:
        self._active(did)
        self.engine.start(did)
        return {"discussion_id": did, "engine": "running"}

    def result(self, did: str) -> dict[str, Any]:
        disc = self.store.discussion(did)
        if disc["result"]:
            return disc["result"]
        interim = build_result(self.store, did, ACTIVE, "still in progress", None)
        return interim
