"""Plugin wiring: options, marker overrides, and the ``http_cache`` fixture.

Every sub-session loads the plugin explicitly with ``-p http_cache`` (the ``pytest11``
entry-point name), because this project's own session disables it via ``addopts``.

Sub-sessions run out of process. ``pytester``'s in-process runs restore ``sys.modules``
afterwards, which leaves a second generation of any module the sub-session imported —
and two generations of ``cryptography`` make mitmproxy's CA loading fail a type check
(``Expecting x509.Name object``). Only ``parseconfig`` calls, which start no proxy, stay
in process.
"""

from __future__ import annotations

import pytest

from pytest_http_cache.config import HttpCacheMode
from pytest_http_cache.plugin import resolve_settings

PLUGIN = ("-p", "http_cache")


def test_options_are_registered(pytester: pytest.Pytester):
    result = pytester.runpytest_subprocess(*PLUGIN, "--help")
    result.stdout.fnmatch_lines(["*--http-cache-mode*"])
    result.stdout.fnmatch_lines(["*--http-cache-clear*"])


def test_ini_options_are_registered(pytester: pytest.Pytester):
    result = pytester.runpytest_subprocess(*PLUGIN, "--help")
    result.stdout.fnmatch_lines(["*http_cache_dir*"])
    result.stdout.fnmatch_lines(["*http_cache_local*"])


def test_marker_is_registered(pytester: pytest.Pytester):
    result = pytester.runpytest_subprocess(*PLUGIN, "--markers")
    result.stdout.fnmatch_lines(["*http_cache(mode=*"])


class TestSettingsResolution:
    def test_defaults(self, pytester: pytest.Pytester):
        settings = resolve_settings(pytester.parseconfig(*PLUGIN))
        assert settings.mode is HttpCacheMode.AUTO
        assert settings.cache_local is False
        assert settings.cache_dir.name == ".http-cache"

    def test_ini_is_read(self, pytester: pytest.Pytester):
        pytester.makeini(
            """
            [pytest]
            http_cache_dir = fixtures/http
            http_cache_mode = replay
            http_cache_local = true
            """
        )
        settings = resolve_settings(pytester.parseconfig(*PLUGIN))
        assert settings.mode is HttpCacheMode.REPLAY
        assert settings.cache_local is True
        assert settings.cache_dir.parts[-2:] == ("fixtures", "http")

    def test_cli_beats_ini(self, pytester: pytest.Pytester):
        pytester.makeini("[pytest]\nhttp_cache_mode = replay\n")
        settings = resolve_settings(pytester.parseconfig(*PLUGIN, "--http-cache-mode=record"))
        assert settings.mode is HttpCacheMode.RECORD

    def test_excluded_hosts_come_from_ini(self, pytester: pytest.Pytester):
        pytester.makeini("[pytest]\nhttp_cache_exclude_hosts = metrics.example.com\n")
        settings = resolve_settings(pytester.parseconfig(*PLUGIN))
        assert not settings.should_cache("metrics.example.com")


class TestMarkerOverrides:
    def test_marker_overrides_mode(self, pytester: pytest.Pytester):
        pytester.makepyfile(
            """
            import pytest
            from pytest_http_cache.config import HttpCacheMode

            @pytest.mark.http_cache(mode="off")
            def test_marked(http_cache):
                assert http_cache.mode is HttpCacheMode.OFF

            def test_unmarked(http_cache):
                assert http_cache.mode is HttpCacheMode.AUTO
            """
        )
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=2)

    def test_marker_enables_local_caching(self, pytester: pytest.Pytester):
        pytester.makepyfile(
            """
            import pytest

            @pytest.mark.http_cache(local=True)
            def test_marked(http_cache):
                assert http_cache.settings.should_cache("127.0.0.1:8000")
            """
        )
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)


class TestClearFlag:
    @staticmethod
    def write_entry(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"HTTP/1.1 200 OK\r\n\r\n")

    def test_clear_flag_empties_the_cache_before_the_run(self, pytester: pytest.Pytester):
        entry = pytester.path / ".http-cache/api.example.com/v1/GET.response.http"
        self.write_entry(entry)
        pytester.makepyfile("def test_noop(): pass")
        pytester.runpytest_subprocess(*PLUGIN, "--http-cache-clear").assert_outcomes(passed=1)
        assert not entry.exists()

    def test_clear_flag_with_a_pattern_is_selective(self, pytester: pytest.Pytester):
        keep = pytester.path / ".http-cache/keep.test/v1/GET.response.http"
        drop = pytester.path / ".http-cache/drop.test/v1/GET.response.http"
        self.write_entry(keep)
        self.write_entry(drop)
        pytester.makepyfile("def test_noop(): pass")
        pytester.runpytest_subprocess(*PLUGIN, "--http-cache-clear=https://drop.test")
        assert keep.exists()
        assert not drop.exists()

    def test_no_flag_leaves_the_cache_alone(self, pytester: pytest.Pytester):
        entry = pytester.path / ".http-cache/api.example.com/v1/GET.response.http"
        self.write_entry(entry)
        pytester.makepyfile("def test_noop(): pass")
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        assert entry.exists()


class TestFixtureApi:
    def test_fixture_exposes_paths_and_counters(self, pytester: pytest.Pytester):
        pytester.makepyfile(
            """
            def test_api(http_cache):
                assert http_cache.root.name == ".http-cache"
                assert http_cache.has("https://api.example.com/v1/users") is False
                assert http_cache.path_for("https://api.example.com/v1/users").name == "GET.response.http"
                assert http_cache.hits == 0 and http_cache.misses == 0
            """
        )
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)

    def test_vary_writes_a_cacheconfig(self, pytester: pytest.Pytester):
        pytester.makepyfile(
            """
            import json
            from pytest_http_cache.cacheconfig import CACHECONFIG_NAME

            def test_vary(http_cache):
                http_cache.vary("https://api.example.com/v1/users", query=["page"])
                config = http_cache.root / "api.example.com/v1/users" / CACHECONFIG_NAME
                assert json.loads(config.read_text())["vary"]["query"] == ["page"]
            """
        )
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)

    def test_clear_from_a_test(self, pytester: pytest.Pytester):
        pytester.makepyfile(
            """
            def test_clear(http_cache):
                entry = http_cache.root / "api.example.com/v1/GET.response.http"
                entry.parent.mkdir(parents=True, exist_ok=True)
                entry.write_bytes(b"HTTP/1.1 200 OK\\r\\n\\r\\n")
                assert http_cache.clear("https://api.example.com") == 1
                assert not entry.exists()
            """
        )
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
