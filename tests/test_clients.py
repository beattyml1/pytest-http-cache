"""End-to-end record/replay through the real client libraries.

Each test generates a small sub-session (``pytester``) that loads the plugin and talks
to the local ``upstream`` server, then runs it twice: the first run must reach upstream,
the second must be served from disk. Local-host caching is switched on in these
sub-sessions because the upstream server is on 127.0.0.1.

The sub-sessions run out of process: that is how the plugin is used for real, and
in-process reruns confuse client libraries by design (``pytester`` restores
``sys.modules`` between runs, which can leave a library half-reimported).
"""

from __future__ import annotations

import pytest

from .conftest import Upstream, requires_aiohttp, requires_httpx, requires_mitmproxy, requires_requests

pytestmark = requires_mitmproxy

PLUGIN = ("-p", "http_cache")

LOCAL_INI = """
[pytest]
http_cache_local = true
"""

# Every client asks for gzip only: this aiohttp/brotli build cannot decode `br`, which
# real hosts will happily send, and that has nothing to do with caching.
HEADERS = {"Accept-Encoding": "gzip"}

HTTPX = """
import httpx
def fetch(url, headers):
    r = httpx.get(url, headers=headers)
    return r.status_code, r.headers, r.text
"""

REQUESTS = """
import requests
def fetch(url, headers):
    r = requests.get(url, headers=headers)
    return r.status_code, r.headers, r.text
"""

AIOHTTP = """
import asyncio, aiohttp
def fetch(url, headers):
    async def go():
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers) as r:
                return r.status, r.headers, await r.text()
    return asyncio.run(go())
"""


TEST_MODULE = """\
{client}

URL = {url!r}
HEADERS = {headers!r}


def test_fetch(http_cache):
    status, headers, text = fetch(URL, HEADERS)
    assert status == 200
    assert headers["Content-Type"] == "application/json"
    assert '"path"' in text
{extra}
"""


def make_session(pytester: pytest.Pytester, client: str, url: str, extra: str = "") -> None:
    """Write a sub-session that fetches ``url`` with ``client`` and caches local hosts."""
    pytester.makeini(LOCAL_INI)
    pytester.makepyfile(
        TEST_MODULE.format(
            client=client.strip(),
            url=url,
            headers=HEADERS,
            extra=f"    {extra}" if extra else "",
        )
    )


@pytest.mark.parametrize(
    "client",
    [
        pytest.param(HTTPX, id="httpx", marks=requires_httpx),
        pytest.param(REQUESTS, id="requests", marks=requires_requests),
        pytest.param(AIOHTTP, id="aiohttp", marks=requires_aiohttp),
    ],
)
class TestRecordThenReplay:
    def test_first_run_records_and_second_run_replays(
        self, pytester: pytest.Pytester, upstream: Upstream, client: str
    ):
        make_session(pytester, client, upstream.url + "/v1/users")
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        assert upstream.count == 1

        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        assert upstream.count == 1, "second run should have been served from the cache"

    def test_stored_file_has_headers_and_body(
        self, pytester: pytest.Pytester, upstream: Upstream, client: str
    ):
        make_session(pytester, client, upstream.url + "/v1/users")
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)

        host = upstream.url.removeprefix("http://")
        entry = pytester.path / ".http-cache" / host / "v1" / "users" / "GET.response.http"
        raw = entry.read_bytes()
        assert raw.startswith(b"HTTP/1.1 200")
        assert b"Content-Type: application/json" in raw
        assert b'"path"' in raw.split(b"\r\n\r\n", 1)[1]

    def test_replayed_response_matches_the_recorded_one(
        self, pytester: pytest.Pytester, upstream: Upstream, client: str
    ):
        make_session(
            pytester,
            client,
            upstream.url + "/v1/users",
            extra='assert headers["X-Upstream-Hit"] == "1"',
        )
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        assert upstream.count == 1

    def test_clearing_forces_a_new_request(
        self, pytester: pytest.Pytester, upstream: Upstream, client: str
    ):
        make_session(pytester, client, upstream.url + "/v1/users")
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        pytester.runpytest_subprocess(*PLUGIN, "--http-cache-clear").assert_outcomes(passed=1)
        assert upstream.count == 2

    def test_replay_mode_never_touches_the_network(
        self, pytester: pytest.Pytester, upstream: Upstream, client: str
    ):
        """Once recorded, a replay-mode run is fully offline."""
        make_session(pytester, client, upstream.url + "/v1/users")
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        pytester.runpytest_subprocess(*PLUGIN, "--http-cache-mode=replay").assert_outcomes(passed=1)
        assert upstream.count == 1


