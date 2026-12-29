"""Fixtures shared by the tests of the release scripts."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


@pytest.fixture
def serve():
    """Start a local HTTP server that answers each path with a canned status and body.

    A path maps to one ``(status, body)``, or to a list of them: each request takes the next
    one, and the last one repeats. An answer with a third value, ``(status, body, length)``,
    announces that length and then sends only the body: an answer cut short on the way.
    """
    servers = []

    def start(pages: dict[str, tuple | list[tuple]]) -> str:
        answers = {path: list(answer) if isinstance(answer, list) else [answer] for path, answer in pages.items()}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                queue = answers.get(self.path) or [(404, 'not found')]
                status, body, *announced = queue.pop(0) if len(queue) > 1 else queue[0]
                payload = body.encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(announced[0] if announced else len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f'http://127.0.0.1:{server.server_address[1]}'

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()
