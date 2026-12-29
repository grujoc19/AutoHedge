"""Serve the page on this computer only.

There is no route that writes, starts a model or reads credentials.
"""

import argparse
import json
import os
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path

from autohedge.forecast.cli import clock_ms
from autohedge.web.state import collect

HOST = "127.0.0.1"
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; "
    "style-src 'self'; connect-src 'self'; img-src data:; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status: int, kind: str, body: bytes):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for name, value in HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        port = self.server.server_port
        # Another website could point its own name at this address.
        if self.headers.get("Host") not in (
            f"{HOST}:{port}",
            f"localhost:{port}",
        ):
            self._send(403, "text/plain", b"Forbidden")
            return
        path = self.path.split("?")[0]
        if path == "/api/state":
            body = json.dumps(
                collect(
                    self.server.journal, self.server.news, clock_ms()
                )
            ).encode()
            self._send(200, "application/json", body)
        elif path in FILES:
            name, kind = FILES[path]
            source = files("autohedge.web") / "static" / name
            self._send(200, kind, source.read_bytes())
        else:
            self._send(404, "text/plain", b"Not found")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, journal: Path, news: Path):
        super().__init__((HOST, port), _Handler)
        self.journal = journal
        self.news = news


def main(args: list[str]) -> int:
    from autohedge.env_loader import load_env

    load_env()
    parser = argparse.ArgumentParser(
        prog="autohedge web",
        description="Show forecasts, paper trades, news and costs in the browser. Read-only and only on this computer.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8321,
        help="Local port (default 8321).",
    )
    parser.add_argument(
        "--db", type=Path, default=Path(".autohedge/forecast.sqlite3")
    )
    parser.add_argument(
        "--news-db",
        type=Path,
        default=os.getenv(
            "AUTOHEDGE_NEWS_DB", ".autohedge/news.sqlite3"
        ),
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open the page automatically.",
    )
    options = parser.parse_args(args)
    if not 0 <= options.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    try:
        server = Server(
            options.port,
            options.db.expanduser(),
            options.news_db.expanduser(),
        )
    except OSError as exc:
        parser.error(
            f"Cannot use port {options.port} ({type(exc).__name__}). Try --port with another number"
        )
    url = f"http://{HOST}:{server.server_port}"
    print(f"AutoHedge: {url} (stop with Ctrl+C)", flush=True)
    if not options.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 130
    finally:
        server.server_close()
    return 0
