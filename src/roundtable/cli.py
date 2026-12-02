"""Command line: run a discussion without an MCP client, look at past ones, check the three CLIs."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from . import adapters
from .prompts import render_event
from .service import HEADLESS, Service
from .store import ACTIVE, Store


def _text(value: str) -> str:
    """``@path`` reads the text from a file."""
    return Path(value[1:]).read_text(encoding="utf-8") if value.startswith("@") else value


def _pairs(items: list[str]) -> dict[str, str]:
    return dict(i.split("=", 1) for i in items)


async def _run(args: argparse.Namespace) -> int:
    service = Service()
    evidence = []
    for item in args.evidence:
        ref, _, desc = item.partition("::")
        evidence.append({"ref": ref, "description": desc})
    opened = service.open(_text(args.topic), _text(args.goal), _text(args.rules) if args.rules else "", evidence,
                          args.workdir, args.read_dir, "none" if args.no_claude else "headless",
                          _pairs(args.model), _pairs(args.effort), max_minutes=args.max_minutes,
                          max_turns=args.max_turns, web=not args.no_web,
                          reconcile=not args.no_reconcile, challenge=not args.no_challenge)
    did = opened["discussion_id"]
    print(f"discussion {did}\ntranscript {opened['transcript']}\n", flush=True)
    return await _follow(service, did, 0)


async def _resume(args: argparse.Namespace) -> int:
    service = Service()
    service.resume(args.discussion_id)
    return await _follow(service, args.discussion_id, service.store.last_seq(args.discussion_id))


async def _follow(service: Service, did: str, seq: int) -> int:
    while True:
        snap = await service.wait(did, seq, timeout_s=3600)
        for e in service.store.events(did, seq):
            print(render_event(e) + "\n", flush=True)
        seq = snap["next_seq"]
        if snap["status"] != ACTIVE:
            break
    print("=" * 30 + " RESULT " + "=" * 30)
    print(json.dumps(snap.get("result"), indent=2, ensure_ascii=False))
    return 0 if snap["status"] in ("consensus", "partial_consensus") else 2


def _doctor() -> int:
    ok = True
    for seat, adapter in HEADLESS.items():
        exe = adapters.find_executable(adapter)
        ok &= bool(exe)
        print(f"{seat:7s} {adapter:7s} {exe or 'NOT FOUND'}")
    print(f"home    {Store().path.parent}")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="roundtable")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the MCP server on stdio")
    sub.add_parser("doctor", help="locate the three CLIs")
    sub.add_parser("list", help="recent discussions")
    show = sub.add_parser("show", help="print a discussion's transcript")
    show.add_argument("discussion_id")
    res = sub.add_parser("resume", help="restart the engine of an active discussion and follow it")
    res.add_argument("discussion_id")
    html = sub.add_parser("html", help="write a discussion as a group-chat web page")
    html.add_argument("discussion_id")
    html.add_argument("-o", "--output", help="default: <home>/discussions/<id>/chat.html")
    html.add_argument("--title")
    html.add_argument("--fragment", action="store_true", help="omit the <html> skeleton")
    watch = sub.add_parser("watch", help="serve a live group-chat page of a discussion on localhost")
    watch.add_argument("discussion_id", nargs="?", help="default: the newest active discussion")
    watch.add_argument("--port", type=int, default=8765)
    run = sub.add_parser("run", help="open a discussion and follow it to its end")
    run.add_argument("--topic", required=True, help="text, or @file")
    run.add_argument("--goal", required=True, help="text, or @file")
    run.add_argument("--rules", help="text, or @file")
    run.add_argument("--evidence", action="append", default=[], metavar="REF[::DESCRIPTION]")
    run.add_argument("--workdir")
    run.add_argument("--read-dir", action="append", default=[])
    run.add_argument("--model", action="append", default=[], metavar="SEAT=MODEL")
    run.add_argument("--effort", action="append", default=[], metavar="SEAT=EFFORT")
    run.add_argument("--max-minutes", type=int, default=60)
    run.add_argument("--max-turns", type=int, default=8)
    run.add_argument("--no-web", action="store_true")
    run.add_argument("--no-reconcile", action="store_true", help="post each reply as drafted, without the check")
    run.add_argument("--no-challenge", action="store_true", help="adopt without the challenge round")
    run.add_argument("--no-claude", action="store_true", help="gpt and gemini only")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.cmd == "serve":
        from .server import main as serve
        serve()
    elif args.cmd == "doctor":
        sys.exit(_doctor())
    elif args.cmd == "list":
        for d in Store().list_discussions():
            print(f"{d['id']}  {d['status']:18s} {d['topic'][:80]}")
    elif args.cmd == "show":
        from .engine import write_transcript
        print(write_transcript(Store(), args.discussion_id).read_text(encoding="utf-8"))
    elif args.cmd == "html":
        from .chatview import render
        from .engine import discussion_dir
        out = Path(args.output) if args.output else discussion_dir(args.discussion_id) / "chat.html"
        out.write_text(render(Store(), args.discussion_id, args.title, args.fragment), encoding="utf-8")
        print(out)
    elif args.cmd == "watch":
        from .watch import serve
        serve(args.discussion_id, args.port)
    elif args.cmd == "run":
        sys.exit(asyncio.run(_run(args)))
    elif args.cmd == "resume":
        sys.exit(asyncio.run(_resume(args)))


if __name__ == "__main__":
    main()
