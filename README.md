# Byparr

<p align="center">
   <img src="icon/logo-byparr.svg" alt="Byparr logo" width="120" />
</p>

> [!IMPORTANT]
> This software does not **guarantee** (only greatly increases the chance) that any challenge will be bypassed. While this tool passes the initial browser check, Cloudflare and other captcha providers likely require valid network traffic originating from the user’s public IP address to mark a connection as legitimate. If any website does not pass the challenge, please run troubleshooting steps and check if other websites work before you create an GitHub issue.

## Options

| Environment Variable | Default   | Description                                                                                                                                                       |
| -------------------- | --------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `HOST`               | `0.0.0.0` | Host address to bind the server to. Use `0.0.0.0` to bind to all IPv4 interfaces, `::` for all IPv6 interfaces, or `127.0.0.1`/`localhost` for local access only. |
| `PORT`               | `8191`    | Port to bind the server to.                                                                                                                                       |
| `PROXY_SERVER`       | None      | Proxy to use in format: `protocol://host:port`.                                                                                                                   |
| `PROXY_USERNAME`     | None      | Username for proxy authentication.                                                                                                                                |
| `PROXY_PASSWORD`     | None      | Password for proxy authentication.                                                                                                                                |
| `LOW_MEMORY`         | `true`    | Disable Firefox bfcache and memory/disk cache so long-lived session browsers keep RAM flat instead of growing ~30MB per visited page until OOM.                    |
| `FIREFOX_PREFS`      | `{}`      | Extra Firefox prefs as a JSON object, overlaid on the `LOW_MEMORY` defaults, e.g. `FIREFOX_PREFS='{"dom.ipc.processCount": 1}'`.                                    |
| `MAX_SESSIONS`       | `20`      | Maximum number of concurrent persistent sessions (see below).                                                                                                      |
| `SESSION_TTL`        | `0`       | Seconds an idle session is kept before it is reaped. `0` (default) keeps sessions until the client destroys them, matching FlareSolverr. Set `> 0` to auto-reap.    |
| `BROWSER_POOL_SIZE`  | `0`       | Keep this many browsers pre-launched and reuse them for non-session `/v1` requests, skipping the ~2-5s Firefox cold start (each request still gets a fresh context). `0` disables (build/teardown per request). Warm browsers cost ~300-500MB RAM each at rest — see below. |
| `MAX_CONCURRENT_BROWSERS` | `0`  | Hard cap on browsers launched at once for non-session solves, so a request burst can't spawn unbounded Firefox processes and OOM the host. `0` means unlimited. Does not apply to sessions (bounded by `MAX_SESSIONS`).                                                     |
| `BROWSER_MAX_USES`   | `40`      | Recycle a pooled browser after this many reuses so its stealth fingerprint rotates over time. Only relevant when `BROWSER_POOL_SIZE > 0`.                            |
| `SKIP_NETWORKIDLE`   | `true`    | Skip the `networkidle` wait after DOM load. `cf_clearance` is set during the solve, not networkidle, so for cleared/plain pages it is pure latency (and often never fires). Set `false` to wait until the network goes quiet.                                              |
| `WAIT_CHECKBOX_ATTEMPTS` | `3`   | Attempts to find/click the challenge checkbox per solve pass before giving up. Higher is more tolerant of slow-rendering Turnstile widgets; the request's `maxTimeout` is still the overall bound. Only used when `USE_CLICK_SOLVER` is on.                                    |
| `USE_CLICK_SOLVER`   | `false`   | Attach the interactive click-solver. **Off by default:** its init script patches `attachShadow`, which stops Cloudflare's interstitial from auto-passing on the stealth browser (and the click flow can't reach the challenge iframe on this Firefox build anyway). With it off, the interstitial self-clears in a few seconds. Turn on only for a backend where the click flow works. |
| `BLOCK_MEDIA`        | `false`   | Block images and media (not fonts) from loading. Saves bandwidth, but a browser that never fetches media is a mild anti-bot signal — leave off for stealth-sensitive targets. Can also be set per request via `blockMedia`.                                                |

## Persistent sessions

On sites that present a Cloudflare challenge on **every** page, solving from scratch each request is slow (~20-26s per page) and spins up a fresh browser each time (RAM stacks up under concurrency). Byparr supports FlareSolverr-style sessions that keep one browser + context + page alive so `cf_clearance` is reused — first page solves once, subsequent pages are 2-4s with no re-solve.

```bash
# Create a session (optionally pass your own "session" id)
curl -s localhost:8191/v1 -H 'Content-Type: application/json' \
  -d '{"cmd": "sessions.create"}'
# -> {"status":"ok","session":"<id>","message":"Session created successfully", ...}

# Reuse it — no re-solve on already-cleared origins
curl -s localhost:8191/v1 -H 'Content-Type: application/json' \
  -d '{"cmd": "request.get", "url": "https://example.com/page", "session": "<id>"}'

curl -s localhost:8191/v1 -H 'Content-Type: application/json' -d '{"cmd": "sessions.list"}'
curl -s localhost:8191/v1 -H 'Content-Type: application/json' -d '{"cmd": "sessions.destroy", "session": "<id>"}'
```

