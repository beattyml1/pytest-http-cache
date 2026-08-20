# Pytest http cache

## Goal
When running pytest this library will cache remote HTTP calls ensuring that we can run tests off line and third party changes don't cause tests to break (unless we reset cache)

## Acceptance Criteria
- Should support httpx, requests, and aiohttp, without depending on any of them
- When running the first time it should make the HTTP requests normally
- When requests are run again it should pull from the stored responses
- localhost, 0.0.0.0, and 127.0.0.1 requests should only be cached if a config to cache local is set 
- Stored responses should include both header and body
- Store responses should be in a folder structure that mimics the URL ideally with root folder with a folder per domain and then from there following the path structure of the server with a response.http file at the end
- It should have some mechanism to create a cache key from query parameters and headers, this shouldn't default behavior and it's fine if that's some that happens after the first request, possibly with a cacheconfig.json
- If possible still running through the actual library and using the libraries built in proxying behavior is preferable to mocking but if library does not have a proxy behavior mocking is acceptable
- You may either use the mitmproxy library or go for minimal dependencies (if not using mitmproxy may use httpx)
- A mechanism should exist to both fully and selectively clear cache, that mechanism maybe to delete the files, but mechanism should be considered in design and if file deletion is used implementation must tolerate that
- Any packages we depend on must be listed in the spec
