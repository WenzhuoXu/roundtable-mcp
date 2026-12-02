"""A discussion rendered as a group-chat web page (one self-contained HTML file)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .store import Store

TEMPLATE = Path(__file__).with_name("chatview.html")
SKELETON = ('<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
            "<style>body{margin:0}</style>\n</head>\n<body>\n%s\n</body>\n</html>\n")


def export(store: Store, did: str) -> dict[str, Any]:
    disc = store.discussion(did)
    events = store.events(did)
    # The page is made to be shared: leave out the local transcript path.
    result = {k: v for k, v in disc["result"].items() if k != "transcript"} if disc["result"] else None
    return {
        "id": did, "topic": disc["topic"], "goal": disc["goal"], "rules": disc["rules"], "status": disc["status"],
        "created_at": disc["created_at"], "concluded_at": disc["concluded_at"], "result": result,
        "seats": [{"name": s.name, "adapter": s.adapter, "model": s.model, "turns": s.turns, "state": s.state}
                  for s in store.seats(did)],
        "events": [{"seq": e.seq, "ts": e.ts, "author": e.author, "kind": e.kind, "body": e.body, "meta": e.meta}
                   for e in events],
    }


def render(store: Store, did: str, title: str | None = None, fragment: bool = False) -> str:
    """``fragment`` omits the document skeleton (for hosts that wrap the page themselves)."""
    data = json.dumps(export(store, did), ensure_ascii=False).replace("</", "<\\/")
    safe_title = (title or f"Roundtable {did}").replace("<", "").replace(">", "")
    page = TEMPLATE.read_text(encoding="utf-8").replace("__TITLE__", safe_title).replace("__DATA__", data)
    return page if fragment else SKELETON % page
