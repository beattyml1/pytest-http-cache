"""The object handed to tests by the ``http_cache`` fixture."""

from __future__ import annotations

from pathlib import Path

from .config import HttpCacheMode, HttpCacheSettings
from .key import CacheKey, VaryRules
from .proxy import CacheAddon
from .store import HttpCacheStore


class HttpCache:
    """Test-facing control surface for the cache."""

    def __init__(
        self,
        store: HttpCacheStore,
        settings: HttpCacheSettings,
        addon: CacheAddon | None = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.addon = addon

    @property
    def root(self) -> Path:
        return self.store.root

    @property
    def mode(self) -> HttpCacheMode:
        return self.settings.mode

    def clear(self, url_pattern: str | None = None) -> int:
        """Delete everything, or just the subtree matching ``url_pattern``.

        Returns the number of stored responses removed.
        """
        return self.store.clear(url_pattern)

    def vary(
        self,
        url: str,
        query: list[str] | None = None,
        headers: list[str] | None = None,
        method: str = "GET",
    ) -> VaryRules:
        """Write vary rules into the ``cacheconfig.json`` for ``url``'s directory.

        Intended to be called after a first run, once the folder exists. Existing entries
        recorded under the old rules stay on disk and are ignored until they match again.
        """
        key = CacheKey.from_request(method, url)
        config = self.store.config_for(key)
        config.vary = VaryRules(query=tuple(query or ()), headers=tuple(headers or ()))
        config.save(self.root / key.directory)
        return config.vary

    def path_for(self, url: str, method: str = "GET") -> Path:
        """Where the response for ``url`` would live. Useful for assertions."""
        return self._key(url, method).path_in(self.root)

    def has(self, url: str, method: str = "GET") -> bool:
        """True if a response for ``url`` is currently cached."""
        return self.store.get(self._key(url, method)) is not None

    @property
    def hits(self) -> int:
        """Cache hits served so far in this session."""
        return self.addon.hits if self.addon else 0

    @property
    def misses(self) -> int:
        """Requests that went upstream so far in this session."""
        return self.addon.misses if self.addon else 0

    def _key(self, url: str, method: str) -> CacheKey:
        provisional = CacheKey.from_request(method, url)
        rules = self.store.vary_rules_for(provisional)
        return CacheKey.from_request(method, url, vary=rules) if not rules.is_empty() else provisional

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"HttpCache(root={str(self.root)!r}, mode={self.mode.value!r})"
