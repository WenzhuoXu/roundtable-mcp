"""Engine behaviour with scripted seats (no model CLIs). Run: python tests/test_engine.py  (or pytest)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ["ROUNDTABLE_HOME"] = tempfile.mkdtemp(prefix="roundtable-test-")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from roundtable import adapters, engine  # noqa: E402
from roundtable.service import Service  # noqa: E402
from roundtable.store import ACTIVE  # noqa: E402

engine.SETTLE_S = 0.2


def reply(messages=(), proposal=None, votes=(), evidence=(), withdraw=False):
    return {"messages": list(messages), "evidence": list(evidence), "proposal": proposal, "votes": list(votes),
            "withdraw": withdraw}


def vote(n, stance, why="checked"):
    return {"proposal": n, "stance": stance, "rationale": why}


class Script:
    """Scripted seats. ``plan[seat]`` is a list of (delay_s, reply) per turn; ``check[seat]`` answers a
    check-before-posting call (a function of the draft), default: post the draft unchanged."""

    def __init__(self, plan, check=None):
        self.plan, self.check = plan, check or {}
        self.turn = {k: 0 for k in plan}
        self.calls: list[tuple[str, str, str]] = []  # (seat, "turn"|"check", prompt)

    def runner(self, seat):
        def run(a: adapters.Activation) -> adapters.RunResult:
            if "YOUR DRAFT REPLY" in a.prompt:
                self.calls.append((seat, "check", a.prompt))
                draft = json.loads(a.prompt.split("YOUR DRAFT REPLY (not posted yet) " + "=" * 20)[1]
                                   .split("\n\nCheck before posting")[0].split("\n\nOpen proposals")[0])
                out = self.check[seat](draft) if seat in self.check else draft
                time.sleep(0.05)
                return adapters.RunResult(True, text=json.dumps(out), structured=out, session_ref=f"{seat}-s")
            self.calls.append((seat, "turn", a.prompt))
            i = self.turn[seat]
            self.turn[seat] += 1
            delay, out = self.plan[seat][i] if i < len(self.plan[seat]) else (0.05, reply())
            time.sleep(delay)
            return adapters.RunResult(True, text=json.dumps(out), structured=out, session_ref=f"{seat}-s")
        return run


async def run_discussion(script: Script, **limits):
    adapters.RUNNERS.update(claude=script.runner("claude"), codex=script.runner("gpt"), agy=script.runner("gemini"))
    adapters.find_executable = lambda adapter: "fake"
    service = Service()
    limits.setdefault("challenge", False)   # the challenge round has its own tests below
    did = service.open("topic", "goal", "rules", max_minutes=1, **limits)["discussion_id"]
    for _ in range(600):
        if service.store.discussion(did)["status"] != ACTIVE:
            break
        await asyncio.sleep(0.1)
    return service, did


AGREE = [{"proposal": 1, "stance": "agree", "rationale": "checked"}]  # used before vote() existed


def test_check_before_posting_revises_a_stale_draft():
    """gpt proposes quickly; claude and gemini are still mid-turn. Each sees P1 next to its draft before posting."""
    script = Script(
        plan={"claude": [(0.05, reply(["claude opening"])), (2.5, reply(["stale draft: nobody has proposed yet"]))],
              "gpt": [(0.05, reply(["gpt opening"])), (0.2, reply(["here is a resolution"], proposal="Do X."))],
              "gemini": [(0.05, reply(["gemini opening"])), (1.2, reply(["gemini draft"]))]},
        check={"claude": lambda d: reply(["revised: gpt's P1 covers my point"], votes=AGREE),
               "gemini": lambda d: reply(d["messages"], votes=AGREE)})
    service, did = asyncio.run(run_discussion(script))
    events = service.store.events(did)
    bodies = [e.body for e in events if e.kind == "message"]
    result = service.store.discussion(did)["result"]
    assert result["status"] == "consensus", result
    assert "stale draft: nobody has proposed yet" not in bodies, "the stale draft must not be posted"
    assert "revised: gpt's P1 covers my point" in bodies
    revised = [e for e in events if e.author == "claude" and e.meta.get("checked")]
    assert revised and revised[0].meta["checked"] >= 1
    checks = [(s, p) for s, kind, p in script.calls if kind == "check"]
    assert sorted(s for s, _ in checks) == ["claude", "gemini"], "one check each, none for gpt (nothing arrived)"
    claude_check = next(p for s, p in checks if s == "claude")
    assert "gpt PROPOSED P1" in claude_check and "POSTED WHILE YOU WERE WORKING" in claude_check
    assert "gpt opening" not in claude_check.split("POSTED WHILE YOU WERE WORKING")[1], "only what arrived mid-turn"
    turns = {s.name: s.turns for s in service.store.seats(did)}
    assert turns["claude"] == 2 and turns["gemini"] == 2, "both voted in the turn P1 interrupted, not a later one"


def test_openings_stay_blind_and_quiet_room_needs_no_check():
    """Openings finish at different times but are never shown each other; a turn nobody interrupted is posted as is."""
    script = Script(
        plan={"claude": [(0.05, reply(["claude opening"])), (0.1, reply(["c2"], proposal="Do Y."))],
              "gpt": [(0.6, reply(["gpt opening"])), (1.2, reply([], votes=AGREE))],
              "gemini": [(1.0, reply(["gemini opening"])), (1.2, reply([], votes=AGREE))]},
        check={k: (lambda d: d) for k in ("claude", "gpt", "gemini")})
    service, did = asyncio.run(run_discussion(script))
    assert service.store.discussion(did)["result"]["status"] == "consensus"
    opening_prompts = [p for s, kind, p in script.calls if kind == "turn"][:3]
    assert all("opening" not in p.split("TRANSCRIPT")[-1].replace("opening statement", "") for p in opening_prompts)
    assert not [1 for s, kind, p in script.calls if kind == "check" and "opening statement" in p.split("=" * 20)[-1]]
    # gpt and gemini were mid-turn when claude proposed, so each gets exactly one check; claude gets none
    assert sorted(s for s, kind, _ in script.calls if kind == "check") == ["gemini", "gpt"]


def test_reconcile_off_posts_the_draft():
    script = Script(
        plan={"claude": [(0.05, reply(["claude opening"])), (1.5, reply(["stale draft"]))],
              "gpt": [(0.05, reply(["gpt opening"])), (0.2, reply(["resolution"], proposal="Do X."))],
              "gemini": [(0.05, reply(["gemini opening"])), (0.2, reply(["ok"]))]})
    service, did = asyncio.run(run_discussion(script, reconcile=False, max_turns=2))
    bodies = [e.body for e in service.store.events(did) if e.kind == "message"]
    assert "stale draft" in bodies and not [1 for _, kind, _ in script.calls if kind == "check"]


def _events(service, did):
    return [(e.author, e.kind, e.meta.get("proposal", e.meta.get("n")), e.meta.get("stance")) for e in
            service.store.events(did) if e.kind in ("proposal", "vote", "withdraw")]


def test_a_late_rival_proposal_must_be_voted_on_before_adoption():
    """gpt's P1 collects every vote while gemini's P2 (a late, parallel draft) sits unread. P1 is held until claude
    and gpt have voted on P2; here they find something in it and gpt merges both into P3, which is adopted."""
    agree3 = (0.1, reply([], votes=[vote(3, "agree")]))
    script = Script(plan={
        "gpt": [(0.05, reply(["g1"])), (0.1, reply([], proposal="Do X.")),
                (0.1, reply(["merged"], proposal="Do X, with Y from P2.", votes=[vote(2, "disagree", "merged in P3")]))],
        "claude": [(0.05, reply(["c1"])), (0.6, reply([], votes=[vote(1, "agree")])),   # a bare agree wakes nobody
                   (0.1, reply(["P2 has Y, which P1 lacks"], votes=[vote(2, "disagree", "keep Y, merge it")])),
                   agree3, agree3, agree3],
        "gemini": [(0.05, reply(["m1"])), (1.6, reply(["mine"], proposal="Do X', and Y.")), agree3, agree3, agree3]},
        # gemini's parallel draft goes up as written; shown P1 in its check, it also signs P1 (as in the live run)
        check={"gemini": lambda d: {**d, "votes": [vote(1, "agree")]}})
    service, did = asyncio.run(run_discussion(script, max_turns=8))
    result = service.store.discussion(did)["result"]
    room = [e.body for e in service.store.events(did) if e.kind == "system"]
    held = [m for m in room if "has every vote, but it is not adopted yet" in m]
    assert held and "P2 (by gemini) still needs a vote from" in held[0] and "merged proposal" in held[0], room
    assert result["status"] == "consensus" and result["adopted_proposal"] == "P3", (result, _events(service, did))
    states = {p["id"]: p["state"] for p in result["other_proposals"]}
    assert states["P1"] == "superseded", states            # gpt replaced its own P1 with the merge
    assert states["P2"] == "yielded", states               # gemini agreed to the later, merged text
    seen = _events(service, did)
    assert seen.index(("gemini", "vote", 1, "agree")) < seen.index(("claude", "vote", 2, "disagree")), \
        "P1 had every vote before P2 was considered, and was not adopted then"


def test_author_can_withdraw_and_an_unread_rival_is_reported_if_the_room_closes():
    script = Script(plan={
        "gpt": [(0.05, reply(["g1"])), (0.1, reply([], proposal="Do X."))],
        "claude": [(0.05, reply(["c1"])), (0.6, reply([], votes=[vote(1, "agree")]))],
        "gemini": [(0.05, reply(["m1"])), (1.6, reply(["mine"], proposal="Do Z.")),
                   (0.1, reply(["P1 covers it"], votes=[vote(1, "agree")], withdraw=True))]},
        check={"gemini": lambda d: d})
    service, did = asyncio.run(run_discussion(script))
    result = service.store.discussion(did)["result"]
    assert result["adopted_proposal"] == "P1" and "unconsidered_proposals" not in result
    assert {p["id"]: p["state"] for p in result["other_proposals"]} == {"P2": "withdrawn"}

    # same, but gemini neither withdraws nor do the others vote: adopted when the room closes, and the gap is reported
    script = Script(plan={
        "gpt": [(0.05, reply(["g1"])), (0.1, reply([], proposal="Do X."))],
        "claude": [(0.05, reply(["c1"])), (0.6, reply([], votes=[vote(1, "agree")]))],
        "gemini": [(0.05, reply(["m1"])), (1.6, reply(["mine"], proposal="Do Z.")),
                   (0.1, reply([], votes=[vote(1, "agree")]))]},
        check={"gemini": lambda d: d})
    service, did = asyncio.run(run_discussion(script))
    result = service.store.discussion(did)["result"]
    assert result["adopted_proposal"] == "P1", result
    assert result["unconsidered_proposals"] == {"P2": ["claude", "gpt"]}, result


def _challenge_plan(claude_turn3, gpt_later=()):
    agree2 = (0.1, reply([], votes=[vote(2, "agree")]))
    return {
        "gpt": [(0.05, reply(["g1"])), (0.1, reply([], proposal="Do X.")),
                (0.1, reply(["attack: an earlier run of this kind was flat; X differs in the reward, so it stands"])),
                *gpt_later],
        "claude": [(0.05, reply(["c1"])), (0.6, reply([], votes=[vote(1, "agree")])), claude_turn3,
                   agree2, agree2, agree2],
        "gemini": [(0.05, reply(["m1"])), (0.6, reply([], votes=[vote(1, "agree")])),
                   (0.1, reply(["attack: the skipped alternative Z is weaker because ..."], votes=[vote(1, "agree")])),
                   agree2, agree2, agree2]}


def test_unanimous_proposal_is_attacked_before_adoption():
    script = Script(plan=_challenge_plan(
        (0.1, reply(["attack: nothing in the evidence contradicts X"], votes=[vote(1, "agree")]))))
    service, did = asyncio.run(run_discussion(script, challenge=True))
    events = service.store.events(did)
    result = service.store.discussion(did)["result"]
    calls = [e for e in events if e.meta.get("challenge")]
    assert len(calls) == 1 and "attacks it once" in calls[0].body
    assert result["adopted_proposal"] == "P1" and result["challenge"] == {"called_on": "P1", "unanswered_by": []}
    adopted_at = next(e.seq for e in events if e.kind == "system" and "adopted: every" in e.body)
    assert not [e for e in events if e.kind == "system" and "still needs a vote" in e.body], "no rival, no hold notice"
    attacks = [e.seq for e in events if e.kind == "message" and e.body.startswith("attack")]
    assert len(attacks) == 3 and calls[0].seq < min(attacks) and max(attacks) < adopted_at
    # the agree votes cast before the call did not count: each non-author voted again after it
    fresh = {e.author for e in events if e.kind == "vote" and e.seq > calls[0].seq and e.meta["stance"] == "agree"}
    assert fresh == {"claude", "gemini"}
    owing = [p for s_, kind, p in script.calls if kind == "turn" and "you have not answered it yet" in p]
    assert owing, "a seat that owes the challenge is told so in its prompt"


def test_an_attack_that_lands_reopens_the_text_and_is_not_repeated():
    script = Script(plan=_challenge_plan(
        (0.1, reply(["attack: X repeats an earlier attempt that measured flat"],
                    votes=[vote(1, "disagree", "change the reward")])),
        gpt_later=[(0.1, reply(["revised"], proposal="Do X with a different reward."))]))
    service, did = asyncio.run(run_discussion(script, challenge=True, max_turns=8))
    events = service.store.events(did)
    result = service.store.discussion(did)["result"]
    assert result["adopted_proposal"] == "P2", result
    assert result["challenge"] == {"called_on": "P1", "unanswered_by": []}
    assert len([e for e in events if e.meta.get("challenge")]) == 1, "one challenge round per discussion"


def test_unanswered_challenge_is_reported():
    script = Script(plan={
        "gpt": [(0.05, reply(["g1"])), (0.1, reply([], proposal="Do X."))],
        "claude": [(0.05, reply(["c1"])), (0.6, reply([], votes=[vote(1, "agree")]))],
        "gemini": [(0.05, reply(["m1"])), (0.6, reply([], votes=[vote(1, "agree")]))]})
    service, did = asyncio.run(run_discussion(script, challenge=True))
    result = service.store.discussion(did)["result"]
    assert result["adopted_proposal"] == "P1"
    assert result["challenge"] == {"called_on": "P1", "unanswered_by": ["claude", "gpt", "gemini"]}, result


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            t0 = time.time()
            fn()
            print(f"ok   {name}  ({time.time() - t0:.1f}s)")
