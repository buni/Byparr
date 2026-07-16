# Ubuntu is required by playwright.
# Pin to 24.04 LTS: ubuntu:latest floats to 26.04, which Playwright 1.58
# cannot install firefox deps for (no libgtk-3 -> camoufox fails to launch).
FROM ubuntu:24.04 AS base

ARG GITHUB_BUILD=false \
    VERSION

ENV GITHUB_BUILD=${GITHUB_BUILD}\
    VERSION=${VERSION}\
    DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    # prevents python creating .pyc files
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    # keep uv's cache out of /cache (which ships in the image) so it can live
    # in a BuildKit cache mount instead of the layer
    UV_CACHE_DIR=/uv-cache \
    # pin the managed-python location so later stages can COPY --from it
    # (the default lands under $HOME, which is /tmp here)
    UV_PYTHON_INSTALL_DIR=/python \
    PORT=8191 \
    XDG_CACHE_HOME=/cache \
    HOME=/tmp

# Ubuntu's docker-clean hook deletes .deb archives after install, which would
# defeat the apt cache mounts below.
RUN rm -f /etc/apt/apt.conf.d/docker-clean &&\
    echo 'Binary::apt::APT::Keep-Downloaded-Packages "true";' >/etc/apt/apt.conf.d/keep-cache
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update &&\
    apt-get install -y --no-install-recommends curl ca-certificates git tini
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

FROM base AS devcontainer
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    --mount=type=cache,target=/uv-cache \
    apt-get update &&\
    apt-get install -y --no-install-recommends git &&\
    uvx playwright install-deps firefox &&\
    uvx --from git+https://github.com/feder-cr/invisible_playwright.git python -m invisible_playwright fetch
ENTRYPOINT [ "sleep", "infinity" ]

# The three heavy steps below (firefox system deps, python deps, browser
# download) are independent stages so BuildKit runs them in parallel.

# System libraries firefox needs at runtime. Version-pinned to match uv.lock
# so the layer only rebuilds when the pin changes (keep in sync on playwright
# bumps; a minor drift is harmless — the dep list barely changes).
FROM base AS sysdeps
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    --mount=type=cache,target=/uv-cache \
    apt-get update &&\
    uvx playwright@1.60.0 install-deps firefox

FROM base AS deps
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/uv-cache uv sync

# Patched firefox download (~a few hundred MB into /cache). Built FROM deps so
# it uses the locked invisible_playwright version; re-runs only on lock changes.
FROM deps AS browser
RUN mkdir -p /cache &&\
    uv run python -m invisible_playwright fetch

FROM sysdeps AS app
WORKDIR /app
COPY --from=deps /python /python
COPY --from=deps /app /app
COPY --from=browser /cache /cache

COPY . .

# Make app and cache world-readable; cache must be writable for runtime browser/profile data
RUN chmod -R o+rX /app /cache /python &&\
    chmod -R o+w /cache

FROM app AS test
RUN --mount=type=cache,target=/uv-cache \
    uv sync --group test &&\
    uv run pytest --retries 3 -n auto

FROM app
USER 1000
EXPOSE $PORT
HEALTHCHECK --interval=15m --timeout=30s --start-period=5s --retries=3 CMD curl "http://127.0.0.1:${PORT}/health"
ENTRYPOINT ["tini", "--", "/app/.venv/bin/python", "main.py"]
