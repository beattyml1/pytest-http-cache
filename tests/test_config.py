"""Settings resolution, the local-host rule, and cacheconfig.json handling."""

from __future__ import annotations

import json

import pytest

from pytest_http_cache.cacheconfig import CACHECONFIG_NAME, CacheConfig
from pytest_http_cache.config import HttpCacheMode, HttpCacheSettings, is_local_host
from pytest_http_cache.key import VaryRules


@pytest.mark.parametrize(
    "host", ["localhost", "127.0.0.1", "0.0.0.0", "::1", "localhost:8000", "127.0.0.1:5432"]
)
def test_local_hosts_are_recognised(host):
    assert is_local_host(host)


@pytest.mark.parametrize("host", ["example.com", "api.example.com", "10.0.0.5", "localhost.evil.com"])
def test_remote_hosts_are_not_local(host):
    assert not is_local_host(host)


class TestShouldCache:
    def test_local_is_skipped_by_default(self):
        assert not HttpCacheSettings().should_cache("127.0.0.1:8000")

    def test_local_is_cached_when_enabled(self):
        assert HttpCacheSettings(cache_local=True).should_cache("127.0.0.1:8000")

    def test_remote_is_always_cached(self):
        assert HttpCacheSettings().should_cache("api.example.com")

    def test_excluded_hosts_are_never_cached(self):
        settings = HttpCacheSettings(exclude_hosts=frozenset({"metrics.example.com"}))
        assert not settings.should_cache("metrics.example.com")


class TestMerged:
    def test_override_replaces_a_value(self):
        merged = HttpCacheSettings().merged(mode=HttpCacheMode.REPLAY)
        assert merged.mode is HttpCacheMode.REPLAY

    def test_none_leaves_the_base_value_alone(self):
        base = HttpCacheSettings(cache_local=True)
        assert base.merged(cache_local=None).cache_local is True

    def test_merge_does_not_mutate_the_base(self):
        base = HttpCacheSettings()
        base.merged(mode=HttpCacheMode.OFF)
        assert base.mode is HttpCacheMode.AUTO


class TestCacheConfig:
    def test_missing_file_gives_empty_config(self, tmp_path):
        config = CacheConfig.load(tmp_path)
        assert config.vary.is_empty()
        assert config.variants == {}

    def test_malformed_file_gives_empty_config(self, tmp_path):
        (tmp_path / CACHECONFIG_NAME).write_text("{not json")
        assert CacheConfig.load(tmp_path).vary.is_empty()

    def test_save_then_load_round_trips(self, tmp_path):
        CacheConfig(vary=VaryRules(query=("page",), headers=("Accept-Language",))).save(tmp_path)
        loaded = CacheConfig.load(tmp_path)
        assert loaded.vary.query == ("page",)
        assert loaded.vary.headers == ("Accept-Language",)

    def test_saved_file_is_readable_json(self, tmp_path):
        CacheConfig(vary=VaryRules(query=("page",))).save(tmp_path)
        data = json.loads((tmp_path / CACHECONFIG_NAME).read_text())
        assert data["vary"]["query"] == ["page"]

    def test_hand_written_config_is_honoured(self, tmp_path):
        (tmp_path / CACHECONFIG_NAME).write_text(json.dumps({"vary": {"headers": ["X-Tenant"]}}))
        assert CacheConfig.load(tmp_path).vary.headers == ("X-Tenant",)

    def test_record_variant_is_persisted(self, tmp_path):
        config = CacheConfig(vary=VaryRules(query=("page",)))
        config.record_variant("a91f3c", {"query": {"page": ["2"]}})
        config.save(tmp_path)
        assert "a91f3c" in CacheConfig.load(tmp_path).variants
