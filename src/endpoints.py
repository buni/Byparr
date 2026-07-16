import base64
import time
import warnings
from asyncio import sleep, wait_for
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import RedirectResponse
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright_captcha import CaptchaType

from src.browser_pool import browser_pool
from src.consts import (
    CHALLENGE_DOM_MARKERS_JS,
    CHALLENGE_TITLES,
    SKIP_NETWORKIDLE,
    WAIT_CHECKBOX_ATTEMPTS,
)
from src.models import (
    HealthcheckResponse,
    LinkRequest,
    LinkResponse,
    SessionResponse,
    SessionsListResponse,
    Solution,
)
from src.session_store import SessionLimitError, session_store
from src.utils import (
    BrowserDepClass,
    TimeoutTimer,
    get_browser,
    get_user_agent,
    logger,
    resolve_proxy,
)

# CF managed-challenge status codes worth a closer (DOM-level) look. Only these
# responses pay the extra marker check, so the common path stays free.
_CF_BLOCK_STATUSES = frozenset({403, 429, 503})

# A Cloudflare interstitial ("Just a moment...") is passed automatically by the
# stealth browser within a few seconds — there is no checkbox to click. Poll for
# it to clear on its own before falling back to the interactive click solver
# (which is only needed for managed/turnstile challenges). The interstitial
# clears in ~5s; the cap is generous headroom before we escalate.
_CHALLENGE_POLL_INTERVAL = 1.0
_CHALLENGE_AUTOSOLVE_WAIT = 25.0
# The cdn-cgi challenge-platform script is present only while the challenge page
# is showing; it is gone once the real content has loaded.
_CHALLENGE_SCRIPT_SELECTOR = 'script[src*="/cdn-cgi/challenge-platform/"]'

warnings.filterwarnings("ignore", category=SyntaxWarning)


router = APIRouter()

BrowserDep = Annotated[BrowserDepClass, Depends(get_browser)]


@router.get("/", include_in_schema=False)
def read_root():
    """Redirect to /docs."""
    logger.debug("Redirecting to /docs")
    return RedirectResponse(url="/docs", status_code=301)


@router.get("/health")
async def health_check(sb: BrowserDep):
    """Health check endpoint."""
    health_check_request = await read_item(
        LinkRequest.model_construct(url="https://google.com"),
        sb,
    )

    if health_check_request.solution.status != HTTPStatus.OK:
        raise HTTPException(
            status_code=500,
            detail="Health check failed",
        )

    return HealthcheckResponse(user_agent=health_check_request.solution.user_agent)


@router.post("/v1")
async def v1(
    request: LinkRequest,
    x_proxy_server: Annotated[
        str | None,
        Header(
            alias="X-Proxy-Server",
            description="Override proxy server for this request in protocol://host:port format.",
        ),
    ] = None,
    x_proxy_username: Annotated[str | None, Header(alias="X-Proxy-Username")] = None,
    x_proxy_password: Annotated[str | None, Header(alias="X-Proxy-Password")] = None,
) -> LinkResponse | SessionResponse | SessionsListResponse:
    """
    FlareSolverr-compatible entrypoint.

    Dispatches on `cmd`: `sessions.create` / `sessions.list` / `sessions.destroy`
    manage persistent browser sessions; anything else (e.g. `request.get`) solves
    the URL, reusing a session's browser when `session` is set.
    """
    proxy_config = resolve_proxy(x_proxy_server, x_proxy_username, x_proxy_password)

    if request.cmd == "sessions.create":
        return await _create_session(request, proxy_config)
    if request.cmd == "sessions.list":
        return SessionsListResponse(sessions=session_store.list_ids())
    if request.cmd == "sessions.destroy":
        return await _destroy_session(request)

    return await _solve(request, proxy_config)


async def _create_session(
    request: LinkRequest,
    proxy_config: dict[str, str | None] | None,
) -> SessionResponse:
    try:
        session_id = await session_store.create(
            session_id=request.session or None,
            proxy_config=proxy_config,
        )
    except SessionLimitError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return SessionResponse(
        session=session_id,
        message="Session created successfully",
    )


async def _destroy_session(request: LinkRequest) -> SessionResponse:
    if not request.session:
        raise HTTPException(status_code=400, detail="No session id provided")
    if not await session_store.destroy(request.session):
        raise HTTPException(
            status_code=404, detail=f"Session {request.session} not found"
        )
    return SessionResponse(
        session=request.session,
        message="The session has been removed.",
    )


