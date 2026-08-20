"""Point client libraries at the proxy without importing or mocking them.

``httpx`` and ``requests`` honour ``HTTP_PROXY``/``HTTPS_PROXY`` and the CA-bundle
environment variables, so they need nothing else. ``aiohttp.ClientSession`` defaults to
``trust_env=False`` and caches its default SSL context, so it gets a thin shim that
flips that default and trusts the proxy CA — configuration, not response mocking.
"""

from __future__ import annotations

import importlib.util
import os
import ssl
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Callable, Iterator

from .proxy import ProxyHandle

PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
CA_ENV_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")
NO_PROXY_ENV_VARS = ("NO_PROXY", "no_proxy")

#: A host that matches nothing, used to keep clients on the env-var code path instead of
#: falling back to system proxy configuration when there is nothing to bypass.
NO_BYPASS = "pytest-http-cache.invalid"


def is_installed(module: str) -> bool:
    """True if ``module`` can be imported, without importing it."""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):  # pragma: no cover - broken/namespace packages
        return False


def proxy_environ(handle: ProxyHandle, no_proxy: list[str] | None = None) -> dict[str, str]:
    """The environment variables that route a process's HTTP traffic through ``handle``."""
    environ = {name: handle.url for name in PROXY_ENV_VARS}
    environ.update({name: str(handle.ca_cert) for name in CA_ENV_VARS})
    bypass = ",".join(no_proxy) if no_proxy else NO_BYPASS
    environ.update({name: bypass for name in NO_PROXY_ENV_VARS})
    return environ


@contextmanager
def patched_environ(environ: dict[str, str]) -> Iterator[None]:
    """Apply environment variables for the duration of the block, then restore them."""
    previous = {name: os.environ.get(name) for name in environ}
    os.environ.update(environ)
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@contextmanager
def patched_clients(handle: ProxyHandle) -> Iterator[None]:
    """Apply per-library shims for whichever libraries are installed, then undo them."""
    with ExitStack() as stack:
        undo = patch_aiohttp(handle.url, handle.ca_cert)
        stack.callback(undo)
        yield


def patch_aiohttp(proxy_url: str, ca_cert: Path) -> Callable[[], None]:
    """Default ``ClientSession(trust_env=True)`` and trust the proxy CA.

    Returns an undo callable. No-op if ``aiohttp`` is not installed.

    Two seams are needed: ``trust_env`` makes aiohttp read the proxy environment at all,
    and ``ssl=`` on each request replaces the default SSL context, which aiohttp builds
    once and caches — possibly before ``SSL_CERT_FILE`` was set.
    """
    if not is_installed("aiohttp"):
        return lambda: None

    import aiohttp

    session_cls = aiohttp.ClientSession
    original_init = session_cls.__init__
    original_request = session_cls._request

    context = ssl.create_default_context(cafile=str(ca_cert)) if ca_cert.exists() else None

    def __init__(self, *args, **kwargs):  # noqa: N807 - patching a dunder
        kwargs.setdefault("trust_env", True)
        original_init(self, *args, **kwargs)

    def _request(self, method, str_or_url, **kwargs):
        if context is not None:
            kwargs.setdefault("ssl", context)
        return original_request(self, method, str_or_url, **kwargs)

    session_cls.__init__ = __init__
    session_cls._request = _request

    def undo() -> None:
        session_cls.__init__ = original_init
        session_cls._request = original_request

    return undo
