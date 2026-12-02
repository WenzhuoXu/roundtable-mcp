"""Open a discussion through the MCP server exactly as a client would, and follow it to its end.

    python examples/drive_over_mcp.py charter.json

``charter.json`` holds the arguments of ``open_discussion`` (topic, goal, rules, evidence, workdir, ...).
Events are printed as they arrive; the final result is printed as JSON.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def payload(result) -> dict:
    if getattr(result, "is_error", False) or getattr(result, "isError", False):
        raise RuntimeError(result.content[0].text if result.content else "tool error")
    structured = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    return structured if structured else json.loads(result.content[0].text)


async def main(charter_path: str) -> int:
    charter = json.loads(Path(charter_path).read_text(encoding="utf-8"))
    params = StdioServerParameters(command=sys.executable, args=["-m", "roundtable.server"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            opened = payload(await session.call_tool("open_discussion", charter))
            did, seq = opened["discussion_id"], 0
            print(f"opened {did}\ntranscript {opened['transcript']}\nseats {opened['seats']}\n", flush=True)
            while True:
                snap = payload(await session.call_tool(
                    "wait_for_updates", {"discussion_id": did, "after_seq": seq, "timeout_s": 600}))
                for e in snap["events"]:
                    head = f"[#{e['seq']}] {e['author']} {e['kind']}"
                    for k in ("n", "proposal", "stance", "ref"):
                        if k in e:
                            head += f" {k}={e[k]}"
                    print(f"{head}\n{e['text']}\n", flush=True)
                seq = snap["next_seq"]
                if snap["status"] != "active":
                    break
            print("=" * 30 + " RESULT " + "=" * 30)
            print(json.dumps(snap.get("result"), indent=2, ensure_ascii=False), flush=True)
            return 0 if snap["status"] in ("consensus", "partial_consensus") else 2


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(asyncio.run(main(sys.argv[1])))