@requires_httpx
class TestLocalHosts:
    def test_local_traffic_is_not_cached_by_default(
        self, pytester: pytest.Pytester, upstream: Upstream
    ):
        pytester.makeini("[pytest]\n")  # http_cache_local defaults to false
        pytester.makepyfile(
            f"""
            import httpx

            def test_fetch(http_cache):
                assert httpx.get({upstream.url + "/v1/users"!r}).status_code == 200
            """
        )
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        assert upstream.count == 2, "local traffic should reach the server every time"
        assert not list(pytester.path.rglob("*.response.http"))

    def test_local_traffic_is_cached_when_enabled(
        self, pytester: pytest.Pytester, upstream: Upstream
    ):
        make_session(pytester, HTTPX, upstream.url + "/v1/users")
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        assert upstream.count == 1


@requires_httpx
class TestModes:
    def test_replay_mode_errors_on_a_miss(self, pytester: pytest.Pytester, upstream: Upstream):
        make_session(pytester, HTTPX, upstream.url + "/v1/users")
        pytester.runpytest_subprocess(*PLUGIN, "--http-cache-mode=replay").assert_outcomes(failed=1)
        assert upstream.count == 0

    def test_refresh_mode_rerecords(self, pytester: pytest.Pytester, upstream: Upstream):
        make_session(pytester, HTTPX, upstream.url + "/v1/users")
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        pytester.runpytest_subprocess(*PLUGIN, "--http-cache-mode=refresh").assert_outcomes(passed=1)
        assert upstream.count == 2

    def test_off_mode_neither_reads_nor_writes(self, pytester: pytest.Pytester, upstream: Upstream):
        make_session(pytester, HTTPX, upstream.url + "/v1/users")
        pytester.runpytest_subprocess(*PLUGIN, "--http-cache-mode=off").assert_outcomes(passed=1)
        pytester.runpytest_subprocess(*PLUGIN, "--http-cache-mode=off").assert_outcomes(passed=1)
        assert upstream.count == 2
        assert not list(pytester.path.rglob("*.response.http"))


@requires_httpx
class TestVarying:
    def test_query_is_ignored_until_a_cacheconfig_says_otherwise(
        self, pytester: pytest.Pytester, upstream: Upstream
    ):
        pytester.makeini(LOCAL_INI)
        pytester.makepyfile(
            f"""
            import httpx

            BASE = {upstream.url + "/v1/users"!r}

            def test_pages(http_cache):
                httpx.get(BASE + "?page=1")
                httpx.get(BASE + "?page=2")
            """
        )
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        assert upstream.count == 1, "query is not part of the default key"

    def test_cacheconfig_splits_the_key_on_the_second_run(
        self, pytester: pytest.Pytester, upstream: Upstream
    ):
        pytester.makeini(LOCAL_INI)
        pytester.makepyfile(
            f"""
            import httpx

            BASE = {upstream.url + "/v1/users"!r}

            def test_pages(http_cache):
                http_cache.vary(BASE, query=["page"])
                httpx.get(BASE + "?page=1")
                httpx.get(BASE + "?page=2")
            """
        )
        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        assert upstream.count == 2, "each page should be recorded separately"

        pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
        assert upstream.count == 2, "both variants should replay"


@pytest.mark.network
@pytest.mark.parametrize(
    "client",
    [
        pytest.param(HTTPX, id="httpx", marks=requires_httpx),
        pytest.param(REQUESTS, id="requests", marks=requires_requests),
        pytest.param(AIOHTTP, id="aiohttp", marks=requires_aiohttp),
    ],
)
def test_https_interception_against_a_real_host(pytester: pytest.Pytester, client: str):
    """TLS interception and the generated CA work for every client (needs network)."""
    pytester.makepyfile(
        TEST_MODULE.format(
            client=client.strip(),
            url="https://example.com/",
            headers=HEADERS,
            extra='    assert http_cache.has("https://example.com/")',
        ).replace('assert headers["Content-Type"] == "application/json"', "")
        .replace("""assert '"path"' in text""", "assert 'Example Domain' in text")
    )
    pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
    pytester.runpytest_subprocess(*PLUGIN, "--http-cache-mode=replay").assert_outcomes(passed=1)
