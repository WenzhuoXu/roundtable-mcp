"""What a seat reads when it is woken: the fixed charter, the protocol, the board, and its unread mail."""
from __future__ import annotations

import json
from typing import Any

from .store import Board, Event, Seat

PROTOCOL = """\
How this room works
- It is a group chat. Every participant sees every message. You are woken whenever there is something new for you;
  each time you are woken you may post, add evidence, propose, vote, or pass.
- The charter above was set by the convener and does not change. Stay inside its rules.
- Do your own work. Open the evidence yourself (files are readable at the paths given, and you may search the
  web). You have READ-ONLY access: never create, modify or delete any file, and never run anything that does.
- Evidence is shared and append-only. When you find something the others need (a file and line range, a number
  with its source, a paper), add it under "evidence" so everyone can cite it as E<n>.
- Engage with the others by name. Say which of their claims you checked and found right, which you found wrong and
  why (cite E<n>, file:line, or a source). When someone shows you are wrong, say so plainly and update. Do not
  repeat points already made, and do not restate the charter.
- Keep each message dense: at most about 350 words (your first position statement may run to 600).
- You do not see the room while you work. If others post during your turn, you are shown their posts next to your
  draft before it goes up, and you may revise it once.

How the discussion ends
- Any participant may put forward a "proposal": a complete, self-contained resolution that answers the goal. Write
  it so that someone who never saw this chat could act on it. Propose once you have seen the others' positions,
  not in your opening statement. A new proposal from you replaces your earlier one.
- Everyone votes on open proposals: "agree" or "disagree", with a rationale.
- A proposal is adopted, and the discussion ends, only when EVERY participant agrees with it AND every other
  open proposal has been voted on by everyone or withdrawn by its author. So vote on every open proposal, including
  one you expect to lose: read it first, and say what it has that the leading text lacks. Nobody's proposal is
  passed over unread.
- When two proposals each have something the other lacks, do not pick a winner: post one merged proposal that
  keeps the strengths of both, and say what you took from each. Voting agree on a proposal posted after your own
  yields yours to it, so before you do, make sure anything yours has that it lacks has been carried over or raised
  as an amendment. Set "withdraw" to true to take your own proposal back outright.
- Vote "agree" only if you have checked the proposal's factual claims and would put your name to the text exactly
  as written. Agreement to be agreeable is a failure of your role. If you want any change, vote "disagree" and state
  the exact amendment, or post a revised proposal that merges the valid objections.
- The first time a proposal has every vote, the room calls one challenge round before adopting it: each participant
  must argue against it (why it fails, what better alternative was skipped, what the goal asked for that is missing)
  and then vote afresh. Treat it as real work: agreement that has never been attacked is worth little.
- If, after real engagement, a disagreement cannot be closed, say precisely what it is and what evidence would
  settle it. An honest unresolved outcome is better than a false consensus.

Your reply
Return one JSON object and nothing else:
  "messages": chat messages to post now, in order (usually one; [] to pass when you have nothing new),
  "evidence": items to add, each {"ref": path or URL (with line range if relevant), "description": what it shows},
  "proposal": the full text of a resolution you propose now, or null,
  "votes":    your votes on open proposals, each {"proposal": number, "stance": "agree"|"disagree", "rationale": ...},
  "withdraw": true to withdraw your own open proposal, otherwise false.
Write in the language the charter is written in."""


def render_event(e: Event) -> str:
    if e.kind == "message":
        return f"[#{e.seq}] {e.author}:\n{e.body}"
    if e.kind == "evidence":
        return f"[#{e.seq}] {e.author} added evidence E{e.meta.get('n')}: {e.meta.get('ref', '')} -- {e.body}"
    if e.kind == "proposal":
        return f"[#{e.seq}] {e.author} PROPOSED P{e.meta.get('n')}:\n{e.body}"
    if e.kind == "withdraw":
        return f"[#{e.seq}] {e.author} WITHDREW P{e.meta.get('proposal')}" + (f": {e.body}" if e.body else "")
    if e.kind == "vote":
        return (f"[#{e.seq}] {e.author} voted {str(e.meta.get('stance', '')).upper()} on "
                f"P{e.meta.get('proposal')}: {e.body}")
    return f"[#{e.seq}] (room) {e.body}"


