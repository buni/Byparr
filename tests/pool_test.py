"""
Offline tests for the warm browser pool.

These mock browser construction (`build_browser_only` / `build_dep_on`) so they run
without launching real Firefox, mirroring how session_test.py mocks `build_browser`.
"""

import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import src.browser_pool as pool_mod
from src.browser_pool import BrowserPool
from src.utils import BrowserDepClass


class FakeBrowser:
    def __init__(self, idx: int) -> None:
        self.idx = idx
        self.closed = False


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[FakeBrowser]:
    """Patch browser construction; return the list of launched fake browsers."""
    browsers: list[FakeBrowser] = []

    async def fake_build_only(
        stack: AsyncExitStack, _proxy: object = None
    ) -> FakeBrowser:
        browser = FakeBrowser(len(browsers))
        browsers.append(browser)

        async def _close() -> None:
            browser.closed = True

        stack.push_async_callback(_close)
        return browser

    async def fake_dep_on(browser: FakeBrowser, _stack: AsyncExitStack) -> BrowserDepClass:
        return BrowserDepClass(
            page=SimpleNamespace(),
            solver=SimpleNamespace(),
            context=SimpleNamespace(),
            browser=browser,
        )

    monkeypatch.setattr(pool_mod, "build_browser_only", fake_build_only)
    monkeypatch.setattr(pool_mod, "build_dep_on", fake_dep_on)
    return browsers


@pytest.mark.asyncio
async def test_pool_reuses_warm_browser(launched: list[FakeBrowser]):
    pool = BrowserPool(size=2, max_concurrent=0, max_uses=100)

    async with pool.lease() as dep1:
        first = dep1.browser
    async with pool.lease() as dep2:
        second = dep2.browser

    assert first is second
    assert len(launched) == 1


@pytest.mark.asyncio
async def test_pool_recycles_after_max_uses(launched: list[FakeBrowser]):
    pool = BrowserPool(size=1, max_concurrent=0, max_uses=2)

    seen = []
    for _ in range(3):
        async with pool.lease() as dep:
            seen.append(dep.browser)

    assert seen[0] is seen[1]
    assert seen[2] is not seen[1]
    assert len(launched) == 2
    assert launched[0].closed is True


@pytest.mark.asyncio
async def test_pool_size_zero_discards_each(launched: list[FakeBrowser]):
    pool = BrowserPool(size=0, max_concurrent=0, max_uses=100)

    async with pool.lease():
        pass
    async with pool.lease():
        pass

    assert len(launched) == 2
    assert all(b.closed for b in launched)


@pytest.mark.asyncio
async def test_pool_concurrency_cap_serializes(launched: list[FakeBrowser]):
    pool = BrowserPool(size=2, max_concurrent=1, max_uses=100)
    order: list[str] = []

    async def worker(name: str) -> None:
        async with pool.lease():
            order.append(f"in:{name}")
            await asyncio.sleep(0.02)
            order.append(f"out:{name}")

    await asyncio.gather(worker("a"), worker("b"))

    # With a cap of 1 the leases can't overlap: each in is immediately followed by
    # its out before the next in.
    assert [x.split(":")[0] for x in order] == ["in", "out", "in", "out"]


@pytest.mark.asyncio
async def test_pool_discards_browser_on_crash(launched: list[FakeBrowser]):
    pool = BrowserPool(size=2, max_concurrent=0, max_uses=100)

    with pytest.raises(RuntimeError):
        async with pool.lease():
            raise RuntimeError("browser closed")

    assert launched[0].closed is True
    # The next lease launches a fresh browser rather than reusing the crashed one.
    async with pool.lease() as dep:
        assert dep.browser is launched[1]


@pytest.mark.asyncio
async def test_pool_keeps_browser_on_http_error(launched: list[FakeBrowser]):
    pool = BrowserPool(size=2, max_concurrent=0, max_uses=100)

    with pytest.raises(HTTPException):
        async with pool.lease():
            raise HTTPException(status_code=408)

    assert launched[0].closed is False
    async with pool.lease() as dep:
        assert dep.browser is launched[0]


@pytest.mark.asyncio
async def test_pool_warm_up_and_drain(launched: list[FakeBrowser]):
    pool = BrowserPool(size=2, max_concurrent=0, max_uses=100)

    await pool.warm_up()
    assert len(launched) == 2

    await pool.drain()
    assert all(b.closed for b in launched)

    # After drain the pool no longer retains browsers for reuse.
    async with pool.lease() as dep:
        assert dep.browser is launched[2]
