"""The MCP server (stdio): tools for convening a discussion and, optionally, holding a seat in it."""
from __future__ import annotations

import logging
import sys
from typing import Any

try:  # mcp >= 2.0
    from mcp.server.mcpserver import Context, MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
except ModuleNotFoundError:  # mcp 1.x
    from mcp.server.fastmcp import Context, FastMCP as MCPServer
    from mcp.server.fastmcp.exceptions import ToolError

from .service import RoundtableError, Service

log = logging.getLogger("roundtable.server")

INSTRUCTIONS = (
    "Roundtable runs a group-chat discussion between three models (claude via Claude Code, gpt via Codex CLI, gemini "
    "via Antigravity CLI) that ends when all of them agree on one written resolution. Use it when a question "
    "deserves independent analysis and cross-examination by different models, not for quick lookups. "
    "A proposal is adopted only when every seat agrees with it and every other open proposal has been voted on by every "
    "seat or withdrawn by its author, so no seat's proposal is passed over unread. "
    "Flow: `open_discussion(topic, goal, rules, evidence, workdir)` -> `wait_for_updates(id, until_concluded=true, "
    "timeout_s=1800)` (Claude Code backgrounds a long wait and delivers the result as a task notification) -> read "
    "`result.resolution` and act on it. The topic, goal and rules are fixed once opened; evidence is append-only "
    "and anyone may add to it (`add_evidence`). The seats read files themselves (read-only) and search the web, so "
    "give evidence as paths and URLs with a line on what each shows, not as pasted content. As convener you may "
    "`post_message` at any time (every seat sees it) but you do not vote; open with claude_seat='host' to hold the "
    "Claude seat yourself instead of a headless Claude, in which case you must take part: follow with "
    "`wait_for_updates`, answer with `post_message`, and `propose` / `vote`. Result status is one of consensus, "
    "partial_consensus (a seat's CLI failed and the rest agreed), unresolved (see open_proposals and votes), "
    "stopped, failed. A discussion typically takes 10-40 minutes."
)

mcp = MCPServer("roundtable", instructions=INSTRUCTIONS)
_service: Service | None = None


def svc() -> Service:
    global _service
    if _service is None:
        _service = Service()
    return _service


def _guard(fn):
    try:
        return fn()
    except (RoundtableError, KeyError) as e:
        raise ToolError(str(e).strip("'\"")) from e


@mcp.tool(description=(
    "Open a discussion and start it. topic: what is being discussed. goal: what the adopted resolution must "
    "deliver (the question to settle). rules: constraints every participant must respect. These three are fixed "
    "for the whole discussion. evidence: list of {ref, description}, ref being a file/directory path or URL; more "
    "can be added later. workdir: directory the seats run in (usually the repository under discussion); read_dirs: "
    "extra directories they may read. claude_seat: 'headless' (default: an independent headless Claude holds the "
    "seat and the discussion runs by itself), 'host' (you hold the Claude seat through these tools), or 'none'. "
    "models / efforts: optional per-seat overrides keyed by seat name (claude, gpt, gemini), e.g. "
    "{'gemini': 'gemini-4-neon-high'} / {'gpt': 'high'}. Limits: max_minutes for the whole discussion, max_turns per "
    "seat, turn_timeout_s for one turn. reconcile (default true): when others post during a seat's turn, the seat "
    "sees those posts next to its draft and may revise once before it is posted. challenge (default true): the "
    "first time a proposal has every vote, each seat must argue against it and vote afresh before it can be "
    "adopted. Returns the discussion id."))
async def open_discussion(topic: str, goal: str, rules: str = "", evidence: list[dict[str, str]] | None = None,
                          workdir: str | None = None, read_dirs: list[str] | None = None,
                          claude_seat: str = "headless", models: dict[str, str] | None = None,
                          efforts: dict[str, str] | None = None, max_minutes: int = 60, max_turns: int = 8,
                          turn_timeout_s: int = 1200, web: bool = True,
                          reconcile: bool = True, challenge: bool = True) -> dict[str, Any]:
    return _guard(lambda: svc().open(topic, goal, rules, evidence, workdir, read_dirs, claude_seat, models, efforts,
                                     max_minutes=max_minutes, max_turns=max_turns,
                                     turn_timeout_s=turn_timeout_s, web=web, reconcile=reconcile, challenge=challenge))


