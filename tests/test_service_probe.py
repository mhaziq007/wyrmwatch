"""ping_service: which HTTP answers count as the service being up."""
import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import main


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(int(self.path.strip("/")))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def base():
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def probe(url):
    service = {"name": "x", "url": url, "online": None, "latency": None}
    asyncio.run(main.ping_service(service))
    return service


@pytest.mark.parametrize("code", [200, 302, 401, 403, 404, 500, 503])
def test_an_answer_from_the_service_is_up(base, code):
    assert probe(f"{base}/{code}")["online"] is True


@pytest.mark.parametrize("code", [502, 504])
def test_a_proxy_that_cannot_reach_the_service_is_down(base, code):
    service = probe(f"{base}/{code}")
    assert service["online"] is False
    assert service["latency"] == 0.0
