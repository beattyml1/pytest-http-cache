# pytest-http-cache — Spec

## Approach
A record/replay **HTTP proxy** runs for the pytest session; client libraries make real requests through their own
stacks and built-in proxy support. No client library is imported or mocked, so `httpx`, `requests`, and `aiohttp`
are supported by one mechanism and are never runtime dependencies.

Engine: **mitmproxy** (`mitmproxy.master.Master` plus its default addons, on a background asyncio thread) with a custom addon.
mitmproxy supplies the CA and TLS interception; the addon supplies caching.

## Components
- `proxy.py` — starts mitmproxy on `127.0.0.1:<ephemeral>` in a background asyncio thread; hosts
  `CacheAddon.request/response`. The CA lives in `~/.cache/pytest-http-cache/ca`
  (`PYTEST_HTTP_CACHE_CA_DIR` overrides) so it is generated once, not per run.
  - `request()`: build cache key → on hit, short-circuit with the stored response (no upstream call); on miss, pass through.
  - `response()`: on miss, write the response to the store (unless excluded by the local-host rule or mode).
- `store.py` — `HttpCacheStore`: `get(key)`, `put(key, response)`, `clear(url_pattern=None)`, `vary(url, ...)`.
  Pure filesystem, no index/database: a missing file or directory is simply a miss, so users may `rm -rf` any part
  of the tree at any time (satisfies "tolerate file deletion").
- `plugin.py` — pytest plugin: an autouse fixture routes every test through the proxy (started on
  first use, skipped entirely in `off` mode), sets `HTTP_PROXY`/`HTTPS_PROXY`/`SSL_CERT_FILE`/
  `REQUESTS_CA_BUNDLE`/`NO_PROXY`, and exposes the fixtures, marker, and CLI options.
- `env.py` — per-library shims applied only if the library is importable (`importlib.util.find_spec`), never imported
  otherwise. Needed because env-var proxying is not universal: `aiohttp.ClientSession` defaults to `trust_env=False`,
  so the shim defaults it to `True` and points its SSL context at the mitmproxy CA. `httpx`/`requests` need no patch
  beyond the env vars. This is proxy configuration, not response mocking.

## Storage layout
```
.http-cache/                                   # configurable root
  api.example.com/
    v1/users/
      GET.response.http                        # default key: method + host + path
      GET.a91f3c.response.http                 # variant produced by cacheconfig.json
      cacheconfig.json                         # optional, per-directory vary rules + variant map
```
- `*.response.http` is raw wire format: status line, headers, blank line, body bytes — readable and greppable.
- Path segments are percent-escaped for filesystem safety; empty path → `_root`; over-long segments are truncated
  with a short hash suffix.
- `cacheconfig.json`: `{"vary": {"query": ["page"], "headers": ["Accept-Language"]}, "variants": {"a91f3c": {...}}}`.
  Absent by default (query/headers ignored). It can be written by hand or via `http_cache.vary(...)` after the first
  run; a missing/partial variant map degrades to a miss.

## Interface
```python
def test_x(http_cache):                        # function-scoped fixture -> HttpCache
    http_cache.clear()                              # everything
    http_cache.clear("https://api.example.com/v1")  # subtree (URL prefix or glob)
    http_cache.vary("https://api.example.com/v1/users", query=["page"], headers=["Accept-Language"])

@pytest.mark.http_cache(mode="refresh", local=True)   # per-test override
```
ini options / CLI flags: `http_cache_dir` (default `.http-cache`), `http_cache_mode` = `auto` (default; replay hits,
record misses) | `record` | `replay` (miss → error) | `refresh` (always re-record) | `off`, `http_cache_local`
(default `false`), plus `--http-cache-mode=`, `--http-cache-clear[=URL-pattern]` (clears before the session runs).

## Local hosts
`localhost`, `0.0.0.0`, `127.0.0.1`, `::1` are passed through the proxy untouched and never stored unless
`http_cache_local` is set; when unset they are also added to `NO_PROXY` so local servers are hit directly.

## Dependencies
- Runtime: `pytest>=7`, `mitmproxy>=11` (which brings `cryptography`, `h2`, `kaitaistruct`, `asgiref`, and friends).
  Verified against mitmproxy 12.2.3 on Python 3.12/3.13, with both the locked dependency set and the newest
  `cryptography`/`pyOpenSSL` releases.
- Dev/test only: `httpx`, `requests`, `aiohttp` — used to prove all three clients work.
- No dependency on `httpx`/`requests`/`aiohttp` at runtime.

## Notes / risks
- mitmproxy is a heavy dependency; the alternative (hand-rolled `CONNECT` proxy + `cryptography` CA) is ~400 lines of
  TLS plumbing and is only worth it if install weight becomes a problem. The store, key, and plugin layers are
  engine-agnostic, so that swap stays local to `proxy.py`.
- Streaming/SSE and WebSocket traffic is passed through uncached in v1.
- Two mitmproxy/client quirks are handled in code: mitmproxy never closes its listening socket on
  shutdown (fine for a CLI, a leak in a long-lived pytest process), and httpx rejects IPv6 literals
  in `NO_PROXY`, so `::1` takes a proxy hop instead of a bypass — it is still never cached.
- Writes are atomic (temp file + `os.replace`) so parallel tests (`pytest-xdist`) never observe a half-written entry.