@mcp.tool(description=(
    "Long-poll a discussion. Returns the events after after_seq as soon as there are any, or, with "
    "until_concluded=true, only once the discussion has ended (then `result` holds the outcome). Pass the "
    "previous call's next_seq as after_seq. timeout_s up to 3600; progress is reported every 30 s."))
async def wait_for_updates(discussion_id: str, ctx: Context, after_seq: int = 0, timeout_s: int = 300,
                           until_concluded: bool = False) -> dict[str, Any]:
    async def progress(elapsed: float, message: str) -> None:
        try:
            await ctx.report_progress(elapsed, None, message)
        except Exception as e:  # a client that ignores progress must not break the wait
            log.debug("report_progress failed: %s", e)

    try:
        return await svc().wait(discussion_id, after_seq, min(max(timeout_s, 0), 3600), until_concluded, progress)
    except (RoundtableError, KeyError) as e:
        raise ToolError(str(e).strip("'\"")) from e


@mcp.tool(description="Read the events after after_seq, the board (evidence, open proposals, votes) and seat states.")
async def read_discussion(discussion_id: str, after_seq: int = 0) -> dict[str, Any]:
    return _guard(lambda: svc().snapshot(discussion_id, after_seq))


@mcp.tool(description=(
    "Post a message to the room; every seat is woken to read it. Posted as the Claude seat when you hold it "
    "(claude_seat='host'), otherwise as the convener."))
async def post_message(discussion_id: str, content: str) -> dict[str, Any]:
    return _guard(lambda: svc().post(discussion_id, content))


@mcp.tool(description=(
    "Add evidence to the shared, append-only list (a file path or URL plus what it shows). Every seat is woken to "
    "take it into account."))
async def add_evidence(discussion_id: str, ref: str, description: str) -> dict[str, Any]:
    return _guard(lambda: svc().add_evidence(discussion_id, ref, description))


@mcp.tool(description=(
    "Host seat only: put forward a complete, self-contained resolution for adoption. Replaces your earlier one."))
async def propose(discussion_id: str, text: str) -> dict[str, Any]:
    return _guard(lambda: svc().propose(discussion_id, text))


@mcp.tool(description=(
    "Host seat only: vote 'agree' or 'disagree' on an open proposal, with a rationale. Agree only if you would "
    "put your name to the text as written; otherwise disagree and state the exact amendment."))
async def vote(discussion_id: str, proposal: int, stance: str, rationale: str) -> dict[str, Any]:
    return _guard(lambda: svc().vote(discussion_id, proposal, stance, rationale))


@mcp.tool(description=(
    "Host seat only: withdraw your own open proposal (for example when you now back another one). A proposal "
    "is adopted only once every other open proposal has been voted on by everyone or withdrawn."))
async def withdraw_proposal(discussion_id: str, reason: str = "") -> dict[str, Any]:
    return _guard(lambda: svc().withdraw(discussion_id, reason))


@mcp.tool(description=(
    "The outcome: status, the adopted resolution, each seat's vote and rationale, the evidence list, and the "
    "transcript path. For a discussion still in progress, the current open proposals and votes."))
async def get_result(discussion_id: str) -> dict[str, Any]:
    return _guard(lambda: svc().result(discussion_id))


@mcp.tool(description="Stop a running discussion now (its seats are terminated). The transcript is kept.")
async def stop_discussion(discussion_id: str, reason: str = "") -> dict[str, Any]:
    return _guard(lambda: svc().stop(discussion_id, reason))


@mcp.tool(description=(
    "Restart the engine for a discussion that is still 'active' but has nothing driving it (opened by another "
    "process, or the server restarted mid-discussion). Seats keep their place."))
async def resume_discussion(discussion_id: str) -> dict[str, Any]:
    return _guard(lambda: svc().resume(discussion_id))


@mcp.tool(description="Recent discussions with their status.")
async def list_discussions(limit: int = 20) -> list[dict[str, Any]]:
    return svc().store.list_discussions(limit)


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
