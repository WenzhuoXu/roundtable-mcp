"""The room's scheduler: wake a seat when it has unread mail, post what it returns, stop on consensus.

Not round-robin. Every headless seat runs concurrently and is re-activated whenever something it has not read
arrives (a message, new evidence, a proposal, a dissenting vote, a nudge from the room), so the opening
statements are written independently and later turns interleave like a group chat.

Consensus rules (from argue's claim/vote lifecycle and ai-counsel's structured votes):

* a proposal is adopted when every seat still in the room agrees with it (its author agrees implicitly) and every
  such seat has posted at least one message;
* a seat whose CLI fails twice in a row leaves the room; agreement among the rest is ``partial_consensus``;
* when the room goes quiet without an adopted proposal it is nudged twice (vote or revise; then final positions)
  and otherwise ends ``unresolved`` with the open proposals and votes as the record of where it stood.
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from . import adapters
from .prompts import build_prompt, render_event
from .store import ACTIVE, HOME, Board, Event, Proposal, Seat, Store

log = logging.getLogger("roundtable.engine")

DEFAULTS: dict[str, Any] = {
    "max_minutes": 60,        # wall-clock limit for the whole discussion
    "max_turns": 8,           # activations per seat
    "turn_timeout_s": 1200,   # one activation
    "web": True,              # seats may search the web
    "resume": True,           # keep each CLI's own session between turns
    "reconcile": True,        # show a seat what was posted during its turn before its reply goes up
    "challenge": True,        # before adoption, every seat must attack the unanimous proposal and vote afresh
    "read_dirs": [],          # extra directories the seats may read
    "host_patience_s": 900,   # with a host seat: how long a quiet room waits for it before nudging
}
MAX_FAILURES = 2
SETTLE_S = 3.0
NUDGES = (
    "The room has gone quiet without an adopted proposal. Each participant: vote on every open proposal, or post a "
    "revised proposal that merges the objections raised so far. If there is no proposal yet, whoever is closest to a "
    "complete answer should propose one now.",
    "Final call. Vote on every open proposal. If you still disagree, state in one message the exact point of "
    "disagreement and what evidence would settle it. The discussion closes after this round.",
)


CHALLENGE = (
    "P{n} has every vote. Before it is adopted, each participant attacks it once, in one message: (1) the strongest "
    "reason this resolution is wrong or will fail. Look in the evidence and the charter for an earlier attempt of the "
    "same kind and what came of it, and for any number or record that contradicts the resolution. (2) The best "
    "alternative that was dropped early or never discussed, and the concrete reason P{n} beats it, or does not. "
    "(3) Anything the goal asks for that P{n} does not deliver. Do the checking this needs; do not answer from what "
    "the room has already said. Then vote on P{n} again: earlier votes no longer count. Agree only if it survives "
    "your own attack; otherwise disagree with the exact amendment, or post a revised proposal."
)


def discussion_dir(did: str) -> Path:
    d = HOME / "discussions" / did
    d.mkdir(parents=True, exist_ok=True)
    return d


def wakes(e: Event) -> bool:
    if e.kind in ("message", "evidence", "proposal"):
        return True
    if e.kind == "vote":
        return e.meta.get("stance") == "disagree"
    return bool(e.meta.get("wake"))


def stance_of(p: Proposal, seat: str) -> str | None:
    if seat in p.votes:
        return p.votes[seat][0]
    return "agree" if seat == p.author else None


def unanimous(board: Board, seats: list[Seat]) -> Proposal | None:
    """The newest open proposal every seat still in the room agrees with (each of them having spoken)."""
    voters = [s.name for s in seats if s.state != "dropped"]
    if len(voters) < 2 or any(board.messages_by.get(v, 0) == 0 for v in voters):
        return None
    for p in reversed(board.proposals):
        if p.open and all(stance_of(p, v) == "agree" for v in voters):
            return p
    return None


def unconsidered(board: Board, seats: list[Seat], winner: Proposal) -> dict[int, list[str]]:
    """Other open proposals that some seat has not voted on: {proposal number: seats still to vote}."""
    voters = [s.name for s in seats if s.state != "dropped"]
    out = {}
    for q in board.proposals:
        if q.open and q.n != winner.n:
            missing = [v for v in voters if stance_of(q, v) is None]
            if missing:
                out[q.n] = missing
    return out


def challenge_owed(board: Board, seats: list[Seat], p: Proposal) -> list[str]:
    """Seats that have not answered the challenge call on ``p``: an attack message and a fresh vote, both after
    the call (the author's agreement stays implicit, but it owes the attack too)."""
    if board.challenge is None or board.challenge[0] != p.n:
        return []
    call = board.challenge[1]
    owed = []
    for v in (s.name for s in seats if s.state != "dropped"):
        spoke = board.last_message.get(v, 0) > call
        voted = v == p.author or (v in p.votes and p.votes[v][2] > call)
        if not (spoke and voted):
            owed.append(v)
    return owed


def find_adopted(board: Board, seats: list[Seat]) -> Proposal | None:
    """A proposal is adopted when it has every vote and no rival proposal is still waiting to be considered."""
    p = unanimous(board, seats)
    return p if p is not None and not unconsidered(board, seats, p) else None


def write_transcript(store: Store, did: str) -> Path:
    disc = store.discussion(did)
    path = discussion_dir(did) / "transcript.md"
    lines = [f"# Roundtable {did}", "", f"**Status:** {disc['status']}", "", "## Charter", "",
             f"**Topic.** {disc['topic']}", "", f"**Goal.** {disc['goal']}", "", f"**Rules.** {disc['rules']}", "",
             "## Transcript", ""]
    for e in store.events(did):
        stamp = time.strftime("%H:%M:%S", time.localtime(e.ts))
        lines += [f"<!-- {stamp} -->", render_event(e), ""]
    if disc["result"]:
        lines += ["## Result", "", f"**{disc['result']['status']}** ({disc['result'].get('reason', '')})", "",
                  disc["result"].get("resolution") or "(no adopted resolution)", ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    if disc["result"] and disc["result"].get("resolution"):
        r = disc["result"]
        (path.parent / "resolution.md").write_text(
            f"# Adopted resolution ({r['adopted_proposal']}, proposed by {r['proposed_by']})\n\n{r['resolution']}\n\n"
            "## Votes\n\n" + "\n".join(f"- **{v['seat']}** {v['stance']}: {v['rationale']}" for v in r["votes"])
            + "\n", encoding="utf-8")
    return path


def build_result(store: Store, did: str, status: str, reason: str, adopted: Proposal | None) -> dict[str, Any]:
    disc, seats, board = store.discussion(did), store.seats(did), store.board(did)
    voters = [s.name for s in seats if s.state != "dropped"]

    def votes_of(p: Proposal) -> list[dict[str, Any]]:
        out = []
        for v in voters:
            st = stance_of(p, v)
            out.append({"seat": v, "stance": st or "not voted",
                        "rationale": p.votes[v][1] if v in p.votes else ("author" if v == p.author else "")})
        return out

    result: dict[str, Any] = {
        "discussion_id": did, "status": status, "reason": reason,
        "resolution": adopted.text if adopted else None,
        "adopted_proposal": f"P{adopted.n}" if adopted else None,
        "proposed_by": adopted.author if adopted else None,
        "votes": votes_of(adopted) if adopted else [],
        "evidence": [{k: ev[k] for k in ("id", "ref", "description", "added_by")} for ev in board.evidence],
        "seats": [{"name": s.name, "adapter": s.adapter, "model": s.model, "turns": s.turns, "state": s.state}
                  for s in seats],
        "minutes": round((time.time() - disc["created_at"]) / 60, 1),
        "events": len(store.events(did)),
        "transcript": str(discussion_dir(did) / "transcript.md"),
    }
    result["other_proposals"] = [
        {"id": f"P{p.n}", "author": p.author,
         "state": p.state,
         "votes": {v: stance_of(p, v) or "not voted" for v in voters}}
        for p in board.proposals if adopted is None or p.n != adopted.n]
    if not adopted:
        open_props = [p for p in board.proposals if p.open]
        result["open_proposals"] = [{"id": f"P{p.n}", "author": p.author, "text": p.text, "votes": votes_of(p)}
                                    for p in open_props]
        if open_props:
            lead = max(open_props, key=lambda p: (sum(stance_of(p, v) == "agree" for v in voters), p.n))
            result["leading_proposal"] = f"P{lead.n}"
    return result


class Engine:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.tasks: dict[str, asyncio.Task] = {}

    def start(self, did: str) -> None:
        if did in self.tasks and not self.tasks[did].done():
            return
        for s in self.store.seats(did):  # a previous engine may have died mid-turn
            if s.state == "running":
                self.store.update_seat(did, s.name, state="idle")
        self.tasks[did] = asyncio.create_task(self._run(did), name=f"roundtable-{did}")

    def is_running(self, did: str) -> bool:
        return did in self.tasks and not self.tasks[did].done()

    def stop(self, did: str, reason: str) -> dict[str, Any]:
        result = build_result(self.store, did, "stopped", reason, None)
        self.store.conclude(did, "stopped", result)
        adapters.kill_all(did)
        write_transcript(self.store, did)
        return self.store.discussion(did)["result"]

    # ---- main loop ---------------------------------------------------------------------------------------
    async def _run(self, did: str) -> None:
        try:
            await self._loop(did)
        except Exception as e:  # the loop must never die silently
            log.exception("discussion %s failed", did)
            self.store.append(did, "room", "system", f"Engine error: {e!r}")
            self.store.conclude(did, "failed", build_result(self.store, did, "failed", repr(e), None))
        finally:
            adapters.kill_all(did)
            write_transcript(self.store, did)

    async def _loop(self, did: str) -> None:
        store = self.store
        cfg = {**DEFAULTS, **store.discussion(did)["config"]}
        running: dict[str, asyncio.Task] = {}
        nudges = sum(1 for e in store.events(did) if e.meta.get("nudge"))
        held: set[tuple[int, tuple[int, ...]]] = set()
        written = -1
        while True:
            disc = store.discussion(did)
            if disc["status"] != ACTIVE:
                return
            seats, board, last = store.seats(did), store.board(did), store.last_seq(did)
            if last != written:
                write_transcript(store, did)
                written = last

            leader = unanimous(board, seats)
            waiting = unconsidered(board, seats, leader) if leader is not None else {}
            owed = challenge_owed(board, seats, leader) if leader is not None and cfg["challenge"] else []
            if leader is not None and not waiting:
                if cfg["challenge"] and board.challenge is None:
                    # First time anything could be adopted: call the challenge round instead (once per discussion).
                    store.append(did, "room", "system", CHALLENGE.format(n=leader.n),
                                 {"wake": True, "challenge": leader.n})
                elif not owed:
                    self._adopt(did, leader, seats, "all participants agreed")
                    return
            if leader is not None and waiting and (leader.n, tuple(sorted(waiting))) not in held:
                # Every seat agrees with one text, but another open proposal has not been looked at by everyone.
                held.add((leader.n, tuple(sorted(waiting))))
                authors = {q.n: q.author for q in board.proposals}
                todo = "; ".join(f"P{n} (by {authors[n]}) still needs a vote from {', '.join(who)}"
                                 for n, who in sorted(waiting.items()))
                store.append(did, "room", "system",
                             f"P{leader.n} has every vote, but it is not adopted yet: {todo}. Read it against "
                             f"P{leader.n}. If it has something P{leader.n} lacks that is worth keeping, do not just vote "
                             f"it down: post one merged proposal that keeps the strengths of both and says what came "
                             f"from each. If it adds nothing, vote disagree and say why; or its author may withdraw "
                             f"it.", {"wake": True})
            if time.time() - disc["created_at"] > cfg["max_minutes"] * 60:
                if leader is not None:
                    self._adopt(did, leader, seats, "all participants agreed; time limit reached", waiting, owed)
                    return
                store.append(did, "room", "system", "Time limit reached without an adopted proposal.")
                store.conclude(did, "unresolved", build_result(store, did, "unresolved", "time limit", None))
                return

            for name, task in list(running.items()):
                if task.done():
                    running.pop(name)
                    if task.exception():
                        log.error("seat %s crashed: %r", name, task.exception())

            events = store.events(did)
            auto = [s for s in seats if s.adapter != "host" and s.state != "dropped"]
            if len([s for s in seats if s.state != "dropped"]) < 2:
                store.conclude(did, "failed", build_result(store, did, "failed", "fewer than two seats left", None))
                return
            # Opening statements first: nobody gets a second turn until every seat has spoken once, so a slow
            # seat cannot be presented with a settled room. Then wait for the log to settle for a moment so that
            # posts landing together are read together.
            opening_done = all(s.turns >= 1 for s in auto)
            last_ts = events[-1].ts if events else disc["created_at"]
            settled = time.time() - last_ts >= SETTLE_S
            for s in auto:
                if s.name in running or s.turns >= cfg["max_turns"]:
                    continue
                unread = any(e.seq > s.cursor and e.author != s.name and wakes(e) for e in events)
                if s.turns == 0 or (opening_done and settled and unread):
                    running[s.name] = asyncio.create_task(self._activate(did, s.name, cfg))

            if not running and opening_done and settled:
                host = any(s.adapter == "host" and s.state != "dropped" for s in seats)
                if host and time.time() - last_ts < cfg["host_patience_s"]:
                    pass  # the host seat acts through the MCP tools; give it time
                elif nudges < len(NUDGES) and any(s.turns < cfg["max_turns"] for s in auto):
                    store.append(did, "room", "system", NUDGES[nudges], {"wake": True, "nudge": True})
                    nudges += 1
                elif leader is not None:
                    self._adopt(did, leader, seats, "all participants agreed; the room went quiet", waiting, owed)
                    return
                else:
                    store.append(did, "room", "system", "The room stayed quiet; closing without consensus.")
                    store.conclude(did, "unresolved",
                                   build_result(store, did, "unresolved", "no proposal won every vote", None))
                    return
            await asyncio.sleep(1.0)

    def _adopt(self, did: str, p: Proposal, seats: list[Seat], reason: str,
               waiting: dict[int, list[str]] | None = None, owed: list[str] | None = None) -> None:
        store = self.store
        status = "consensus" if all(s.state != "dropped" for s in seats) else "partial_consensus"
        note = ""
        if waiting:
            note = " Not everyone voted on " + ", ".join(
                f"P{n} ({', '.join(who)} did not)" for n, who in sorted(waiting.items())) + "."
        if owed:
            note += f" The challenge round was not answered by {', '.join(owed)}."
        store.append(did, "room", "system", f"P{p.n} adopted: every participant agrees.{note}")
        result = build_result(store, did, status, reason, p)
        board = store.board(did)
        if board.challenge is not None:
            result["challenge"] = {"called_on": f"P{board.challenge[0]}", "unanswered_by": owed or []}
        if waiting:
            result["unconsidered_proposals"] = {f"P{n}": who for n, who in sorted(waiting.items())}
        store.conclude(did, status, result)

    # ---- one activation ----------------------------------------------------------------------------------
    async def _activate(self, did: str, name: str, cfg: dict[str, Any]) -> None:
        store = self.store
        disc = store.discussion(did)
        seats = store.seats(did)
        seat = next(s for s in seats if s.name == name)
        snapshot = store.last_seq(did)
        history = store.events(did, 0, snapshot)
        board = store.board(did, snapshot)
        store.update_seat(did, name, state="running")
        base = discussion_dir(did) / "turns" / f"{name}-{seat.turns + 1:02d}-{int(time.time())}"

        def activation(session_ref: str | None, upto: int = snapshot, after: int = seat.cursor,
                       draft: dict[str, Any] | None = None) -> adapters.Activation:
            """One CLI run: the seat's turn, or (with ``draft``) its check before posting."""
            resumed = session_ref is not None
            events = history if upto == snapshot else store.events(did, 0, upto)
            shown = [e for e in events if e.seq > after and e.author != name] if resumed else events
            suffix = ("-resumed" if resumed else "") + ("-check" if draft is not None else "")
            return adapters.Activation(
                prompt=build_prompt(disc, seat, seats, board if upto == snapshot else store.board(did, upto),
                                    shown, resumed, draft),
                workdir=disc["workdir"], read_dirs=list(cfg["read_dirs"]), model=seat.model, effort=seat.effort,
                session_ref=session_ref, timeout=cfg["turn_timeout_s"],
                log_base=base.with_name(base.name + suffix), tag=did, web=cfg["web"])

        runner = adapters.RUNNERS[seat.adapter]
        session_ref = seat.session_ref if cfg["resume"] else None
        result = await asyncio.to_thread(runner, activation(session_ref))
        if not result.ok and session_ref and store.discussion(did)["status"] == ACTIVE:
            log.warning("%s: resumed turn failed (%s); retrying in a fresh session", name, result.error)
            result = await asyncio.to_thread(runner, activation(None))
        if store.discussion(did)["status"] != ACTIVE:
            store.update_seat(did, name, state="idle")
            return

        if not result.ok:
            failures = seat.failures + 1
            dropped = failures >= MAX_FAILURES
            store.update_seat(did, name, failures=failures, state="dropped" if dropped else "idle")
            store.append(did, "room", "system", f"{name}'s turn failed: {result.error}"
                         + (f" {name} has left the room; consensus is now among the others." if dropped else ""))
            await asyncio.sleep(5)
            return

        c = adapters.normalize(result)
        opening = not any(e.kind == "message" and e.author != name for e in history)
        if c["proposal"] and opening:
            # Opening statements are independent; a resolution comes after the positions have been seen.
            c["messages"].append("(Draft resolution from my opening statement, not yet put to a vote.)\n"
                                 + c["proposal"])
            c["proposal"] = None

        # Check before posting: the seat worked from a snapshot. If the room moved meanwhile, show it what arrived
        # next to its draft and let it revise once. Opening statements stay blind, and the check is not repeated,
        # so a busy room cannot keep a seat revising.
        checked = 0
        session_after = result.session_ref
        if cfg["reconcile"] and not opening and (c["messages"] or c["proposal"] or c["votes"] or c["evidence"]):
            arrived = [e for e in store.events(did, snapshot) if e.author != name and wakes(e)]
            if arrived:
                upto = store.last_seq(did)
                second = await asyncio.to_thread(runner, activation(
                    result.session_ref if cfg["resume"] else None, upto, snapshot, c))
                if store.discussion(did)["status"] != ACTIVE:
                    store.update_seat(did, name, state="idle")
                    return
                if second.ok:
                    c, snapshot, checked = adapters.normalize(second), upto, len(arrived)
                    session_after = second.session_ref or session_after
                    result.duration += second.duration
                else:  # the draft is still a valid contribution; post it and let the next turn catch up
                    log.warning("%s: check before posting failed (%s); posting the draft", name, second.error)
        note = {"checked": checked} if checked else {}
        for ev in c["evidence"]:
            store.append(did, name, "evidence", ev["description"], {"ref": ev["ref"]})
        for m in c["messages"]:
            store.append(did, name, "message", m, note)
        if c["proposal"]:
            store.append(did, name, "proposal", c["proposal"], note)
        if c["withdraw"] and not c["proposal"]:
            for p in store.board(did).proposals:
                if p.open and p.author == name:
                    store.append(did, name, "withdraw", "", {"proposal": p.n})
        open_now = {p.n for p in store.board(did).proposals if p.open}
        for v in c["votes"]:
            if v["proposal"] in open_now:
                store.append(did, name, "vote", v["rationale"], {"proposal": v["proposal"], "stance": v["stance"]})
        if not (c["evidence"] or c["messages"] or c["proposal"] or c["votes"] or c["withdraw"]):
            store.append(did, "room", "system", f"{name} passed.")
        store.update_seat(did, name, cursor=snapshot, turns=seat.turns + 1, failures=0, state="idle",
                          session_ref=session_after if cfg["resume"] else None)
        log.info("%s turn %d done in %.0fs: %d msg, %d evidence, proposal=%s, %d votes%s", name, seat.turns + 1,
                 result.duration, len(c["messages"]), len(c["evidence"]), bool(c["proposal"]), len(c["votes"]),
                 f" (revised after {checked} new posts)" if checked else "")
