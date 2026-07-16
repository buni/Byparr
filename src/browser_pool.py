"""
Warm browser pool for ephemeral (non-session) /v1 requests.

Launching a stealth Firefox costs ~2-5s (binary start + Xvfb + fingerprint
generation). For sites that don't need a persistent session, paying that on every
request dominates latency. This pool keeps up to BROWSER_POOL_SIZE browsers warm
and hands them out with a fresh context per request, so cookie/storage isolation
is preserved while the cold start is amortized.

Two safety valves:
- MAX_CONCURRENT_BROWSERS caps concurrent leases so a request burst can't spawn
  unbounded Firefox processes and OOM the box (0 = unlimited).
- BROWSER_MAX_USES recycles a browser after N reuses, so the stealth fingerprint
  (fixed per browser instance) rotates over time instead of serving every request
  from one identity.

With BROWSER_POOL_SIZE=0 the pool keeps nothing warm: each lease builds a browser
and discards it on release, matching the previous build-and-teardown behaviour,
while still honouring the concurrency cap.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field

from fastapi import HTTPException
from playwright.async_api import Browser

from src.consts import BROWSER_MAX_USES, BROWSER_POOL_SIZE, MAX_CONCURRENT_BROWSERS
from src.utils import (
    BrowserDepClass,
    ProxyConfig,
    build_browser_only,
    build_dep_on,
    logger,
)

ProxyKey = tuple[str | None, str | None, str | None] | None


def _new_idle() -> "dict[ProxyKey, list[_WarmBrowser]]":
    return {}


def _proxy_key(proxy_config: ProxyConfig | None) -> ProxyKey:
    """Return a hashable identity for a proxy config, so a warm browser only serves a match."""
    if not proxy_config:
        return None
    return (
        proxy_config.get("server"),
        proxy_config.get("username"),
        proxy_config.get("password"),
    )


@dataclass
class _WarmBrowser:
    browser: Browser
    stack: AsyncExitStack  # owns the InvisiblePlaywright + browser
    proxy_key: ProxyKey
    uses: int = 0


@dataclass
class BrowserPool:
    """Keeps browsers warm and reuses them across ephemeral requests."""

    size: int = BROWSER_POOL_SIZE
    max_concurrent: int = MAX_CONCURRENT_BROWSERS
    max_uses: int = BROWSER_MAX_USES
    _idle: dict[ProxyKey, list[_WarmBrowser]] = field(default_factory=_new_idle)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _sem: asyncio.Semaphore | None = None
    _closed: bool = False

    def __post_init__(self) -> None:
        self._sem = (
            asyncio.Semaphore(self.max_concurrent) if self.max_concurrent > 0 else None
        )

    def _idle_count(self) -> int:
        return sum(len(v) for v in self._idle.values())

    async def _launch(self, proxy_config: ProxyConfig | None) -> _WarmBrowser:
        stack = AsyncExitStack()
        try:
            browser = await build_browser_only(stack, proxy_config)
        except BaseException:
            await stack.aclose()
            raise
        return _WarmBrowser(
            browser=browser, stack=stack, proxy_key=_proxy_key(proxy_config)
        )

    async def _discard(self, warm: _WarmBrowser) -> None:
        try:
            await warm.stack.aclose()
        except Exception:
            logger.debug("pool: browser teardown failed", exc_info=True)

    async def _take_idle(self, proxy_config: ProxyConfig | None) -> _WarmBrowser | None:
        key = _proxy_key(proxy_config)
        async with self._lock:
            idle = self._idle.get(key)
            if idle:
                return idle.pop()
        return None

    async def _release(self, warm: _WarmBrowser, *, healthy: bool) -> None:
        warm.uses += 1
        discard = False
        async with self._lock:
            if (
                not healthy
                or self._closed
                or warm.uses >= self.max_uses
                or self._idle_count() >= self.size
            ):
                discard = True
            else:
                self._idle.setdefault(warm.proxy_key, []).append(warm)
        if discard:
            await self._discard(warm)

    @asynccontextmanager
    async def lease(
        self, proxy_config: ProxyConfig | None = None
    ) -> AsyncGenerator[BrowserDepClass]:
        """
        Yield a request-ready dep on a warm-or-fresh browser.

        On a clean exit (or a controlled HTTP timeout) the browser goes back to the
        pool; on any other error it's discarded, since it may be wedged. Mirrors the
        session store's crash-eviction policy.
        """
        if self._sem is not None:
            await self._sem.acquire()
        warm: _WarmBrowser | None = None
        healthy = True
        try:
            warm = await self._take_idle(proxy_config) or await self._launch(
                proxy_config
            )
            request_stack = AsyncExitStack()
            try:
                dep = await build_dep_on(warm.browser, request_stack)
            except BaseException:
                # Building a context on a dead browser: discard it, don't reuse.
                healthy = False
                await request_stack.aclose()
                raise
            try:
                yield dep
            except HTTPException:
                # Controlled timeout etc. — the browser itself is fine.
                raise
            except BaseException:
                healthy = False
                raise
            finally:
                await request_stack.aclose()
        finally:
            if warm is not None:
                await self._release(warm, healthy=healthy)
            if self._sem is not None:
                self._sem.release()

    async def warm_up(self, proxy_config: ProxyConfig | None = None) -> None:
        """Pre-launch `size` browsers for the default proxy so the first requests are warm."""
        if self.size <= 0:
            return
        results = await asyncio.gather(
            *(self._launch(proxy_config) for _ in range(self.size)),
            return_exceptions=True,
        )
        key = _proxy_key(proxy_config)
        async with self._lock:
            for result in results:
                if isinstance(result, _WarmBrowser):
                    self._idle.setdefault(key, []).append(result)
                else:
                    logger.warning("pool warm-up failed to launch a browser: %s", result)
        logger.info("Browser pool warmed with %d browser(s)", self._idle_count())

    async def drain(self) -> None:
        """Tear down every warm browser (used on shutdown)."""
        async with self._lock:
            self._closed = True
            warms = [w for idle in self._idle.values() for w in idle]
            self._idle.clear()
        for warm in warms:
            await self._discard(warm)


browser_pool = BrowserPool()
