# Copilot Instructions

## Project overview

- FastAPI service that mimics FlareSolverr-style API for bypassing anti-bot pages using Camoufox + Playwright captcha solver.
- Entry point: main app in main.py; routes and request flow defined in src/endpoints.py and src/models.py.
- Browser lifecycle is owned by get_camoufox() in src/utils.py, which yields a page, solver, and context for each request.

## Architecture and data flow

- Request flow: POST /v1 -> read_item() -> browser.goto() -> wait for load states -> detect challenge title -> solve captcha -> return LinkResponse.
- Challenge detection uses CHALLENGE_TITLES from src/consts.py; update this map when adding providers.
- Health check hits /v1 internally with <https://google.com> and fails if status is not OK.
- Logging: LogRequest middleware logs only POST /v1 timing and outcome; other paths pass through.

## Key modules and patterns

- Models use Pydantic v2 with camelCase aliasing for responses (see src/models.py).
- LinkResponse.invalid() is the standard error response shape; keep fields consistent with FlareSolverr style.
- get_camoufox() constructs AsyncCamoufox with addons and optional proxy config from env vars.

## Config and environment

- Core env vars in src/consts.py: HOST, PORT, PROXY_SERVER, PROXY_USERNAME, PROXY_PASSWORD, LOG_LEVEL, VERSION.
- Session/RAM env vars: LOW_MEMORY, FIREFOX_PREFS (JSON), MAX_SESSIONS, SESSION_TTL, SESSION_REAP_INTERVAL. LOW_MEMORY + FIREFOX_PREFS become EXTRA_PREFS, passed to InvisiblePlaywright as `extra_prefs=` (NOT `firefox_user_prefs` — that kwarg does not exist on this wrapper).
- Perf/stealth env vars: BROWSER_POOL_SIZE (warm browser reuse for ephemeral solves), MAX_CONCURRENT_BROWSERS (cap on concurrent launches), BROWSER_MAX_USES (fingerprint rotation), SKIP_NETWORKIDLE (skip the networkidle wait, default on), WAIT_CHECKBOX_ATTEMPTS (solver checkbox retries).
- VERSION strips leading "v" for tag-style values.

## Sessions and browser lifecycle

- POST /v1 dispatches on `cmd`: `sessions.create` / `sessions.list` / `sessions.destroy` manage persistent browsers; anything else solves the URL. A `session` field on `request.get` reuses that session's browser (shared cf_clearance).
- src/session_store.py owns live sessions (browser+context+page+solver kept alive via an AsyncExitStack). Per-session asyncio.Lock serializes requests; a background reaper (started in main.py lifespan) drops idle sessions; destroy_all runs on shutdown.
- src/utils.py build_browser() is the browser-construction helper for the ephemeral per-request dependency (get_browser) and the session store. It is composed from build_browser_only() (launch Firefox → Browser) + build_dep_on(browser, stack) (fresh context+page+solver on an existing browser); the browser pool reuses build_browser_only/build_dep_on to recycle warm browsers. read_item(request, dep) is the pure solve flow (no FastAPI deps) — call it directly in tests with a mock BrowserDepClass.
- src/browser_pool.py owns warm browsers for ephemeral solves; endpoints._solve leases from it (browser_pool.lease). Warmed in main.py lifespan, drained on shutdown. Reuses a browser only for a matching proxy; discards on non-HTTP errors like the session store.
- Challenge detection (endpoints._is_challenge): title in CHALLENGE_TITLES, or `cf-mitigated` response header, or a DOM-marker evaluate (CHALLENGE_DOM_MARKERS_JS) done only on CF-looking block responses (403/429/503 + cloudflare server) to keep the common path free.
- Challenge handling (endpoints.read_item): the stealth browser auto-passes the Cloudflare interstitial in a few seconds, so we WAIT for it to clear (_await_challenge_clear polls title + challenge-platform-script + document.readyState, locale-agnostic) rather than clicking. The playwright_captcha click-solver is OFF by default (USE_CLICK_SOLVER) because its unlockShadowRoot init script patches attachShadow and blocks the auto-pass, and it can't reach the CF iframe on this Firefox build. If a challenge never self-clears and no solver is attached, read_item returns 408.

## Developer workflows

- Local run: uv sync && uv run main.py
- Init mode: uv run main.py --init (pre-warms health check via browser setup)
- Tests: uv sync --group test && uv run pytest --retries 3
- Docker troubleshooting: docker build --target test .

## Tests and external dependencies

- tests/main_test.py calls real websites; tests are network-dependent and may be skipped based on upstream status.
- HTTP client tests use starlette.testclient + httpx; avoid mocking unless needed for local-only changes.