async def _solve(
    request: LinkRequest,
    proxy_config: dict[str, str | None] | None,
) -> LinkResponse:
    """Run a solve, reusing a session's browser or an ephemeral one."""
    if request.session:
        return await _solve_in_session(request)

    async with browser_pool.lease(proxy_config) as dep:
        return await read_item(request, dep)


async def _solve_in_session(request: LinkRequest) -> LinkResponse:
    session = session_store.get(request.session)
    if session is None:
        raise HTTPException(
            status_code=404, detail=f"Session {request.session} not found"
        )
    session.touch()

    # A crash inside the browser (dead page/context) surfaces as a non-HTTP
    # exception; evict the session so the next request gets a fresh browser
    # instead of hammering a wedged one forever. A plain HTTPException (e.g. a
    # 408 on a slow page) leaves the session intact for a retry.
    evict = False
    try:
        # Serialize per-session: one page cannot handle concurrent navigations.
        async with session.lock:
            result = await read_item(request, session.dep)
            session.touch()
            return result
    except HTTPException:
        raise
    except BaseException:
        evict = True
        raise
    finally:
        if evict:
            logger.warning("Evicting wedged session %s", request.session)
            await session_store.destroy(request.session)


async def _is_challenge(
    dep: BrowserDepClass, status: int, headers: dict[str, Any]
) -> bool:
    """
    Decide whether the current page is a Cloudflare challenge.

    Cheap signals first (both already in hand): the interstitial title and the
    `cf-mitigated` response header — the modern, language-agnostic marker present on
    managed challenges (Turnstile and localized interstitials the title map misses).
    Only when the response otherwise looks like a CF block (challenge status code +
    cloudflare server) do we pay a DOM-marker probe, so the common non-challenge path
    stays free of extra round-trips.
    """
    lowered = {k.lower(): v for k, v in headers.items()}
    if await dep.page.title() in CHALLENGE_TITLES:
        return True
    if "cf-mitigated" in lowered:
        return True
    is_cf = status in _CF_BLOCK_STATUSES and "cloudflare" in lowered.get(
        "server", ""
    ).lower()
    if is_cf:
        return bool(await dep.page.evaluate(CHALLENGE_DOM_MARKERS_JS))
    return False


async def _challenge_cleared(dep: BrowserDepClass) -> bool:
    """
    Live check: has the interstitial navigated to fully-loaded real content?

    Uses only current-page signals (title, the challenge-platform script, and the
    document's own readyState), not the original response headers, since those go
    stale once the page auto-navigates. The readyState gate matters because the
    interstitial flips the title early — while the real DOM is still parsing —
    so a title-only check would capture a near-empty transitional shell.
    """
    try:
        if await dep.page.title() in CHALLENGE_TITLES:
            return False
        if await dep.page.locator(_CHALLENGE_SCRIPT_SELECTOR).count() != 0:
            return False
        # "loading" = still parsing; "interactive"/"complete" = DOM is available.
        return await dep.page.evaluate("document.readyState") != "loading"
    except Exception:
        # Execution context destroyed mid-navigation — not cleared yet.
        logger.debug("Challenge-clear probe hit a navigation; retrying", exc_info=True)
        return False


async def _await_challenge_clear(dep: BrowserDepClass, timer: TimeoutTimer) -> bool:
    """Poll until the challenge auto-clears within the budget; True if it cleared."""
    budget = min(_CHALLENGE_AUTOSOLVE_WAIT, timer.remaining())
    waited = 0.0
    while waited < budget:
        if await _challenge_cleared(dep):
            return True
        await sleep(_CHALLENGE_POLL_INTERVAL)
        waited += _CHALLENGE_POLL_INTERVAL
    return await _challenge_cleared(dep)


