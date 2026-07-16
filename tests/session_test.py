"""
Offline tests for persistent sessions and the /v1 command dispatcher.

These mock the browser (via `build_browser`) so they run without downloading or
launching Firefox. Network-dependent bypass tests live in `main_test.py`.
"""

from http import HTTPStatus
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from starlette.testclient import TestClient

import src.session_store as session_store_mod
from main import app
from src.endpoints import read_item
from src.models import LinkRequest
from src.session_store import SessionLimitError, SessionStore
from src.utils import BrowserDepClass

PLAYWRIGHT_TIMEOUT_MESSAGE = "timeout"


class FakePage:
    """Minimal async Page stand-in that never triggers the challenge path."""

    def __init__(self, title: str = "OK") -> None:
        self.url = "https://example.test/"
        self._title = title
        self.routes: list[object] = []

    async def goto(self, url: str, **_kwargs: object) -> SimpleNamespace:
        self.url = url
        return SimpleNamespace(
            status=HTTPStatus.OK, headers={"content-type": "text/html"}
        )

    async def wait_for_load_state(self, state: str = "", **_kwargs: object) -> None:
        return None

    async def title(self) -> str:
        return self._title

    async def evaluate(self, expression: str) -> object:
        if "navigator.userAgent" in expression:
            return "FakeUA/1.0"
        # Challenge DOM-marker probe: no challenge on the default fake page.
        return False

    async def content(self) -> str:
        return "<html>ok</html>"

    async def route(self, _pattern: str, handler: object) -> None:
        self.routes.append(handler)

    async def unroute(self, _pattern: str, handler: object) -> None:
        self.routes.remove(handler)


class FakeContext:
    async def cookies(self) -> list[dict[str, str]]:
        return [{"name": "cf_clearance", "value": "abc"}]


class _CountLocator:
    def __init__(self, count: int) -> None:
        self._count = count

    async def count(self) -> int:
        return self._count


class ChallengeThenClearPage(FakePage):
    """A Cloudflare interstitial that auto-clears after `clear_after` title checks."""

    def __init__(self, clear_after: int = 2) -> None:
        super().__init__()
        self._clear_after = clear_after
        self._checks = 0

    async def goto(self, url: str, **_kwargs: object) -> SimpleNamespace:
        self.url = url
        return SimpleNamespace(
            status=HTTPStatus.OK,
            headers={"server": "cloudflare", "content-type": "text/html"},
        )

    async def title(self) -> str:
        self._checks += 1
        return "Just a moment..." if self._checks <= self._clear_after else "Real Page"

    async def content(self) -> str:
        return "<html>real</html>"

    async def evaluate(self, expression: str) -> str:
        if "readyState" in expression:
            return "complete"
        return "FakeUA/1.0"

    def locator(self, _selector: str) -> _CountLocator:
        return _CountLocator(0)  # challenge-platform script already gone


class AlwaysChallengePage(ChallengeThenClearPage):
    """A challenge that never clears."""

    async def title(self) -> str:
        return "Just a moment..."


def fake_dep(title: str = "OK") -> BrowserDepClass:
    return BrowserDepClass(
        page=FakePage(title), solver=SimpleNamespace(), context=FakeContext()
    )


