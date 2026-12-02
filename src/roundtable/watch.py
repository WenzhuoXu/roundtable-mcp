"""`roundtable watch`: the chat page served locally and refreshed as the discussion goes on."""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .chatview import export, render
from .store import ACTIVE, Store


def newest(store: Store) -> str | None:
    """The most recent active discussion, else the most recent one."""
    rows = store.list_discussions(50)
    active = [r for r in rows if r["status"] == ACTIVE]
    return (active or rows or [{"id": None}])[0]["id"]


class Handler(BaseHTTPRequestHandler):
    default_id: str | None = None

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        url = urlparse(self.path)
        store = Store()  # one connection per request: requests are served from several threads
        did = parse_qs(url.query).get("id", [None])[0] or self.default_id or newest(store)
        try:
            if did is None:
                self._send(404, b"no discussions yet", "text/plain; charset=utf-8")
            elif url.path == "/data.json":
                self._send(200, json.dumps(export(store, did), ensure_ascii=False).encode("utf-8"),
                           "application/json; charset=utf-8")
            elif url.path == "/":
                page = render(store, did, f"Roundtable {did}").replace(
                    "<body>", "<body>\n<script>window.ROUNDTABLE_LIVE = true;</script>", 1)
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain; charset=utf-8")
        except KeyError:
            self._send(404, f"no discussion {did}".encode("utf-8"), "text/plain; charset=utf-8")

    def log_message(self, *args) -> None:  # keep the terminal quiet
        pass


def serve(discussion_id: str | None = None, port: int = 8765) -> None:
    Handler.default_id = discussion_id
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"watching {discussion_id or 'the newest discussion'} at http://127.0.0.1:{port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
