"""pytest plugin entry point: options, proxy lifecycle, fixtures, marker."""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

import pytest

from .api import HttpCache
from .config import DEFAULT_CACHE_DIR, LOCAL_HOSTS, HttpCacheMode, HttpCacheSettings
from .env import NO_BYPASS, NO_PROXY_ENV_VARS, patched_clients, patched_environ, proxy_environ
from .proxy import CacheProxy, ProxyHandle
from .store import HttpCacheStore

MARKER_NAME = "http_cache"


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register ``--http-cache-*`` flags and the matching ini options."""
    group = parser.getgroup("http-cache")
    group.addoption("--http-cache-mode", default=None, help="auto|record|replay|refresh|off")
    group.addoption(
        "--http-cache-clear",
        nargs="?",
        const="",
        default=None,
        metavar="URL_PATTERN",
        help="Clear the whole cache, or the subtree matching URL_PATTERN, before the run.",
    )
    group.addoption("--http-cache-dir", default=None, help=f"Cache root (default {DEFAULT_CACHE_DIR})")
    group.addoption(
        "--http-cache-local",
        action="store_true",
        default=None,
        help="Also cache localhost / 127.0.0.1 / 0.0.0.0 traffic.",
    )
    parser.addini("http_cache_dir", "Cache root directory.", default=DEFAULT_CACHE_DIR)
    parser.addini("http_cache_mode", "auto|record|replay|refresh|off", default="auto")
    parser.addini("http_cache_local", "Cache local-host traffic.", type="bool", default=False)
    parser.addini("http_cache_exclude_hosts", "Hosts never cached.", type="args", default=[])


def pytest_configure(config: pytest.Config) -> None:
    """Register the marker.

    Settings are resolved lazily by the fixtures, and the proxy only starts when a test
    actually runs, so importing the plugin never costs anything.
    """
    config.addinivalue_line(
        "markers",
        f"{MARKER_NAME}(mode=..., local=..., dir=...): override cache settings for a test.",
    )


def pytest_sessionstart(session: pytest.Session) -> None:
    """Honour ``--http-cache-clear`` before any test runs; a no-op without the flag."""
    pattern = session.config.getoption("--http-cache-clear")
    if pattern is None:
        return
    settings = resolve_settings(session.config)
    HttpCacheStore(settings.cache_dir).clear(pattern or None)


def resolve_settings(config: pytest.Config) -> HttpCacheSettings:
    """Fold ini options and CLI flags into one :class:`HttpCacheSettings`."""
    cache_dir = config.getoption("--http-cache-dir") or config.getini("http_cache_dir")
    mode = config.getoption("--http-cache-mode") or config.getini("http_cache_mode") or "auto"
    try:
        mode = HttpCacheMode(str(mode).lower())
    except ValueError as exc:
        raise pytest.UsageError(
            f"invalid http cache mode {mode!r}: expected one of "
            + ", ".join(member.value for member in HttpCacheMode)
        ) from exc
    cache_local = config.getoption("--http-cache-local")
    if cache_local is None:
        cache_local = bool(config.getini("http_cache_local"))
    return HttpCacheSettings(
        cache_dir=_absolute(cache_dir or DEFAULT_CACHE_DIR, config),
        mode=mode,
        cache_local=cache_local,
        exclude_hosts=frozenset(config.getini("http_cache_exclude_hosts") or ()),
    )


def settings_for_item(item: pytest.Item, base: HttpCacheSettings) -> HttpCacheSettings:
    """Apply an item's ``@pytest.mark.http_cache(...)`` on top of the session settings."""
    marker = item.get_closest_marker(MARKER_NAME)
    if marker is None:
        return base
    overrides: dict[str, object] = {
        "mode": marker.kwargs.get("mode"),
        "cache_local": marker.kwargs.get("local"),
        "exclude_hosts": marker.kwargs.get("exclude_hosts"),
    }
    directory = marker.kwargs.get("dir")
    if directory is not None:
        overrides["cache_dir"] = _absolute(directory, item.config)
    return base.merged(**overrides)


def _absolute(directory: str | Path, config: pytest.Config) -> Path:
    path = Path(directory)
    return path if path.is_absolute() else Path(config.rootpath) / path


def _no_proxy(settings: HttpCacheSettings) -> list[str] | None:
    """Local hosts bypass the proxy entirely unless they are being cached.

    IPv6 literals are left out: clients parse each entry as a URL authority and httpx
    rejects ``::1`` and ``[::1]`` alike. Local IPv6 traffic therefore takes a proxy hop,
    where the addon still refuses to cache it.
    """
    if settings.cache_local:
        return None
    return sorted(host for host in LOCAL_HOSTS if ":" not in host)


@pytest.fixture(scope="session")
def http_cache_settings(pytestconfig: pytest.Config) -> HttpCacheSettings:
    """Session-wide resolved settings."""
    return resolve_settings(pytestconfig)


@pytest.fixture(scope="session")
def http_cache_proxy(http_cache_settings: HttpCacheSettings) -> Iterator[ProxyHandle]:
    """Start the proxy once per session and tear it down at the end."""
    proxy = CacheProxy(HttpCacheStore(http_cache_settings.cache_dir), http_cache_settings)
    handle = proxy.start()
    try:
        yield handle
    finally:
        proxy.stop()


@pytest.fixture(scope="session")
def _http_cache_env(
    http_cache_settings: HttpCacheSettings, http_cache_proxy: ProxyHandle
) -> Iterator[None]:
    """Export proxy/CA environment variables and apply client shims for the session."""
    environ = proxy_environ(http_cache_proxy, no_proxy=_no_proxy(http_cache_settings))
    with patched_environ(environ), patched_clients(http_cache_proxy):
        yield


@pytest.fixture(autouse=True)
def _http_cache_control(request: pytest.FixtureRequest) -> Iterator[HttpCache]:
    """Route this test's traffic through the proxy and apply its marker overrides.

    Autouse so that caching simply happens; the proxy is only started once a test needs
    it, and ``http_cache_mode = off`` skips it entirely.
    """
    session_settings: HttpCacheSettings = request.getfixturevalue("http_cache_settings")
    settings = settings_for_item(request.node, session_settings)
    if settings.mode is HttpCacheMode.OFF:
        yield HttpCache(HttpCacheStore(settings.cache_dir), settings)
        return

    handle: ProxyHandle = request.getfixturevalue("http_cache_proxy")
    request.getfixturevalue("_http_cache_env")
    addon = handle.addon
    store = (
        addon.store
        if addon.store.root == settings.cache_dir
        else HttpCacheStore(settings.cache_dir)
    )

    bypass = _no_proxy(settings)
    environ = {name: ",".join(bypass) if bypass else NO_BYPASS for name in NO_PROXY_ENV_VARS}
    previous_settings, previous_store = addon.settings, addon.store
    addon.settings, addon.store = settings, store
    try:
        with patched_environ(environ):
            yield HttpCache(store, settings, addon)
    finally:
        addon.settings, addon.store = previous_settings, previous_store


@pytest.fixture
def http_cache(_http_cache_control: HttpCache) -> HttpCache:
    """Per-test control surface; the test's marker overrides are already applied."""
    return _http_cache_control
