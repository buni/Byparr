import logging
import sys
from typing import Any

from playwright_captcha import CaptchaType
from pydantic_settings import BaseSettings, SettingsConfigDict

# Firefox prefs that keep per-browser RAM flat on long-lived (session) browsers.
# On always-challenged sites the browser is reused across many navigations;
# without these, Firefox's bfcache keeps a rendered copy of every visited page
# (~30MB/page) until the container OOMs. These are internal Firefox prefs, so
# stealth and challenge solving are unaffected. See issue #376.
LOW_MEMORY_PREFS: dict[str, Any] = {
    "browser.sessionhistory.max_total_viewers": 0,  # disable bfcache
    "browser.cache.memory.enable": False,
    "browser.cache.disk.enable": False,
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    log_level: str = "INFO"
    version: str = "unknown"

    max_attempts: int = sys.maxsize
    # Attempts to find/click the challenge checkbox before the solver gives up on
    # a single solve pass. 1 is too eager on slow-rendering Turnstile widgets — a
    # miss fails the solve and the client retries, which itself reads as bot-like.
    wait_checkbox_attempts: int = 3

    # Attach the playwright_captcha click-solver to each browser. OFF by default:
    # its prepare() injects an unlockShadowRoot.js init script (patches attachShadow)
    # that stops Cloudflare's interstitial from auto-passing on the stealth browser,
    # and the click-solver can't reach the challenge iframe on this Firefox build
    # anyway (cross-origin describeNode error). With it off, the interstitial
    # self-clears in a few seconds. Enable only for a backend where the click flow
    # actually works.
    use_click_solver: bool = False

    # Skip the networkidle wait after DOM load. cf_clearance is set during the
    # challenge solve, not during networkidle, so for already-cleared/plain pages
    # networkidle is pure latency (often never fires — see the timeout catch in
    # read_item). On by default: wait only for domcontentloaded. Set to false to
    # restore the slower "wait until the network goes quiet" behaviour.
    skip_networkidle: bool = True

    # Warm browser pool: keep this many pre-launched browsers alive and reuse them
    # for ephemeral (non-session) /v1 requests, so the common case skips the
    # ~2-5s Firefox cold start. Each request still gets a fresh context, so cookie
    # and storage isolation is preserved. 0 disables the pool (a browser is built
    # and torn down per request, as before). Warm browsers cost ~300-500MB RAM
    # each at rest — size for your container.
    browser_pool_size: int = 0
    # Hard cap on browsers launched concurrently for ephemeral solves. Protects
    # against a request burst spawning unbounded Firefox processes and OOMing the
    # box. 0 means unlimited (previous behaviour). Does not apply to sessions,
    # which are already bounded by MAX_SESSIONS.
    max_concurrent_browsers: int = 0
    # Recycle a pooled browser after this many reuses so its stealth fingerprint
    # (fixed per browser instance) rotates over time instead of serving every
    # request from one identity. Only relevant when BROWSER_POOL_SIZE > 0.
    browser_max_uses: int = 40

    proxy_server: str | None = None
    proxy_username: str | None = None
    proxy_password: str | None = None

    host: str = "0.0.0.0"  # noqa: S104
    port: int = 8191

    block_media: bool = False
    return_only_cookies: bool = False

    # Keep long-lived session browsers from growing RAM unbounded. On by default;
    # set LOW_MEMORY=false to opt out.
    low_memory: bool = True
    # Extra Firefox prefs overlaid on top of LOW_MEMORY_PREFS. Supplied as a JSON
    # object in the FIREFOX_PREFS env var, e.g. FIREFOX_PREFS='{"dom.ipc.processCount": 1}'.
    firefox_prefs: dict[str, Any] = {}

    # Persistent-session mode (FlareSolverr sessions.* commands). A session keeps
    # one browser + context + page + solver alive so cf_clearance is reused across
    # requests instead of re-solving the challenge every call.
    max_sessions: int = 20
    # Idle sessions are reaped after this many seconds. Default 0 (disabled) to
    # match FlareSolverr semantics: a session lives until the client destroys it,
    # so a client that never refreshes its id won't get a surprise 404. Set > 0
    # to auto-reap idle sessions.
    session_ttl: int = 0
    # How often the reaper scans for idle sessions, in seconds.
    session_reap_interval: int = 60


settings = Settings()

LOG_LEVEL = logging.getLevelNamesMapping()[settings.log_level.upper()]
VERSION = settings.version.removeprefix("v")

MAX_ATTEMPTS = settings.max_attempts
WAIT_CHECKBOX_ATTEMPTS = settings.wait_checkbox_attempts
USE_CLICK_SOLVER = settings.use_click_solver
SKIP_NETWORKIDLE = settings.skip_networkidle

BROWSER_POOL_SIZE = settings.browser_pool_size
MAX_CONCURRENT_BROWSERS = settings.max_concurrent_browsers
BROWSER_MAX_USES = settings.browser_max_uses

PROXY_SERVER = settings.proxy_server
PROXY_USERNAME = settings.proxy_username
PROXY_PASSWORD = settings.proxy_password

HOST = settings.host
PORT = settings.port

BLOCK_MEDIA = settings.block_media
RETURN_ONLY_COOKIES = settings.return_only_cookies

# Merge the RAM-saving defaults (unless disabled) with any user-supplied prefs.
# User prefs win on key collisions.
EXTRA_PREFS: dict[str, Any] = {
    **(LOW_MEMORY_PREFS if settings.low_memory else {}),
    **settings.firefox_prefs,
}

MAX_SESSIONS = settings.max_sessions
SESSION_TTL = settings.session_ttl
SESSION_REAP_INTERVAL = settings.session_reap_interval

CHALLENGE_TITLES_MAP: dict[CaptchaType, list[str]] = {
    # Cloudflare
    CaptchaType.CLOUDFLARE_INTERSTITIAL: ["Just a moment..."],
}

CHALLENGE_TITLES = [
    title for titles in CHALLENGE_TITLES_MAP.values() for title in titles
]

# DOM fingerprints of a Cloudflare challenge, probed only when a response already
# looks like a CF block (challenge status + cloudflare server) but the title/header
# checks didn't fire — catches Turnstile-managed challenges that don't use the
# "Just a moment..." title. Returns a boolean.
CHALLENGE_DOM_MARKERS_JS = """() => {
  return (
    !!document.querySelector('#challenge-form, #challenge-running, #cf-chl-widget, .cf-turnstile') ||
    typeof window._cf_chl_opt !== 'undefined'
  );
}"""