def render_board(board: Board, seats: list[Seat]) -> str:
    lines = ["EVIDENCE"]
    if not board.evidence:
        lines.append("  (none yet)")
    for ev in board.evidence:
        lines.append(f"  {ev['id']} [{ev['added_by']}] {ev['ref']} -- {ev['description']}")
    lines.append("PROPOSALS")
    open_props = [p for p in board.proposals if p.open]
    if not open_props:
        lines.append("  (none open)")
    voters = [s.name for s in seats if s.state != "dropped"]
    for p in open_props:
        marks = []
        for name in voters:
            if name in p.votes:
                marks.append(f"{name}: {p.votes[name][0]}")
            elif name == p.author:
                marks.append(f"{name}: agree (author)")
            else:
                marks.append(f"{name}: not voted")
        lines.append(f"  P{p.n} by {p.author} -- votes: {'; '.join(marks)}")
    return "\n".join(lines)


def build_prompt(discussion: dict[str, Any], seat: Seat, seats: list[Seat], board: Board, shown: list[Event],
                 resumed: bool, draft: dict[str, Any] | None = None) -> str:
    """``shown`` is the whole transcript on a fresh session and only the unread events on a resumed one.

    With ``draft`` this is the check before posting: the seat has finished its turn, others posted meanwhile, and
    it sees those posts next to its own unposted reply."""
    roster = ", ".join(f"{s.name}{' (you)' if s.name == seat.name else ''}" for s in seats if s.state != "dropped")
    parts = [
        f"You are \"{seat.name}\", one of the participants in a discussion between different AI models. "
        f"Participants: {roster}. The convener (the person or agent who opened the discussion) may also post.",
        "=" * 20 + " CHARTER (fixed for the whole discussion) " + "=" * 20,
        f"TOPIC\n{discussion['topic']}",
        f"GOAL (what the adopted resolution must deliver)\n{discussion['goal']}",
        f"RULES SET BY THE CONVENER\n{discussion['rules'] or '(none)'}",
    ]
    if discussion.get("workdir"):
        parts.append(f"WORKING DIRECTORY (read-only)\n{discussion['workdir']}")
    parts += ["=" * 20 + " PROTOCOL " + "=" * 20, PROTOCOL,
              "=" * 20 + " BOARD (current state) " + "=" * 20, render_board(board, seats)]
    if draft is not None and resumed:
        parts.append("=" * 20 + " POSTED WHILE YOU WERE WORKING " + "=" * 20)
    elif draft is not None:
        parts.append("=" * 20 + " TRANSCRIPT (the latest posts arrived while you were working) " + "=" * 20)
    elif resumed:
        parts.append("=" * 20 + " NEW SINCE YOUR LAST TURN " + "=" * 20)
    else:
        parts.append("=" * 20 + " TRANSCRIPT " + "=" * 20)
    parts.append("\n\n".join(render_event(e) for e in shown) if shown
                 else "(nothing yet)")
    open_unvoted = [p.n for p in board.proposals
                    if p.open and p.author != seat.name and seat.name not in p.votes]
    if draft is not None:
        draft_votes = {v.get("proposal") for v in draft.get("votes") or []}
        open_unvoted = [n for n in open_unvoted if n not in draft_votes]
        parts += ["=" * 20 + " YOUR DRAFT REPLY (not posted yet) " + "=" * 20,
                  json.dumps(draft, ensure_ascii=False, indent=1)]
        tail = ("Check before posting. The posts above landed in the room after you started this turn, so your draft "
                "was written without them. Return the reply to post, as the same JSON object. Keep the draft as it "
                "is where it still stands. Cut what someone has already said or settled. Change what their posts "
                "prove wrong or make out of date, including votes on a proposal that has since been replaced. If "
                "their posts raise something that needs fresh checking, say so in a sentence and take it up next "
                "turn: do not start new investigation now. What you return is posted as is.")
    else:
        tail = "Your turn. Reply with the JSON object only."
        if not any(e.kind == "message" and e.author != seat.name for e in shown) and seat.turns == 0:
            tail = ("This is your opening statement, written independently of the other participants (they are "
                    "writing theirs now). Give your position and the evidence for it, and leave \"proposal\" null. "
                    + tail)
    if board.challenge is not None and draft is None:
        n, call = board.challenge
        target = next((p for p in board.proposals if p.n == n and p.open), None)
        if target is not None:
            spoke = board.last_message.get(seat.name, 0) > call
            voted = seat.name == target.author or (seat.name in target.votes and target.votes[seat.name][2] > call)
            if not (spoke and voted):
                tail = (f"The room has called the challenge round on P{n} and you have not answered it yet: post "
                        f"your attack on P{n} as the room's message asks"
                        + ("" if seat.name == target.author else f", and vote on P{n} again (your earlier vote no "
                                                                 "longer counts)") + ". " + tail)
    if open_unvoted:
        tail = (f"Open proposals you have not voted on: {', '.join('P%d' % n for n in open_unvoted)}. "
                "Vote on each (or post a revised proposal). " + tail)
    parts.append(tail)
    return "\n\n".join(parts)
