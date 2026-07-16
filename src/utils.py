import logging
import time
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack
from typing import Annotated, NamedTuple, cast
from weakref import WeakKeyDictionary

from fastapi import Header
from invisible_playwright.async_api import InvisiblePlaywright
from playwright.async_api import Browser, BrowserContext, Page
from playwright_captcha import (
    ClickSolver,
    FrameworkType,
)
from pydantic import BaseModel, Field

from src.consts import (
    EXTRA_PREFS,
    LOG_LEVEL,
    MAX_ATTEMPTS,
    PROXY_PASSWORD,
    PROXY_SERVER,
    PROXY_USERNAME,
    USE_CLICK_SOLVER,
)

ProxyConfig = dict[str, str | None]

solver_logger = logging.getLogger("playwright_captcha")
solver_logger.handlers.clear()
if LOG_LEVEL == logging.DEBUG:
    solver_logger.addHandler(logging.StreamHandler())
    solver_logger.setLevel(LOG_LEVEL)
else:
    solver_logger.handlers.append(logging.NullHandler())

logger = logging.getLogger("uvicorn.error")
logger.setLevel(LOG_LEVEL)
if len(logger.handlers) == 0:
    logger.addHandler(logging.StreamHandler())


class TimeoutTimer(BaseModel):
    duration: int  # in seconds
    start_time: float = Field(default_factory=time.perf_counter)

    def remaining(self) -> float:
        """Get remaining time in seconds."""
        return max(0, self.duration - (time.perf_counter() - self.start_time))


class BrowserDepClass(NamedTuple):
    page: Page
    context: BrowserContext
    # The owning browser, when known. Used to memoize the user agent per browser
    # (see get_user_agent). None for hand-built deps (tests) — those just re-evaluate.
    browser: Browser | None = None
    # The captcha click-solver, only attached when USE_CLICK_SOLVER is set. It is
    # None by default because its prepare() injects an unlockShadowRoot.js init
    # script that patches attachShadow — which stops Cloudflare's interstitial from
    # auto-passing on the stealth browser. The interstitial self-clears in a few
    # seconds without it (see _await_challenge_clear).
    solver: ClickSolver | None = None


# navigator.userAgent is fixed for a browser's lifetime, so evaluating it on every
# request is a wasted CDP round-trip on reused browsers (sessions, pooled browsers).
# Memoize per Browser; entries drop automatically when the browser is collected.
_user_agent_cache: WeakKeyDictionary[Browser, str] = WeakKeyDictionary()


async def get_user_agent(dep: BrowserDepClass) -> str:
    """Return the browser's user agent, memoized per Browser instance."""
    browser = dep.browser
    if browser is not None and (cached := _user_agent_cache.get(browser)) is not None:
        return cached
    user_agent = cast("str", await dep.page.evaluate("navigator.userAgent"))
    if browser is not None:
        _user_agent_cache[browser] = user_agent
    return user_agent


def resolve_proxy(
    header_server: str | None = None,
    header_username: str | None = None,
    header_password: str | None = None,
) -> ProxyConfig | None:
    """Pick per-request proxy headers over the env defaults, if any are set."""
    if header_server:
        return {
            "server": header_server,
            "username": header_username,
            "password": header_password,
        }
    if PROXY_SERVER:
        return {
            "server": PROXY_SERVER,
            "username": PROXY_USERNAME,
            "password": PROXY_PASSWORD,
        }
    return None


async def build_browser_only(
    stack: AsyncExitStack,
    proxy_config: ProxyConfig | None = None,
) -> Browser:
    """Launch a stealth Firefox bound to `stack`'s lifetime; closing it tears it down."""
    browser_raw = await stack.enter_async_context(
        InvisiblePlaywright(
            headless=True,
            proxy=proxy_config,
            humanize=True,
            locale="auto",
            extra_prefs=EXTRA_PREFS or None,
        )
    )
    # InvisiblePlaywright yields a Browser instance
    return cast("Browser", browser_raw)


async def build_dep_on(browser: Browser, stack: AsyncExitStack) -> BrowserDepClass:
    """
    Build a fresh context + page (+ optional solver) on `browser`, bound to `stack`.

    The context close is pushed onto `stack` too, so a browser reused across
    requests (pool) doesn't accumulate one context per request when `stack` closes.

    The click-solver is attached only when USE_CLICK_SOLVER is set. Preparing it
    injects an init script that patches attachShadow, which prevents Cloudflare's
    interstitial from auto-passing on the stealth browser — so by default we skip
    it and let the challenge self-clear.
    """
    context = await browser.new_context()
    stack.push_async_callback(context.close)
    page = await context.new_page()
    solver = None
    if USE_CLICK_SOLVER:
        solver = await stack.enter_async_context(
            ClickSolver(
                framework=FrameworkType.PLAYWRIGHT,
                page=page,
                max_attempts=MAX_ATTEMPTS,
                attempt_delay=1,
            )
        )
    return BrowserDepClass(page=page, context=context, browser=browser, solver=solver)


async def build_browser(
    stack: AsyncExitStack,
    proxy_config: ProxyConfig | None = None,
) -> BrowserDepClass:
    """
    Build a browser + context + page + solver bound to `stack`'s lifetime.

    The caller owns `stack`: closing it tears the browser down. This is shared by
    the per-request dependency (ephemeral stack) and the session store (a stack
    kept open for the session's lifetime).
    """
    browser = await build_browser_only(stack, proxy_config)
    return await build_dep_on(browser, stack)


async def get_browser(
    x_proxy_server: Annotated[
        str | None,
        Header(
            alias="X-Proxy-Server",
            description="Override proxy server for this request in protocol://host:port format.",
        ),
    ] = None,
    x_proxy_username: Annotated[
        str | None,
        Header(
            alias="X-Proxy-Username",
        ),
    ] = None,
    x_proxy_password: Annotated[
        str | None,
        Header(
            alias="X-Proxy-Password",
        ),
    ] = None,
) -> AsyncGenerator[BrowserDepClass]:
    """Yield an ephemeral InvisiblePlaywright browser torn down after the request."""
    proxy_config = resolve_proxy(x_proxy_server, x_proxy_username, x_proxy_password)
    async with AsyncExitStack() as stack:
        yield await build_browser(stack, proxy_config)