@pytest.fixture
def _mock_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace build_browser everywhere the session store reaches for it."""

    async def fake_build(_stack: object, _proxy: object = None) -> BrowserDepClass:
        return fake_dep()

    monkeypatch.setattr(session_store_mod, "build_browser", fake_build)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_mock_browser")
async def test_session_create_get_destroy():
    store = SessionStore()

    sid = await store.create()
    assert sid in store.list_ids()
    assert store.get(sid) is not None

    assert await store.destroy(sid) is True
    assert store.get(sid) is None
    # Destroying an unknown/already-gone session is a no-op, not an error.
    assert await store.destroy(sid) is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("_mock_browser")
async def test_session_explicit_id_is_idempotent():
    store = SessionStore()

    first = await store.create(session_id="my-session")
    second = await store.create(session_id="my-session")

    assert first == second == "my-session"
    assert store.list_ids() == ["my-session"]


@pytest.mark.asyncio
async def test_session_limit_enforced(monkeypatch: pytest.MonkeyPatch):
    async def fake_build(_stack: object, _proxy: object = None) -> BrowserDepClass:
        return fake_dep()

    monkeypatch.setattr(session_store_mod, "build_browser", fake_build)
    monkeypatch.setattr(session_store_mod, "MAX_SESSIONS", 1)

    store = SessionStore()
    await store.create()
    with pytest.raises(SessionLimitError):
        await store.create()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_mock_browser")
async def test_reap_idle_removes_stale_sessions():
    store = SessionStore()
    sid = await store.create()

    # Force the session to look old, then reap anything idle beyond 0 seconds.
    store.get(sid).last_used -= 10_000
    await store.reap_idle(ttl=0)

    assert store.get(sid) is None


@pytest.mark.usefixtures("_mock_browser")
def test_v1_session_dispatch_endpoints():
    with TestClient(app) as client:
        created = client.post("/v1", json={"cmd": "sessions.create"})
        assert created.status_code == HTTPStatus.OK
        body = created.json()
        assert body["status"] == "ok"
        sid = body["session"]
        assert sid

        listed = client.post("/v1", json={"cmd": "sessions.list"})
        assert sid in listed.json()["sessions"]

        solved = client.post(
            "/v1",
            json={"cmd": "request.get", "url": "https://example.test/", "session": sid},
        )
        assert solved.status_code == HTTPStatus.OK
        solution = solved.json()["solution"]
        assert solution["response"] == "<html>ok</html>"
        assert any(c["name"] == "cf_clearance" for c in solution["cookies"])

        destroyed = client.post(
            "/v1", json={"cmd": "sessions.destroy", "session": sid}
        )
        assert destroyed.status_code == HTTPStatus.OK
        assert sid not in client.post("/v1", json={"cmd": "sessions.list"}).json()[
            "sessions"
        ]


def test_v1_unknown_session_returns_flaresolverr_error():
    """A missing session must return a JSON status/message, not {"detail": ...}."""
    with TestClient(app) as client:
        response = client.post(
            "/v1",
            json={"cmd": "request.get", "url": "https://example.test/", "session": "nope"},
        )
    assert response.status_code == HTTPStatus.NOT_FOUND
    body = response.json()
    assert body["status"] == "error"
    assert "nope" in body["message"]
    assert "detail" not in body


def test_max_timeout_alias_and_units():
    """FlareSolverr sends maxTimeout in ms; native/default values are seconds."""
    assert LinkRequest(url="https://x.test/", maxTimeout=60000).max_timeout == 60
    assert LinkRequest(url="https://x.test/", maxTimeout=30000).max_timeout == 30
    assert LinkRequest(url="https://x.test/").max_timeout == 60  # default seconds
    assert LinkRequest.model_validate(
        {"url": "https://x.test/", "max_timeout": 120}
    ).max_timeout == 120  # small snake-case value stays seconds


@pytest.mark.asyncio
async def test_challenge_auto_clears_without_solver(monkeypatch: pytest.MonkeyPatch):
    """The interstitial self-clears; we return real content, no click-solver."""
    import src.endpoints as ep

    monkeypatch.setattr(ep, "_CHALLENGE_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(ep, "_CHALLENGE_AUTOSOLVE_WAIT", 1.0)

    # solver defaults to None — the normal, solver-free path.
    dep = BrowserDepClass(page=ChallengeThenClearPage(clear_after=2), context=FakeContext())
    resp = await ep.read_item(LinkRequest(url="https://x.test/"), dep)

    assert resp.solution.status == HTTPStatus.OK
    assert resp.solution.response == "<html>real</html>"


@pytest.mark.asyncio
async def test_challenge_never_clears_returns_408(monkeypatch: pytest.MonkeyPatch):
    """With no solver, a challenge that won't self-clear fails fast with 408."""
    import src.endpoints as ep

    monkeypatch.setattr(ep, "_CHALLENGE_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(ep, "_CHALLENGE_AUTOSOLVE_WAIT", 0.1)

    dep = BrowserDepClass(page=AlwaysChallengePage(), context=FakeContext())
    with pytest.raises(HTTPException) as exc:
        await ep.read_item(LinkRequest(url="https://x.test/"), dep)
    assert exc.value.status_code == HTTPStatus.REQUEST_TIMEOUT


@pytest.mark.asyncio
async def test_session_evicted_when_browser_crashes(monkeypatch: pytest.MonkeyPatch):
    """A dead browser (non-HTTP error) must not become a permanent zombie."""
    import src.endpoints as endpoints_mod
    from src.session_store import session_store

    class DeadPage(FakePage):
        async def goto(self, url: str, **_kwargs: object) -> object:
            raise RuntimeError("Target page, context or browser has been closed")

    async def fake_build(_stack: object, _proxy: object = None) -> BrowserDepClass:
        return BrowserDepClass(
            page=DeadPage(), solver=SimpleNamespace(), context=FakeContext()
        )

    monkeypatch.setattr(session_store_mod, "build_browser", fake_build)

    sid = await session_store.create()
    assert session_store.get(sid) is not None
    with pytest.raises(RuntimeError):
        await endpoints_mod._solve_in_session(
            LinkRequest(url="https://x.test/", session=sid)
        )
    # The crashed session is gone, so the next request recreates a fresh one.
    assert session_store.get(sid) is None


@pytest.mark.asyncio
async def test_networkidle_timeout_after_domcontentloaded_returns_content(
    monkeypatch: pytest.MonkeyPatch,
):
    """Do not fail pages that keep background requests open after DOM load."""
    # Force the (opt-in) networkidle wait so we exercise its timeout tolerance.
    monkeypatch.setattr("src.endpoints.SKIP_NETWORKIDLE", False)

    class Page(FakePage):
        async def wait_for_load_state(
            self, state: str = "", **_kwargs: object
        ) -> None:
            if state == "networkidle":
                raise PlaywrightTimeoutError(PLAYWRIGHT_TIMEOUT_MESSAGE)

    dep = BrowserDepClass(page=Page(), solver=SimpleNamespace(), context=FakeContext())
    response = await read_item(LinkRequest(url="https://example.test/login"), dep)

    assert response.status == "ok"
    assert response.solution.status == HTTPStatus.OK
    assert response.solution.response == "<html>ok</html>"


class RecordingSolver:
    """Solver stand-in that records whether a solve was attempted."""

    def __init__(self) -> None:
        self.called = False

    def solve_captcha(self, **_kwargs: object):
        self.called = True

        async def _noop() -> None:
            return None

        return _noop()


@pytest.mark.asyncio
async def test_cf_mitigated_header_triggers_solve():
    """The cf-mitigated response header must be treated as a challenge even without the title."""

    class Page(FakePage):
        async def goto(self, url: str, **_kwargs: object) -> SimpleNamespace:
            self.url = url
            return SimpleNamespace(
                status=HTTPStatus.FORBIDDEN,
                headers={"cf-mitigated": "challenge", "content-type": "text/html"},
            )

    solver = RecordingSolver()
    dep = BrowserDepClass(page=Page(), solver=solver, context=FakeContext())
    response = await read_item(LinkRequest(url="https://x.test/"), dep)

    assert solver.called is True
    assert response.solution.status == HTTPStatus.OK


@pytest.mark.asyncio
async def test_dom_markers_trigger_solve_on_cf_status():
    """A cloudflare-served block status with challenge DOM markers is a challenge."""

    class Page(FakePage):
        async def goto(self, url: str, **_kwargs: object) -> SimpleNamespace:
            self.url = url
            return SimpleNamespace(
                status=HTTPStatus.SERVICE_UNAVAILABLE,
                headers={"server": "cloudflare"},
            )

        async def evaluate(self, expression: str) -> object:
            if "navigator.userAgent" in expression:
                return "FakeUA/1.0"
            return True  # challenge markers present

    solver = RecordingSolver()
    dep = BrowserDepClass(page=Page(), solver=solver, context=FakeContext())
    response = await read_item(LinkRequest(url="https://x.test/"), dep)

    assert solver.called is True
    assert response.solution.status == HTTPStatus.OK


@pytest.mark.asyncio
async def test_plain_page_skips_dom_probe_and_solve():
    """A normal 200 must not solve, nor pay the DOM-marker probe."""

    class Page(FakePage):
        def __init__(self) -> None:
            super().__init__()
            self.marker_probes = 0

        async def evaluate(self, expression: str) -> object:
            if "navigator.userAgent" in expression:
                return "FakeUA/1.0"
            self.marker_probes += 1
            return False

    page = Page()
    solver = RecordingSolver()
    dep = BrowserDepClass(page=page, solver=solver, context=FakeContext())
    response = await read_item(LinkRequest(url="https://x.test/"), dep)

    assert solver.called is False
    assert page.marker_probes == 0
    assert response.solution.status == HTTPStatus.OK


@pytest.mark.asyncio
async def test_domcontentloaded_timeout_returns_408():
    """Fatal Playwright timeouts still return a controlled HTTP error."""

    class Page(FakePage):
        async def wait_for_load_state(
            self, state: str = "", **_kwargs: object
        ) -> None:
            raise PlaywrightTimeoutError(f"{state} {PLAYWRIGHT_TIMEOUT_MESSAGE}")

    dep = BrowserDepClass(page=Page(), solver=SimpleNamespace(), context=FakeContext())
    with pytest.raises(HTTPException) as exc:
        await read_item(LinkRequest(url="https://example.test/login"), dep)

    assert exc.value.status_code == HTTPStatus.REQUEST_TIMEOUT
