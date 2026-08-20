"""Settings, modes, and the local-host rule."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path

#: Hosts treated as "local" and excluded from the cache unless ``cache_local`` is set.
LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]"})

DEFAULT_CACHE_DIR = ".http-cache"


class HttpCacheMode(str, Enum):
    """How the proxy treats a request."""

    AUTO = "auto"  # replay hits, record misses
    RECORD = "record"  # always talk upstream, always store
    REPLAY = "replay"  # replay hits, a miss is an error
    REFRESH = "refresh"  # like record, but the existing entry is overwritten
    OFF = "off"  # pass through, store nothing


def strip_port(host: str) -> str:
    """``example.com:8443`` -> ``example.com``; IPv6 literals keep their address."""
    name = host.strip().lower()
    if name.startswith("["):  # [::1] or [::1]:8000
        end = name.find("]")
        if end != -1:
            return name[1:end]
    if name.count(":") == 1:  # host:port, never a bare IPv6 address
        return name.split(":", 1)[0]
    return name


def is_local_host(host: str) -> bool:
    """True if ``host`` (with or without a port) is a loopback/any address."""
    if not host:
        return False
    name = strip_port(host)
    return name in LOCAL_HOSTS or name.startswith("127.")


@dataclass(frozen=True)
class HttpCacheSettings:
    """Resolved configuration for a session or a single test."""

    cache_dir: Path = Path(DEFAULT_CACHE_DIR)
    mode: HttpCacheMode = HttpCacheMode.AUTO
    cache_local: bool = False
    #: Extra hosts that are never cached.
    exclude_hosts: frozenset[str] = field(default_factory=frozenset)

    def merged(self, **overrides: object) -> "HttpCacheSettings":
        """Return a copy with ``overrides`` applied, ignoring ``None`` values.

        Used to fold ``@pytest.mark.http_cache(...)`` onto the session settings.
        """
        changes: dict[str, object] = {}
        for name, value in overrides.items():
            if value is None:
                continue
            if name == "mode":
                value = HttpCacheMode(value)
            elif name == "cache_dir":
                value = Path(value)  # type: ignore[arg-type]
            elif name == "cache_local":
                value = bool(value)
            elif name == "exclude_hosts":
                value = frozenset(value)  # type: ignore[call-overload]
            changes[name] = value
        return replace(self, **changes) if changes else self

    def should_cache(self, host: str) -> bool:
        """False for local hosts (unless ``cache_local``) and for ``exclude_hosts``."""
        name = strip_port(host)
        excluded = {strip_port(excluded) for excluded in self.exclude_hosts}
        if name in excluded or host.strip().lower() in excluded:
            return False
        if is_local_host(host) and not self.cache_local:
            return False
        return True
