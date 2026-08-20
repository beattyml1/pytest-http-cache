"""Filesystem-backed response store.

There is no index or database: every lookup is a path computation, so any file or
subtree may be deleted at any time and simply becomes a miss.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from .cacheconfig import CACHECONFIG_NAME, CacheConfig, write_atomically
from .key import RESPONSE_SUFFIX, CacheKey, VaryRules, escape_segment, host_of, normalise_path

HEADER_ENCODING = "latin-1"


@dataclass
class StoredResponse:
    """One recorded response, serialised as raw HTTP wire format."""

    status: int
    reason: str = ""
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""
    http_version: str = "HTTP/1.1"

    def to_wire(self) -> bytes:
        """Serialise as ``HTTP/1.1 200 OK\\r\\n<headers>\\r\\n\\r\\n<body>``."""
        lines = [f"{self.http_version} {self.status} {self.reason}".rstrip()]
        lines += [f"{name}: {value}" for name, value in self.headers]
        head = "\r\n".join(lines) + "\r\n\r\n"
        return head.encode(HEADER_ENCODING, "replace") + self.body

    @classmethod
    def from_wire(cls, data: bytes) -> "StoredResponse":
        """Parse :meth:`to_wire` output. Raises :class:`CorruptEntry` on garbage."""
        head, separator, body = data.partition(b"\r\n\r\n")
        if not separator:
            raise CorruptEntry("no header/body separator")
        lines = head.split(b"\r\n")
        status_parts = lines[0].split(None, 2)
        if len(status_parts) < 2 or not status_parts[0].startswith(b"HTTP/"):
            raise CorruptEntry(f"bad status line: {lines[0]!r}")
        try:
            status = int(status_parts[1])
        except ValueError as exc:
            raise CorruptEntry(f"bad status code: {status_parts[1]!r}") from exc
        headers = []
        for line in lines[1:]:
            name, colon, value = line.partition(b":")
            if not colon:
                raise CorruptEntry(f"bad header line: {line!r}")
            headers.append(
                (name.decode(HEADER_ENCODING).strip(), value.decode(HEADER_ENCODING).strip())
            )
        return cls(
            status=status,
            reason=status_parts[2].decode(HEADER_ENCODING) if len(status_parts) > 2 else "",
            headers=headers,
            body=body,
            http_version=status_parts[0].decode(HEADER_ENCODING),
        )

    def header(self, name: str) -> str | None:
        """Case-insensitive single-header lookup."""
        wanted = name.lower()
        for header, value in self.headers:
            if header.lower() == wanted:
                return value
        return None


class CorruptEntry(ValueError):
    """A ``.response.http`` file exists but cannot be parsed; treated as a miss."""


class HttpCacheStore:
    """Reads and writes ``<root>/<host>/<path...>/<METHOD>[.<variant>].response.http``."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        # Configs are cached for the lifetime of the store so that rules set during a
        # session take effect immediately; hand edits are picked up on the next run.
        self._configs: dict[str, CacheConfig] = {}

    # -- lookup -----------------------------------------------------------
    def vary_rules_for(self, key: CacheKey) -> VaryRules:
        """Vary rules that apply to ``key``'s directory (empty if no cacheconfig.json)."""
        return self.config_for(key).vary

    def get(self, key: CacheKey) -> StoredResponse | None:
        """Return the stored response, or ``None`` on miss / missing dir / corrupt file."""
        try:
            data = key.path_in(self.root).read_bytes()
        except OSError:
            return None
        try:
            return StoredResponse.from_wire(data)
        except CorruptEntry:
            return None

    def put(
        self, key: CacheKey, response: StoredResponse, variant_values: dict | None = None
    ) -> Path:
        """Write the entry atomically (temp file + ``os.replace``) and return its path.

        Creates parent directories, and records ``variant_values`` in the directory's
        ``cacheconfig.json`` when the key has a variant.
        """
        path = key.path_in(self.root)
        write_atomically(path, response.to_wire())
        if key.variant and variant_values is not None:
            config = self.config_for(key)
            config.record_variant(key.variant, variant_values)
            config.save(path.parent)
        return path

    def config_for(self, key: CacheKey) -> CacheConfig:
        """Load the ``cacheconfig.json`` governing ``key``."""
        return self.config_in(self.root / key.directory)

    def config_in(self, directory: Path) -> CacheConfig:
        """Load (and remember) the config for one directory."""
        cached = self._configs.get(str(directory))
        if cached is None:
            cached = CacheConfig.load(directory)
            self._configs[str(directory)] = cached
        return cached

    # -- maintenance ------------------------------------------------------
    def clear(self, url_pattern: str | None = None) -> int:
        """Delete cached entries and return how many ``.response.http`` files were removed.

        ``None`` clears everything under ``root``. Otherwise ``url_pattern`` is a URL
        prefix (``https://api.example.com/v1``) or a glob against the store-relative
        path (``api.example.com/v1/**``); matching subtrees are removed.
        """
        entries = self.entries()
        if url_pattern is None:
            doomed = entries
        elif "://" in url_pattern:
            prefix = self.relative_path_for_url(url_pattern)
            doomed = [entry for entry in entries if self._under(entry, prefix)]
        else:
            doomed = [entry for entry in entries if self._matches(entry, url_pattern)]

        for entry in doomed:
            entry.unlink(missing_ok=True)
        self._prune_empty_directories()
        self._configs.clear()
        return len(doomed)

    def entries(self) -> list[Path]:
        """Every ``*.response.http`` file under ``root``, sorted."""
        if not self.root.is_dir():
            return []
        return sorted(self.root.rglob(f"*{RESPONSE_SUFFIX}"))

    def relative_path_for_url(self, url: str) -> PurePosixPath:
        """Store-relative directory a URL prefix names, without the ``_root`` fallback."""
        path = normalise_path(urlsplit(url).path)
        segments = [escape_segment(segment) for segment in path.split("/") if segment]
        return PurePosixPath(host_of(url), *segments)

    # -- internals --------------------------------------------------------
    def _relative(self, entry: Path) -> PurePosixPath:
        return PurePosixPath(entry.relative_to(self.root).as_posix())

    def _under(self, entry: Path, prefix: PurePosixPath) -> bool:
        relative = self._relative(entry)
        return relative == prefix or prefix in relative.parents

    def _matches(self, entry: Path, pattern: str) -> bool:
        relative = str(self._relative(entry))
        parent = str(self._relative(entry.parent))
        return fnmatch(relative, pattern) or fnmatch(parent, pattern)

    def _prune_empty_directories(self) -> None:
        """Remove directories that no longer hold any response, config files included."""
        if not self.root.is_dir():
            return
        for directory in sorted(self.root.rglob("*"), key=lambda path: len(path.parts), reverse=True):
            if not directory.is_dir():
                continue
            if any(directory.rglob(f"*{RESPONSE_SUFFIX}")):
                continue
            leftovers = list(directory.iterdir())
            if all(item.name == CACHECONFIG_NAME for item in leftovers):
                for item in leftovers:
                    item.unlink(missing_ok=True)
                directory.rmdir()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"HttpCacheStore({str(self.root)!r})"
