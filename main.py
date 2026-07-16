from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import asynccontextmanager, suppress

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.browser_pool import browser_pool
from src.consts import (
    HOST,
    LOG_LEVEL,
    PORT,
    SESSION_REAP_INTERVAL,
    SESSION_TTL,
    VERSION,
)
from src.endpoints import health_check, router
from src.middlewares import LogRequest
from src.models import error_response
from src.session_store import run_reaper, session_store
from src.utils import get_browser, logger, resolve_proxy

logger.info("Using version %s", VERSION)
logger.info("Log level set to %s", logging.getLevelName(LOG_LEVEL))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Warm the browser pool, run the idle-session reaper, tear both down on shutdown."""
    reaper = None
    if SESSION_TTL > 0:
        reaper = asyncio.create_task(
            run_reaper(session_store, SESSION_TTL, SESSION_REAP_INTERVAL)
        )
    # Pre-launch warm browsers for the default (env) proxy. No-op when the pool is
    # disabled; guarded so a launch failure logs instead of blocking startup.
    try:
        await browser_pool.warm_up(resolve_proxy())
    except Exception:
        logger.exception("Browser pool warm-up failed; continuing without warm browsers")
    try:
        yield
    finally:
        if reaper is not None:
            reaper.cancel()
            # Let the cancellation land so the reaper isn't still touching the
            # store while we tear it down.
            with suppress(asyncio.CancelledError):
                await reaper
        await session_store.destroy_all()
        await browser_pool.drain()


app = FastAPI(
    debug=LOG_LEVEL == logging.DEBUG, log_level=LOG_LEVEL, lifespan=lifespan
)


@app.exception_handler(StarletteHTTPException)
async def flaresolverr_http_exception_handler(
    _request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """
    Render errors in FlareSolverr shape so clients read a real status/message.

    FastAPI's default {"detail": ...} body has no "status"/"message", so a
    FlareSolverr-style client sees an empty message and cannot tell "session
    gone, recreate it" from "backend wedged".
    """
    return JSONResponse(
        status_code=exc.status_code,
        content=error_response(str(exc.detail)),
    )


@app.exception_handler(RequestValidationError)
async def flaresolverr_validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Return malformed-request errors as JSON, never as a plain-text 500."""
    return JSONResponse(
        status_code=422,
        content=error_response(f"Invalid request: {exc.errors()}"),
    )


@app.exception_handler(Exception)
async def flaresolverr_unhandled_exception_handler(
    _request: Request, exc: Exception
) -> JSONResponse:
    """
    Last resort: keep even unexpected 500s as JSON.

    Starlette's default renders unhandled errors as a plain-text 500, which a
    FlareSolverr client reads as a broken backend and may react to by permanently
    disabling sessions or restarting the container. A JSON body avoids that.
    """
    logger.exception("Unhandled error on %s", _request.url.path)
    return JSONResponse(
        status_code=500,
        content=error_response(f"{type(exc).__name__}: {exc}"),
    )


app.add_middleware(GZipMiddleware)
app.add_middleware(LogRequest)

app.include_router(router=router)


async def init():
    """Initialize the application."""
    async for browser in get_browser():
        await health_check(browser)


if __name__ == "__main__":
    # Check for --init flag to run the app in development mode
    if "--init" in sys.argv:
        logger.info("Running initialization script...")
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(init())
        logger.info("Initialization complete.")
    else:
        uvicorn.run(app, host=HOST, port=PORT)
