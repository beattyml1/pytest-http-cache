"""Record/replay proxy built on mitmproxy.

Client libraries keep using their own HTTP stacks and their own proxy support; this
addon short-circuits requests that are already cached and records the ones that are not.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .config import HttpCacheMode, HttpCacheSettings
from .key import CacheKey, parse_query
from .store import HttpCacheStore, StoredResponse

#: Where the generated CA lives by default. Stable across runs so it is created once.
DEFAULT_CA_DIR = Path.home() / ".cache" / "pytest-http-cache" / "ca"

#: Overrides :data:`DEFAULT_CA_DIR`, for hermetic or read-only-home environments.
CA_DIR_ENV_VAR = "PYTEST_HTTP_CACHE_CA_DIR"

CA_CERT_NAME = "mitmproxy-ca-cert.pem"

#: Seconds to wait for the proxy to bind and, later, to shut down.
START_TIMEOUT = 30.0
STOP_TIMEOUT = 10.0

#: Status used to fail a request that has no recording while in replay mode.
REPLAY_MISS_STATUS = 599

#: Headers that describe one hop and must not be replayed from disk.
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

_REPLAY_MODES = {HttpCacheMode.AUTO, HttpCacheMode.REPLAY}
_RECORD_MODES = {HttpCacheMode.AUTO, HttpCacheMode.RECORD, HttpCacheMode.REFRESH}


def mode_allows_replay(mode: HttpCacheMode) -> bool:
    return mode in _REPLAY_MODES


def mode_allows_record(mode: HttpCacheMode) -> bool:
    return mode in _RECORD_MODES


@contextmanager
def _collect_startup_errors() -> "Iterator[list[str]]":
    """Capture messages mitmproxy logs at ERROR level while the proxy comes up."""
    messages: list[str] = []

    class Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    handler = Collector(logging.ERROR)
    logger = logging.getLogger("mitmproxy")
    logger.addHandler(handler)
    try:
        yield messages
    finally:
        logger.removeHandler(handler)


def default_ca_dir() -> Path:
    """The CA directory to use, honouring :data:`CA_DIR_ENV_VAR`."""
    return Path(os.environ.get(CA_DIR_ENV_VAR) or DEFAULT_CA_DIR)


class CacheAddon:
    """mitmproxy addon implementing the record/replay logic.

    ``settings`` and ``store`` are plain attributes so a per-test marker can retune the
    running proxy without restarting it.
    """

    def __init__(self, store: HttpCacheStore, settings: HttpCacheSettings) -> None:
        self.store = store
        self.settings = settings
        self.hits = 0
        self.misses = 0

    # -- mitmproxy hooks --------------------------------------------------
    def request(self, flow: Any) -> None:
        """Serve from the store when possible, otherwise let the request go upstream."""
        if flow.response is not None or not self._cacheable(flow):
            return
        settings = self.settings
        key, _ = self.key_for(flow)
        if mode_allows_replay(settings.mode):
            stored = self.store.get(key)
            if stored is not None:
                self.hits += 1
                flow.metadata["http_cache"] = "hit"
                self.apply_stored(flow, stored)
                return
            if settings.mode is HttpCacheMode.REPLAY:
                self.misses += 1
                flow.metadata["http_cache"] = "replay-miss"
                flow.response = self._replay_miss_response(flow)
                return
        self.misses += 1
        flow.metadata["http_cache"] = "record" if mode_allows_record(settings.mode) else "pass"

    def response(self, flow: Any) -> None:
        """Store a freshly fetched response unless it came from the cache or is excluded."""
        if flow.metadata.get("http_cache") != "record":
            return
        if not mode_allows_record(self.settings.mode) or not self._storable(flow):
            return
        key, variant_values = self.key_for(flow)
        self.store.put(key, self.to_stored(flow), variant_values)

    # -- key derivation ---------------------------------------------------
    def key_for(self, flow: Any) -> tuple[CacheKey, dict | None]:
        """The :class:`CacheKey` for a flow, plus the varied values behind its variant."""
        request = flow.request
        url = request.url
        headers = {name: value for name, value in request.headers.items()}
        rules = self.store.vary_rules_for(CacheKey.from_request(request.method, url))
        key = CacheKey.from_request(request.method, url, headers=headers, vary=rules)
        if rules.is_empty():
            return key, None
        return key, rules.select(parse_query(url), headers)

    # -- flow <-> stored response -----------------------------------------
    @staticmethod
    def to_stored(flow: Any) -> StoredResponse:
        response = flow.response
        body = response.raw_content or b""
        headers = [
            (name.decode("latin-1"), value.decode("latin-1"))
            for name, value in response.headers.fields
            if name.decode("latin-1").lower() not in HOP_BY_HOP
        ]
        if not any(name.lower() == "content-length" for name, _ in headers):
            headers.append(("Content-Length", str(len(body))))
        return StoredResponse(
            status=response.status_code,
            reason=response.reason or "",
            headers=headers,
            body=body,
            http_version=response.http_version or "HTTP/1.1",
        )

    @staticmethod
    def apply_stored(flow: Any, stored: StoredResponse) -> None:
        """Attach a stored response to the flow so mitmproxy answers without an upstream call."""
        from mitmproxy import http

        fields = [
            (name.encode("latin-1"), value.encode("latin-1"))
            for name, value in stored.headers
            if name.lower() not in HOP_BY_HOP
        ]
        now = time.time()
        # Built directly rather than via Response.make so the body is replayed byte for
        # byte: assigning `.content` would re-apply the stored content-encoding.
        flow.response = http.Response(
            stored.http_version.encode("latin-1"),
            stored.status,
            stored.reason.encode("latin-1"),
            http.Headers(fields),
            stored.body,
            None,
            now,
            now,
        )

    # -- internals --------------------------------------------------------
    def _cacheable(self, flow: Any) -> bool:
        if self.settings.mode is HttpCacheMode.OFF:
            return False
        if flow.request.headers.get("upgrade", "").lower() == "websocket":
            return False
        return self.settings.should_cache(flow.request.host)

    def _storable(self, flow: Any) -> bool:
        response = flow.response
        if response is None or response.raw_content is None:
            return False
        # Server-sent events are an open stream, not a document worth replaying.
        return not response.headers.get("content-type", "").startswith("text/event-stream")

    def _replay_miss_response(self, flow: Any) -> Any:
        from mitmproxy import http

        message = (
            f"pytest-http-cache: no cached response for "
            f"{flow.request.method} {flow.request.pretty_url} (mode=replay)"
        )
        return http.Response.make(
            REPLAY_MISS_STATUS,
            message.encode("utf-8"),
            {"Content-Type": "text/plain; charset=utf-8", "X-Http-Cache": "replay-miss"},
        )


@dataclass
class ProxyHandle:
    """A running proxy: where to point clients and which CA to trust."""

    host: str
    port: int
    ca_cert: Path
    addon: CacheAddon

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"


class CacheProxy:
    """Owns the mitmproxy master running on a background asyncio thread."""

    def __init__(
        self,
        store: HttpCacheStore,
        settings: HttpCacheSettings,
        ca_dir: Path | None = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.ca_dir = Path(ca_dir) if ca_dir else default_ca_dir()
        self.addon = CacheAddon(store, settings)
        self.handle: ProxyHandle | None = None
        self._master: Any = None
        self._thread: threading.Thread | None = None

    def start(self, host: str = "127.0.0.1", port: int = 0) -> ProxyHandle:
        """Start the proxy (ephemeral port by default) and wait until it accepts connections."""
        if self.handle is not None:
            return self.handle
        self.ca_dir.mkdir(parents=True, exist_ok=True)
        ready = threading.Event()
        outcome: dict[str, Any] = {}

        self._thread = threading.Thread(
            target=self._run,
            args=(host, port, ready, outcome),
            name="pytest-http-cache-proxy",
            daemon=True,
        )
        self._thread.start()
        if not ready.wait(START_TIMEOUT):
            self.stop()
            raise RuntimeError(f"proxy did not start within {START_TIMEOUT:.0f}s")
        if "error" in outcome:
            self.stop()
            raise RuntimeError(f"proxy failed to start: {outcome['error']}") from outcome["error"]
        address = outcome["address"]
        self.handle = ProxyHandle(
            host=address[0], port=address[1], ca_cert=self.ca_dir / CA_CERT_NAME, addon=self.addon
        )
        return self.handle

    def stop(self) -> None:
        """Shut the proxy down and join its thread; safe to call twice."""
        master, thread = self._master, self._thread
        self._master = self._thread = self.handle = None
        if master is not None:
            self._close_listeners(master)
            try:
                master.shutdown()
            except RuntimeError:  # pragma: no cover - loop already gone
                pass
        if thread is not None:
            thread.join(STOP_TIMEOUT)

    @staticmethod
    def _close_listeners(master: Any) -> None:
        """Free the listening socket.

        mitmproxy expects the process to exit after a shutdown and so never closes its
        servers; in a long-lived pytest process that would leak a listener per session.
        Asking the proxyserver addon for an empty set of modes stops every instance.
        """
        proxyserver = master.addons.get("proxyserver")
        if proxyserver is None:  # pragma: no cover - always present in practice
            return
        try:
            pending = asyncio.run_coroutine_threadsafe(
                proxyserver.servers.update([]), master.event_loop
            )
            pending.result(STOP_TIMEOUT)
        except (RuntimeError, asyncio.TimeoutError, asyncio.CancelledError):  # pragma: no cover
            pass

    def __enter__(self) -> ProxyHandle:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # -- internals --------------------------------------------------------
    def _run(self, host: str, port: int, ready: threading.Event, outcome: dict[str, Any]) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._serve(host, port, ready, outcome))
        except BaseException as exc:  # noqa: BLE001 - reported to the starting thread
            outcome.setdefault("error", exc)
        finally:
            ready.set()
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                asyncio.set_event_loop(None)
                loop.close()

    async def _serve(
        self, host: str, port: int, ready: threading.Event, outcome: dict[str, Any]
    ) -> None:
        from mitmproxy import addons as mitm_addons
        from mitmproxy import master as mitm_master
        from mitmproxy import options as mitm_options

        opts = mitm_options.Options()
        opts.update(
            listen_host=host,
            listen_port=port,
            mode=["regular"],
            confdir=str(self.ca_dir),
        )
        master = mitm_master.Master(opts, event_loop=asyncio.get_running_loop(), with_termlog=False)
        master.addons.add(*mitm_addons.default_addons())
        master.addons.add(self.addon)
        self._master = master

        serving = asyncio.ensure_future(master.run())
        proxyserver = master.addons.get("proxyserver")
        deadline = time.monotonic() + START_TIMEOUT
        # mitmproxy reports a failed bind by logging rather than by raising, so watch its
        # log to fail in milliseconds instead of waiting out the timeout.
        with _collect_startup_errors() as logged:
            while not serving.done() and not logged and time.monotonic() < deadline:
                addresses = proxyserver.listen_addrs()
                if addresses:
                    outcome["address"] = (addresses[0][0], addresses[0][1])
                    break
                await asyncio.sleep(0.01)
        if "address" not in outcome:
            if logged:
                outcome["error"] = RuntimeError(logged[0])
            elif serving.done():
                outcome["error"] = serving.exception() or RuntimeError("proxy exited at startup")
            else:
                outcome["error"] = RuntimeError(f"proxy never bound a port in {START_TIMEOUT:.0f}s")
        ready.set()
        await serving