async def read_item(request: LinkRequest, dep: BrowserDepClass) -> LinkResponse:
    """Solve the challenge for `request.url` using the browser in `dep`."""
    start_time = int(time.time() * 1000)

    timer = TimeoutTimer(duration=request.max_timeout)

    request.url = request.url.replace('"', "").strip()

    block_media_handler = None
    if request.block_media:

        async def block_media_route(route):
            # Block only heavy media (images, audio/video); fonts are cheap and a
            # browser that never requests them is more anomalous to anti-bot scoring
            # than one that skips large media. See the block_media stealth note in
            # the README.
            if route.request.resource_type in ("image", "media"):
                await route.abort()
            else:
                await route.continue_()

        block_media_handler = block_media_route
        await dep.page.route("**/*", block_media_handler)

    try:
        # wait_until="commit" returns as soon as the response is committed (status +
        # headers are available for the PDF/content-type check below), leaving the
        # explicit load-state waits to govern instead of also blocking on "load".
        page_request = await dep.page.goto(
            request.url, wait_until="commit", timeout=timer.remaining() * 1000
        )
        status = page_request.status if page_request else HTTPStatus.OK
        headers = page_request.headers if page_request else {}
        await dep.page.wait_for_load_state(
            state="domcontentloaded", timeout=timer.remaining() * 1000
        )

        if await _is_challenge(dep, status, headers):
            logger.info("Challenge detected, waiting for it to clear...")
            # The interstitial is auto-passed by the stealth browser; wait for it
            # rather than immediately hunting a checkbox that isn't there.
            if await _await_challenge_clear(dep, timer):
                logger.info("Challenge cleared automatically.")
                # Clearing navigates to the real page; let its DOM load before we
                # read content, or we'd capture the near-empty transitional shell.
                await dep.page.wait_for_load_state(
                    "domcontentloaded", timeout=timer.remaining() * 1000
                )
                status = HTTPStatus.OK
            elif dep.solver is not None:
                # Didn't self-clear (managed/turnstile) and the click-solver is
                # enabled: fall back to it with the remaining budget.
                logger.info(
                    "Challenge did not auto-clear; attempting interactive solve..."
                )
                await wait_for(
                    dep.solver.solve_captcha(  # pyright: ignore[reportUnknownMemberType,reportUnknownArgumentType]
                        captcha_container=dep.page,
                        captcha_type=CaptchaType.CLOUDFLARE_INTERSTITIAL,
                        wait_checkbox_attempts=WAIT_CHECKBOX_ATTEMPTS,
                        wait_checkbox_delay=0.5,
                    ),
                    timeout=timer.remaining(),
                )
                status = HTTPStatus.OK
            else:
                logger.warning("Challenge did not clear within the timeout budget")
                raise HTTPException(
                    status_code=408,
                    detail="Challenge did not clear within the timeout budget",
                )
            logger.debug("Challenge handled.")
        elif not SKIP_NETWORKIDLE:
            try:
                await dep.page.wait_for_load_state(
                    "networkidle", timeout=timer.remaining() * 1000
                )
            except PlaywrightTimeoutError:
                # Some pages keep background requests open indefinitely after the
                # DOM is ready (analytics, websockets). The DOM already loaded, so
                # return what we have instead of failing the whole request.
                logger.warning(
                    "Timed out waiting for networkidle after domcontentloaded; continuing"
                )
    except (TimeoutError, PlaywrightTimeoutError) as e:
        logger.error("Timed out while loading the page or solving the challenge")
        raise HTTPException(
            status_code=408,
            detail="Timed out while loading the page or solving the challenge",
        ) from e
    finally:
        if block_media_handler is not None:
            # Reused session pages persist, so drop the route or handlers stack up.
            # Best-effort: on a dead/closed page unroute would raise and mask the
            # real error (e.g. the 408 above).
            try:
                await dep.page.unroute("**/*", block_media_handler)
            except Exception:
                logger.debug("Failed to unroute block_media handler", exc_info=True)

    cookies = await dep.context.cookies()

    content_type = "text/html"
    response_content = ""

    if request.return_only_cookies:
        response_content = ""
    elif page_request and page_request.headers.get("content-type", "").startswith(
        "application/pdf"
    ):
        content_type = "application/pdf"
        try:
            fetch_response = await dep.page.request.fetch(dep.page.url)
            response_content = base64.b64encode(await fetch_response.body()).decode(
                "ascii"
            )
        except Exception:
            logger.exception("Failed to fetch PDF bytes, falling back to viewer HTML")
            content_type = "text/html"
            response_content = await dep.page.content()
    else:
        response_content = await dep.page.content()

    return LinkResponse(
        message="Success",
        solution=Solution(
            user_agent=await get_user_agent(dep),
            url=dep.page.url,
            status=status,
            cookies=cookies,
            headers=page_request.headers if page_request else {},
            response=response_content,
            content_type=content_type,
        ),
        start_timestamp=start_time,
    )
