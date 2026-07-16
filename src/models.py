from __future__ import annotations

import time
from http.client import INTERNAL_SERVER_ERROR
from typing import Any

from playwright.sync_api import Cookie
from pydantic import BaseModel, Field, field_validator
from pydantic.alias_generators import to_camel

from src import consts

# Timeouts at or above this are assumed to be milliseconds (FlareSolverr's unit,
# e.g. maxTimeout=60000). Smaller values are treated as seconds (Byparr's native
# field and the default). Keeps both conventions yielding sane second values.
_MILLISECONDS_THRESHOLD = 1000


def error_response(message: str) -> dict[str, Any]:
    """FlareSolverr-shaped error body: {"status": "error", "message": ...}."""
    now = int(time.time() * 1000)
    return {
        "status": "error",
        "message": message,
        "startTimestamp": now,
        "endTimestamp": now,
        "version": consts.VERSION,
    }


class LinkRequest(BaseModel):
    model_config = {"populate_by_name": True}

    cmd: str = Field(
        default="request.get",
        description="Type of request, currently only supports GET requests. This string is purely for compatibility with FlareSolverr.",
    )
    url: str = Field(pattern=r"^https?://", default="https://")
    session: str = Field(
        default="",
        description="Reuse a persistent session created via sessions.create so the "
        "browser (and its cf_clearance) is shared across requests.",
    )
    max_timeout: int = Field(
        default=60,
        alias="maxTimeout",
        description="Maximum timeout for resolving the anti-bot challenge. FlareSolverr "
        "clients send milliseconds (e.g. 60000); values >= 1000 are read as ms, smaller "
        "values as seconds.",
    )

    @field_validator("max_timeout", mode="after")
    @classmethod
    def _normalize_timeout(cls, value: int) -> int:
        # FlareSolverr sends ms; Byparr's native field and default are seconds.
        return value // 1000 if value >= _MILLISECONDS_THRESHOLD else value
    block_media: bool = Field(
        default=consts.BLOCK_MEDIA,
        alias="blockMedia",
        description="Block image, media, and font resources from loading.",
    )
    return_only_cookies: bool = Field(
        default=consts.RETURN_ONLY_COOKIES,
        alias="returnOnlyCookies",
        description="Return only cookies, skip the page HTML content in the response.",
    )


class HealthcheckResponse(BaseModel):
    model_config = {"alias_generator": to_camel, "populate_by_name": True}
    msg: str = "Byparr is working!"
    version: str = consts.VERSION
    user_agent: str


class Solution(BaseModel):
    model_config = {"alias_generator": to_camel, "populate_by_name": True}
    url: str
    status: int
    cookies: list[Cookie] = []
    user_agent: str = ""
    headers: dict[str, Any] = {}
    response: str = ""
    content_type: str = Field(default="text/html", alias="contentType")


class LinkResponse(BaseModel):
    model_config = {"alias_generator": to_camel, "populate_by_name": True}
    status: str = "ok"
    message: str
    solution: Solution
    start_timestamp: int
    end_timestamp: int = Field(default_factory=lambda: int(time.time() * 1000))
    version: str = consts.VERSION

    @classmethod
    def invalid(cls, url: str):
        """
        Return an invalid LinkResponse with default error values.

        This method is used to generate a response indicating an invalid request.
        """
        return cls(
            status="error",
            message="Invalid request",
            solution=Solution(url=url, status=INTERNAL_SERVER_ERROR),
            start_timestamp=int(time.time() * 1000),
        )


class SessionResponse(BaseModel):
    """FlareSolverr-style response for sessions.create / sessions.destroy."""

    model_config = {"alias_generator": to_camel, "populate_by_name": True}
    status: str = "ok"
    message: str = ""
    session: str = ""
    start_timestamp: int = Field(default_factory=lambda: int(time.time() * 1000))
    end_timestamp: int = Field(default_factory=lambda: int(time.time() * 1000))
    version: str = consts.VERSION


class SessionsListResponse(BaseModel):
    """FlareSolverr-style response for sessions.list."""

    model_config = {"alias_generator": to_camel, "populate_by_name": True}
    status: str = "ok"
    message: str = ""
    sessions: list[str] = []
    start_timestamp: int = Field(default_factory=lambda: int(time.time() * 1000))
    end_timestamp: int = Field(default_factory=lambda: int(time.time() * 1000))
    version: str = consts.VERSION
