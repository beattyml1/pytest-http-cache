"""Shared fixtures: a real upstream server and a scratch cache root.

The suite deliberately does not load the plugin into its own session (see ``addopts``
in ``pyproject.toml``); end-to-end tests run it in a sub-session via ``pytester``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import pytest

from pytest_http_cache.proxy import CA_DIR_ENV_VAR

pytest_plugins = ["pytester"]


def has(module: str) -> bool:
    return importlib.util.find_spec(module) is not None


requires_httpx = pytest.mark.skipif(not has("httpx"), reason="httpx not installed")
requires_requests = pytest.mark.skipif(not has("requests"), reason="requests not installed")
requires_aiohttp = pytest.mark.skipif(not has("aiohttp"), reason="aiohttp not installed")
requires_mitmproxy = pytest.mark.skipif(not has("mitmproxy"), reason="mitmproxy not installed")


@pytest.fixture(scope="session", autouse=True)
def _shared_ca(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Generate the proxy CA once for the whole suite, outside the user's home."""
    ca_dir = tmp_path_factory.mktemp("http-cache-ca")
    previous = os.environ.get(CA_DIR_ENV_VAR)
    os.environ[CA_DIR_ENV_VAR] = str(ca_dir)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(CA_DIR_ENV_VAR, None)
        else:
            os.environ[CA_DIR_ENV_VAR] = previous


@dataclass
class Upstream:
    """A local HTTP server that counts hits and echoes what it received."""

    url: str
    hits: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.hits)


class _Handler(BaseHTTPRequestHandler):
    upstream: Upstream
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        self.upstream.hits.append(self.path)
        payload = json.dumps(
            {
                "path": self.path,
                "n": self.upstream.count,
                "lang": self.headers.get("Accept-Language", ""),
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Upstream-Hit", str(self.upstream.count))
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def upstream() -> Iterator[Upstream]:
    """A throwaway HTTP server on 127.0.0.1 with an ephemeral port."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    state = Upstream(url=f"http://127.0.0.1:{server.server_address[1]}")
    _Handler.upstream = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def cache_root(tmp_path: Path) -> Path:
    root = tmp_path / ".http-cache"
    root.mkdir()
    return root
