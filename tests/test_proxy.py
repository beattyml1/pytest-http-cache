"""Proxy lifecycle, mode helpers, and the environment handed to client libraries."""

from __future__ import annotations

import socket

import pytest

from pytest_http_cache.config import HttpCacheMode, HttpCacheSettings
from pytest_http_cache.env import CA_ENV_VARS, PROXY_ENV_VARS, is_installed, proxy_environ
from pytest_http_cache.proxy import CacheProxy, mode_allows_record, mode_allows_replay
from pytest_http_cache.store import HttpCacheStore

from .conftest import requires_mitmproxy


@pytest.mark.parametrize(
    "mode,replay,record",
    [
        (HttpCacheMode.AUTO, True, True),
        (HttpCacheMode.RECORD, False, True),
        (HttpCacheMode.REPLAY, True, False),
        (HttpCacheMode.REFRESH, False, True),
        (HttpCacheMode.OFF, False, False),
    ],
)
def test_mode_capabilities(mode, replay, record):
    assert mode_allows_replay(mode) is replay
    assert mode_allows_record(mode) is record


def test_is_installed_without_importing():
    assert is_installed("json")
    assert not is_installed("definitely_not_a_real_module_xyz")


@requires_mitmproxy
class TestLifecycle:
    @pytest.fixture
    def proxy(self, cache_root):
        proxy = CacheProxy(HttpCacheStore(cache_root), HttpCacheSettings(cache_dir=cache_root))
        yield proxy
        proxy.stop()

    def test_start_returns_a_listening_handle(self, proxy):
        handle = proxy.start()
        assert handle.port > 0
        assert handle.url == f"http://{handle.host}:{handle.port}"
        with socket.create_connection((handle.host, handle.port), timeout=5):
            pass

    def test_ca_certificate_is_available(self, proxy):
        handle = proxy.start()
        assert handle.ca_cert.exists()
        assert handle.ca_cert.read_text().startswith("-----BEGIN CERTIFICATE-----")

    def test_stop_is_idempotent(self, proxy):
        proxy.start()
        proxy.stop()
        proxy.stop()

    def test_context_manager_stops_the_proxy(self, cache_root):
        proxy = CacheProxy(HttpCacheStore(cache_root), HttpCacheSettings())
        with proxy as handle:
            host, port = handle.host, handle.port
        with pytest.raises(OSError):
            socket.create_connection((host, port), timeout=1)


@requires_mitmproxy
class TestProxyEnviron:
    @pytest.fixture
    def handle(self, cache_root):
        proxy = CacheProxy(HttpCacheStore(cache_root), HttpCacheSettings())
        with proxy as handle:
            yield handle

    def test_sets_proxy_and_ca_variables(self, handle):
        env = proxy_environ(handle)
        assert all(env[name] == handle.url for name in PROXY_ENV_VARS)
        assert all(env[name] == str(handle.ca_cert) for name in CA_ENV_VARS)

    def test_no_proxy_entries_are_passed_through(self, handle):
        env = proxy_environ(handle, no_proxy=["localhost", "127.0.0.1"])
        assert "localhost" in env["NO_PROXY"]
        assert "127.0.0.1" in env["NO_PROXY"]
