"""Cache keys, the folder layout they imply, and vary rules."""

from __future__ import annotations

import pytest

from pytest_http_cache.key import CacheKey, VaryRules, escape_host, escape_segment


def test_default_key_ignores_query_and_headers():
    a = CacheKey.from_request("GET", "https://api.example.com/v1/users?page=2")
    b = CacheKey.from_request(
        "GET", "https://api.example.com/v1/users?page=3", headers={"Accept-Language": "fr"}
    )
    assert a == b
    assert a.variant == ""


def test_directory_mirrors_the_url():
    key = CacheKey.from_request("GET", "https://api.example.com/v1/users")
    assert str(key.directory) == "api.example.com/v1/users"
    assert key.filename == "GET.response.http"


def test_root_path_gets_its_own_segment():
    key = CacheKey.from_request("GET", "https://example.com")
    assert str(key.directory) == "example.com/_root"


def test_method_is_part_of_the_filename():
    get = CacheKey.from_request("GET", "https://example.com/thing")
    post = CacheKey.from_request("POST", "https://example.com/thing")
    assert get.directory == post.directory
    assert get.filename != post.filename


def test_path_in_root(tmp_path):
    key = CacheKey.from_request("GET", "https://api.example.com/v1/users")
    assert key.path_in(tmp_path) == tmp_path / "api.example.com/v1/users/GET.response.http"


@pytest.mark.parametrize(
    "raw",
    ["a/b", "..", ".", "a:b", "a\\b", "with space", "q?x", "*star*", "C" * 300],
)
def test_escaped_segments_are_safe_filenames(raw):
    escaped = escape_segment(raw)
    assert escaped not in {"", ".", ".."}
    assert "/" not in escaped and "\\" not in escaped
    assert len(escaped) <= 96


def test_escape_segment_is_injective_for_similar_inputs():
    assert escape_segment("a b") != escape_segment("a%20b")


def test_escape_host_lowercases_and_keeps_port():
    assert escape_host("API.Example.COM") == "api.example.com"
    assert escape_host("api.example.com:8443") == "api.example.com:8443"


class TestVaryRules:
    def test_no_rules_means_no_variant(self):
        assert VaryRules().variant_hash({"page": ["2"]}, {"accept": "*/*"}) == ""

    def test_query_vary_splits_the_key(self):
        rules = VaryRules(query=("page",))
        one = CacheKey.from_request("GET", "https://x.test/u?page=1", vary=rules)
        two = CacheKey.from_request("GET", "https://x.test/u?page=2", vary=rules)
        assert one.variant and one.variant != two.variant
        assert one.directory == two.directory
        assert one.filename == f"GET.{one.variant}.response.http"

    def test_unlisted_query_params_do_not_split_the_key(self):
        rules = VaryRules(query=("page",))
        one = CacheKey.from_request("GET", "https://x.test/u?page=1&tracking=a", vary=rules)
        two = CacheKey.from_request("GET", "https://x.test/u?page=1&tracking=b", vary=rules)
        assert one == two

    def test_header_names_match_case_insensitively(self):
        rules = VaryRules(headers=("Accept-Language",))
        one = rules.variant_hash({}, {"accept-language": "en"})
        two = rules.variant_hash({}, {"Accept-Language": "en"})
        assert one == two

    def test_missing_header_differs_from_empty_header(self):
        rules = VaryRules(headers=("X-Tenant",))
        assert rules.variant_hash({}, {}) != rules.variant_hash({}, {"X-Tenant": ""})

    def test_variant_hash_is_stable_across_value_order(self):
        rules = VaryRules(query=("a", "b"))
        assert rules.variant_hash({"a": ["1"], "b": ["2"]}, {}) == rules.variant_hash(
            {"b": ["2"], "a": ["1"]}, {}
        )
