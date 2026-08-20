"""Cache keys and their mapping onto the on-disk folder structure."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, quote, urlsplit

#: Directory name used when a URL has no path (``https://example.com``).
ROOT_SEGMENT = "_root"

#: Segments longer than this are truncated and given a short hash suffix.
MAX_SEGMENT_LEN = 96

#: Length of the hex digest used for variant keys and truncated segments.
HASH_LEN = 6

#: Suffix of every stored response file.
RESPONSE_SUFFIX = ".response.http"

DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}

#: Segment names that a filesystem would misread, and what we store instead.
_RESERVED_SEGMENTS = {"": "_empty", ".": "_dot", "..": "_dotdot"}


def _digest(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:HASH_LEN]


def escape_segment(segment: str) -> str:
    """Make one URL path segment safe as a directory name.

    Percent-escapes separators and characters that are reserved on common
    filesystems, and truncates over-long segments with a hash suffix.
    """
    escaped = quote(segment, safe="")
    if escaped in _RESERVED_SEGMENTS:
        return _RESERVED_SEGMENTS[escaped]
    if len(escaped) > MAX_SEGMENT_LEN:
        escaped = f"{escaped[: MAX_SEGMENT_LEN - HASH_LEN - 1]}-{_digest(segment)}"
    return escaped


def escape_host(host: str) -> str:
    """Normalise a host (lowercase, keep an explicit non-default port) for use as a folder."""
    return quote(host.strip().lower(), safe=":[]")


def normalise_path(path: str) -> str:
    """Collapse empty segments so ``/v1/users/`` and ``/v1/users`` are one key."""
    segments = [segment for segment in path.split("/") if segment]
    return "/" + "/".join(segments)


def host_of(url: str) -> str:
    """The ``host[:port]`` a URL maps to, with default ports dropped."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if ":" in host:  # IPv6 literals keep their brackets on disk
        host = f"[{host}]"
    port = parts.port
    if port is not None and port != DEFAULT_PORTS.get((parts.scheme or "http").lower()):
        host = f"{host}:{port}"
    return escape_host(host)


def parse_query(url: str) -> dict[str, list[str]]:
    """Query parameters of a URL, blanks included."""
    return parse_qs(urlsplit(url).query, keep_blank_values=True)


@dataclass(frozen=True)
class VaryRules:
    """Which query parameters and headers participate in the cache key."""

    query: tuple[str, ...] = ()
    headers: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return not (self.query or self.headers)

    def select(self, query: dict[str, list[str]], headers: dict[str, str]) -> dict[str, object]:
        """Return the subset of values this rule varies on, normalised for hashing.

        Header names are matched case-insensitively; missing values are recorded as
        ``None`` so "no header" and "empty header" hash differently.
        """
        lowered = {name.lower(): value for name, value in headers.items()}
        return {
            "query": {name: query.get(name) for name in sorted(self.query)},
            "headers": {name.lower(): lowered.get(name.lower()) for name in sorted(self.headers)},
        }

    def variant_hash(self, query: dict[str, list[str]], headers: dict[str, str]) -> str:
        """Short stable digest of :meth:`select`'s output. Empty string if no rules."""
        if self.is_empty():
            return ""
        return _digest(json.dumps(self.select(query, headers), sort_keys=True))


@dataclass(frozen=True)
class CacheKey:
    """Identifies one stored response.

    ``variant`` is empty for the default key (method + host + path) and is a short
    hash of the varied query/header values when a ``cacheconfig.json`` applies.
    """

    method: str
    host: str
    path: str
    variant: str = ""

    @classmethod
    def from_request(
        cls,
        method: str,
        url: str,
        query: dict[str, list[str]] | None = None,
        headers: dict[str, str] | None = None,
        vary: VaryRules | None = None,
    ) -> "CacheKey":
        """Build a key, applying ``vary`` to derive the variant (if any)."""
        if query is None:
            query = parse_query(url)
        variant = vary.variant_hash(query, headers or {}) if vary else ""
        return cls(
            method=method.upper(),
            host=host_of(url),
            path=normalise_path(urlsplit(url).path),
            variant=variant,
        )

    @property
    def directory(self) -> PurePosixPath:
        """Relative directory for this key: ``<host>/<escaped path segments>``."""
        segments = [escape_segment(segment) for segment in self.path.split("/") if segment]
        return PurePosixPath(self.host, *(segments or [ROOT_SEGMENT]))

    @property
    def filename(self) -> str:
        """``GET.response.http`` or ``GET.<variant>.response.http``."""
        variant = f".{self.variant}" if self.variant else ""
        return f"{self.method}{variant}{RESPONSE_SUFFIX}"

    def path_in(self, root: Path) -> Path:
        """Absolute path of the ``.response.http`` file under ``root``."""
        return Path(root, self.directory, self.filename)
