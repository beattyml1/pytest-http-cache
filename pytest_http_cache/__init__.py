"""pytest-http-cache: record and replay real HTTP traffic through a local proxy."""

from .api import HttpCache
from .cacheconfig import CACHECONFIG_NAME, CacheConfig
from .config import DEFAULT_CACHE_DIR, LOCAL_HOSTS, HttpCacheMode, HttpCacheSettings
from .key import CacheKey, VaryRules
from .proxy import CacheProxy, ProxyHandle
from .store import CorruptEntry, HttpCacheStore, StoredResponse

__all__ = [
    "CACHECONFIG_NAME",
    "DEFAULT_CACHE_DIR",
    "LOCAL_HOSTS",
    "CacheConfig",
    "CacheKey",
    "CacheProxy",
    "CorruptEntry",
    "HttpCache",
    "HttpCacheMode",
    "HttpCacheSettings",
    "HttpCacheStore",
    "ProxyHandle",
    "StoredResponse",
    "VaryRules",
]

__version__ = "0.1.0"