Requests to the same session are serialized (one page can't service concurrent navigations). A session whose browser crashes is evicted automatically, so the next request gets a fresh one. Sessions live until you destroy them (or `SESSION_TTL` if set); all sessions are torn down on shutdown. Without a `session`, `/v1` behaves exactly as before — an ephemeral browser per request.

## Warm browser pool

Non-session `/v1` requests launch a fresh Firefox and tear it down afterwards, so
each pays the ~2-5s browser cold start. Set `BROWSER_POOL_SIZE` to keep that many
browsers warm and reuse them across requests — the common case then skips the cold
start entirely. Each request still gets its own browser context, so cookies and
storage stay isolated between requests; only the (expensive) browser process is
shared.

```bash
# Keep 2 browsers warm, cap concurrent browser launches at 8
BROWSER_POOL_SIZE=2 MAX_CONCURRENT_BROWSERS=8 uv run main.py
```

Trade-offs: warm browsers hold ~300-500MB RAM each at rest, and a pooled browser
keeps one stealth fingerprint until it is recycled (`BROWSER_MAX_USES`, default 40
reuses). Warm browsers are only reused for requests with a matching proxy, so if you
send a different proxy per request (via the `X-Proxy-*` headers), those requests fall
back to building an ephemeral browser. `MAX_CONCURRENT_BROWSERS` bounds how many
browsers can be launched at once for non-session solves, protecting the host from an
OOM under a request burst (it does not apply to sessions, which are bounded by
`MAX_SESSIONS`).

## Proxy Recommendation

Recently I've partnered with a _new in town_ proxy service - ProxyBase - to offer affordable proxy services that seems to work seamlessly with Byparr! Using my affiliate code `byparr` (case sensitive!) when signing up will not only get you access to their cost-effective (**$0.69/GB with occasional promotions** _at the time of writing_) proxy network but will also help support the continued development of this project. ProxyBase's proxies can significantly improve your success rate when bypassing anti-bot challenges. [Check out ProxyBase](https://client.proxybase.org/signup?ref=byparr) and enhance your Byparr experience!

## Tags

- `v*.*.*`/`latest` - Releases considered stable
- `main` - Latest release from main branch (untested)
- `pr-{number}` - Pull request images for testing (automatically cleaned up when PR closes)

## Usage

> [!IMPORTANT]
> Support for NAS devices (like Synology) is minimal. Please report issues, but do not expect it to be fixed quickly. The only ARM device I have is a free Ampere Oracle VM, so I can only test ARM support on that. See [#22](https://github.com/ThePhaseless/Byparr/issues/22) and [#3](https://github.com/ThePhaseless/Byparr/issues/3)

### Docker Compose setup

1. Review settings in `compose.yaml`.
2. Start the service:

```bash
docker compose up -d
```

### Docker install

1. Pull and run the image:

   ```bash
   docker run -p 8191:8191 ghcr.io/thephaseless/byparr:latest
   ```

2. Optional: set env vars using `-e` or `--env-file`.

### Local install

1. Install ([or update when Python version changes](https://github.com/astral-sh/uv/issues/17887)) [uv](https://docs.astral.sh/uv/getting-started/installation/).
2. Clone this repo - `git clone https://github.com/ThePhaseless/Byparr`
3. Run `uv run main.py`
4. Enjoy!

### API Docs

Once running, open:

- `http://localhost:8191/docs`
- `http://localhost:8191/` (redirects to `/docs`)

## Troubleshooting

### Docker troubleshooting

1. Clone repo to the host that has issues with Byparr.
2. Run `docker build --target test .`
3. Depending of the build success:
   1. If run successfully, try updating container or if already on newest stable release create an issue for creating new release with new dependencies
   2. If build fails, try troubleshooting on another host/using other method

#### Proxmox OCI / LXC browser launch errors

If you are running Byparr as an OCI container in Proxmox (or another LXC-based setup) and see a `FileNotFoundError` from `multiprocessing.synchronize`/`camoufox` when processing requests, increase the service's shared memory in `compose.yaml`:

```yaml
services:
  byparr:
    shm_size: 512mb
    stdin_open: true
    tty: true
```

`shm_size: 512mb` is usually enough; `stdin_open` and `tty` are only needed if your orchestrator runs the container without a TTY.

### Local troubleshooting

1. Download [uv](https://docs.astral.sh/uv/getting-started/installation/)
2. Download dependencies using `uv sync --group test`
3. Run tests with `uv run pytest --retries 3` (You can add `-n auto` for parallelization)
4. If you see any `F` character in terminal, that means test failed even after retries.
5. Depending of the test success:
   1. If run successfully, try updating container or if already on newest stable release create an issue for creating new release with new dependencies
   2. If test fails, try troubleshooting on another host/using other method
