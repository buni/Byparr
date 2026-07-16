"""
Persistent-session store for FlareSolverr-style `sessions.*` commands.

A session keeps one browser + context + page + solver alive across requests so
`cf_clearance` (and the rest of the challenge state) is reused instead of paying
a full Cloudflare solve on every call. Each session serializes its own requests
with a lock, since a single page cannot service concurrent navigations.
"""

import asyncio
import secrets
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field

from src.consts import MAX_SESSIONS, SESSION_TTL
from src.utils import BrowserDepClass, ProxyConfig, build_browser, logger


class SessionLimitError(Exception):
    """Raised when creating a session would exceed MAX_SESSIONS."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"Maximum number of sessions ({limit}) reached")


@dataclass
class Session:
    id: str
    dep: BrowserDepClass
    stack: AsyncExitStack
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = field(default_factory=time.monotonic)

    def touch(self) -> None:
        """Mark the session as just used, resetting its idle timer."""
        self.last_used = time.monotonic()


class SessionStore:
    """In-memory store of live browser sessions, keyed by session id."""

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        # Serializes create/destroy so the MAX_SESSIONS check and browser launch
        # can't race with each other.
        self._mutation_lock = asyncio.Lock()

    async def create(
        self,
        session_id: str | None = None,
        proxy_config: ProxyConfig | None = None,
    ) -> str:
        """Create a session (or return an existing id unchanged) and warm its browser."""
        async with self._mutation_lock:
            if session_id and (existing := self._sessions.get(session_id)):
                existing.touch()
                return session_id
            if len(self._sessions) >= MAX_SESSIONS:
                raise SessionLimitError(MAX_SESSIONS)

            sid = session_id or secrets.token_hex(16)
            stack = AsyncExitStack()
            try:
                dep = await build_browser(stack, proxy_config)
            except BaseException:
                await stack.aclose()
                raise

            self._sessions[sid] = Session(id=sid, dep=dep, stack=stack)
            logger.info("Created session %s (%d active)", sid, len(self._sessions))
            return sid

    def get(self, session_id: str) -> Session | None:
        """Return the live session for `session_id`, or None if unknown."""
        return self._sessions.get(session_id)

    def list_ids(self) -> list[str]:
        """Return the ids of all live sessions."""
        return list(self._sessions)

    async def destroy(self, session_id: str) -> bool:
        """
        Tear down a session's browser. Returns False if the id was unknown.

        The session is removed from the map first so no new request can grab it,
        then its lock is awaited so an in-flight request finishes before teardown.
        """
        session = self._sessions.pop(session_id, None)
        if session is None:
            return False
        async with session.lock:
            await session.stack.aclose()
        logger.info("Destroyed session %s (%d active)", session_id, len(self._sessions))
        return True

    async def destroy_all(self) -> None:
        """Tear down every session (used on shutdown)."""
        for session_id in self.list_ids():
            await self.destroy(session_id)

    async def reap_idle(self, ttl: int) -> None:
        """
        Destroy sessions idle for longer than `ttl` seconds and not in use.

        Idleness is re-checked immediately before each teardown (with no await in
        between the check and the pop), so a session that gets used while an
        earlier session is being torn down is not destroyed out from under it.
        """
        for sid in self.list_ids():
            session = self._sessions.get(sid)
            if session is None:
                continue
            if time.monotonic() - session.last_used <= ttl or session.lock.locked():
                continue
            logger.info("Reaping idle session %s", sid)
            await self.destroy(sid)


session_store = SessionStore()


async def run_reaper(store: SessionStore, ttl: int, interval: int) -> None:
    """Background loop that periodically reaps idle sessions until cancelled."""
    while True:
        await asyncio.sleep(interval)
        try:
            await store.reap_idle(ttl)
        except Exception:
            logger.exception("Session reaper iteration failed")


__all__ = [
    "SESSION_TTL",
    "Session",
    "SessionLimitError",
    "SessionStore",
    "run_reaper",
    "session_store",
]
