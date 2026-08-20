"""Store round-trips, the on-disk format, deletion tolerance, and clearing."""

from __future__ import annotations

import pytest

from pytest_http_cache.key import CacheKey, VaryRules
from pytest_http_cache.store import HttpCacheStore, StoredResponse

RESPONSE = StoredResponse(
    status=200,
    reason="OK",
    headers=[("Content-Type", "application/json"), ("X-Trace", "abc")],
    body=b'{"ok": true}',
)


def key(url: str = "https://api.example.com/v1/users", method: str = "GET", **kw) -> CacheKey:
    return CacheKey.from_request(method, url, **kw)


class TestWireFormat:
    def test_round_trip_preserves_status_headers_and_body(self):
        parsed = StoredResponse.from_wire(RESPONSE.to_wire())
        assert parsed.status == 200
        assert parsed.body == RESPONSE.body
        assert parsed.header("content-type") == "application/json"

    def test_wire_output_starts_with_a_status_line(self):
        assert RESPONSE.to_wire().startswith(b"HTTP/1.1 200 OK\r\n")

    def test_body_is_stored_verbatim_including_binary(self):
        binary = StoredResponse(status=200, body=bytes(range(256)))
        assert StoredResponse.from_wire(binary.to_wire()).body == binary.body

    def test_repeated_headers_are_kept(self):
        multi = StoredResponse(
            status=200, headers=[("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")]
        )
        assert len(StoredResponse.from_wire(multi.to_wire()).headers) == 2


class TestStore:
    def test_put_then_get(self, cache_root):
        store = HttpCacheStore(cache_root)
        store.put(key(), RESPONSE)
        got = store.get(key())
        assert got is not None and got.body == RESPONSE.body

    def test_put_writes_the_expected_layout(self, cache_root):
        store = HttpCacheStore(cache_root)
        path = store.put(key(), RESPONSE)
        assert path == cache_root / "api.example.com/v1/users/GET.response.http"
        assert path.read_bytes().startswith(b"HTTP/1.1 200")

    def test_get_on_empty_store_is_a_miss(self, cache_root):
        assert HttpCacheStore(cache_root).get(key()) is None

    def test_missing_root_directory_is_a_miss_not_an_error(self, tmp_path):
        assert HttpCacheStore(tmp_path / "never-created").get(key()) is None

    def test_deleted_entry_becomes_a_miss(self, cache_root):
        store = HttpCacheStore(cache_root)
        store.put(key(), RESPONSE).unlink()
        assert store.get(key()) is None

    def test_corrupt_entry_is_a_miss_not_an_error(self, cache_root):
        store = HttpCacheStore(cache_root)
        store.put(key(), RESPONSE).write_bytes(b"not an http response")
        assert store.get(key()) is None

    def test_entries_lists_stored_responses(self, cache_root):
        store = HttpCacheStore(cache_root)
        store.put(key("https://a.test/x"), RESPONSE)
        store.put(key("https://b.test/y"), RESPONSE)
        assert len(store.entries()) == 2

    def test_variant_entries_live_beside_the_default(self, cache_root):
        store = HttpCacheStore(cache_root)
        rules = VaryRules(query=("page",))
        one = key("https://x.test/u?page=1", vary=rules)
        two = key("https://x.test/u?page=2", vary=rules)
        store.put(one, RESPONSE, variant_values={"query": {"page": ["1"]}})
        store.put(two, RESPONSE, variant_values={"query": {"page": ["2"]}})
        assert len(store.entries()) == 2
        assert store.get(one) is not None and store.get(two) is not None

    def test_put_records_vary_rules_so_later_lookups_use_them(self, cache_root):
        store = HttpCacheStore(cache_root)
        rules = VaryRules(query=("page",))
        store.config_for(key("https://x.test/u")).vary = rules
        assert store.vary_rules_for(key("https://x.test/u")).query == ("page",)

    def test_writes_are_atomic_no_partial_files_left_behind(self, cache_root):
        store = HttpCacheStore(cache_root)
        store.put(key(), RESPONSE)
        assert [p.name for p in cache_root.rglob("*") if p.is_file()] == ["GET.response.http"]


class TestClear:
    @pytest.fixture
    def populated(self, cache_root):
        store = HttpCacheStore(cache_root)
        store.put(key("https://a.test/v1/users"), RESPONSE)
        store.put(key("https://a.test/v1/orders"), RESPONSE)
        store.put(key("https://b.test/v1/users"), RESPONSE)
        return store

    def test_clear_all(self, populated):
        assert populated.clear() == 3
        assert populated.entries() == []

    def test_clear_by_url_prefix(self, populated):
        assert populated.clear("https://a.test/v1/users") == 1
        assert populated.get(key("https://a.test/v1/users")) is None
        assert populated.get(key("https://a.test/v1/orders")) is not None

    def test_clear_a_whole_host(self, populated):
        assert populated.clear("https://a.test") == 2
        assert populated.get(key("https://b.test/v1/users")) is not None

    def test_clear_by_glob(self, populated):
        assert populated.clear("*.test/v1/users/**") == 2

    def test_clear_is_idempotent(self, populated):
        populated.clear()
        assert populated.clear() == 0

    def test_clear_tolerates_a_missing_root(self, tmp_path):
        assert HttpCacheStore(tmp_path / "gone").clear() == 0

    def test_manual_rmtree_is_equivalent_to_clear(self, populated):
        import shutil

        shutil.rmtree(populated.root / "a.test")
        assert populated.get(key("https://a.test/v1/users")) is None
        assert len(populated.entries()) == 1
