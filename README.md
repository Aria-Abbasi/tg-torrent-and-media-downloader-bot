# Telegram Torrent & Media Downloader

A private Telegram console for a home server. Authorised users paste direct HTTP files,
magnet links, .torrent URLs, or media pages. The bot detects the source, offers a format
picker for videos, queues work through aria2 or yt-dlp, and keeps **one self-updating
message** per download with progress, speed, ETA, connections, and free disk space.
Finished files become time-limited signed links, while a disk guard keeps the host from
filling up.

```
                                   ┌──────────────────────────────┐
  Telegram  ──────────────────────▶│  aiogram 3 Dispatcher        │
  (commands, buttons, FSM)          │  allowlist middleware        │
                                   └──────────────┬───────────────┘
                                                  │
                          ┌───────────────────────┼────────────────────────┐
                          ▼                       ▼                        ▼
                   DownloadManager          FastAPI companion       APScheduler
                   ├── aria2 JSON-RPC       ├── /d/{token}           ├── expire links
                   ├── yt-dlp subprocess    ├── /healthz              ├── retention cleanup
                   ├── progress renderer    ├── /api/stats            ├── disk alerts
                   └── signed links         └── /api/cleanup
                          │                       │
                          ▼                       ▼
                   SQLite (WAL)  ◀──────────  signed-link nonces
                          │
                          ▼
                   shared download volume
```

## Why it exists

Remote download managers are usually either a web UI you do not want to expose, or a
handful of shell scripts wired to a chat bot with no queue, no ownership checks, and no
disk policy. This project is the middle ground: a small, auditable service that gives
trusted people a chat interface to a home server, with the operational details that make
it safe to leave running.

The bot is deliberately **private**: an explicit allowlist middleware rejects every
message and callback from anyone else before routing. There is no public sign-up, no
multi-tenant SaaS layer, and no telemetry.

## Features

- Source detection for HTTP(S) files, magnets, .torrent URLs, and media pages.
- Aria2 JSON-RPC client with a secret token, typed status parsing, pause/resume/remove,
  global stats, and bounded timeouts.
- yt-dlp adapter with metadata probing, 1080p/720p MP3 format mapping, custom progress
  delimiters, process-group cancellation, size and duration limits.
- SQLite in WAL mode with foreign keys, transactions, repositories, and restart recovery.
- One editable Telegram message per job, rate-limited to avoid API floods.
- Signed HMAC-SHA256 download links with expiry, use limits, revocation, Range support,
  and strict path containment.
- Disk preflight checks, warning thresholds, retention cleanup, and admin-only cleanup.
- FastAPI dashboard, health check, aggregate stats, and an authenticated cleanup endpoint.
- Docker image with aria2 and ffmpeg, non-root runtime, health check, and persistent volume.
- 160 offline tests that build real aiogram updates and mock every external surface.

## Architecture

```mermaid
flowchart LR
    U[Telegram user] -->|message or callback| D[aiogram Dispatcher]
    D --> A[Allowlist middleware]
    A --> R[Routers and FSM]
    R --> M[DownloadManager]
    M --> AR[aria2 JSON-RPC]
    M --> YT[yt-dlp process]
    AR --> VOL[(Download volume)]
    YT --> VOL
    M --> DB[(SQLite WAL)]
    R --> DB
    DB --> WEB[FastAPI companion]
    VOL --> WEB
    WEB -->|signed link| U
    SCH[APScheduler] --> DB
    SCH --> WEB
    WEB --> ADM[Admin API]
```

The bot process owns polling, the download manager, the scheduler, and (by default) an
in-process uvicorn server. The web app reads the same SQLite file and download root, so
the signed link route never needs to call back into the bot.

## Download flow (FSM)

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> AwaitingURL: /download or New download
    AwaitingURL --> ChoosingFormat: media page detected
    AwaitingURL --> Confirming: file, magnet, or torrent
    ChoosingFormat --> Confirming: 1080p / 720p / audio
    ChoosingFormat --> Idle: Cancel
    Confirming --> Downloading: Start
    Confirming --> Idle: Cancel
    Downloading --> Paused: Pause (aria2 only)
    Paused --> Downloading: Resume
    Downloading --> Completed: engine complete
    Downloading --> Failed: engine error
    Downloading --> Cancelled: Cancel
    Completed --> Idle: New download
    Failed --> Idle
    Cancelled --> Idle
```

The FSM payload (pending id, URLs, metadata, chosen format) is stored only in aiogram's
storage. Every callback checks the pending id, the expected state, and job ownership, so
old cards from a previous conversation cannot start or cancel anything.

## Bot commands

| Command | Arguments | Behaviour |
| --- | --- | --- |
| `/start` | none | Clear state, show the welcome card and main menu. |
| `/help` | none | Command and button reference. |
| `/download` | one or more URLs | Classify, probe, and show the picker or confirmation card. Up to eight HTTP mirrors are queued together. |
| `/queue` | optional page | Paginated active jobs (queued, active, paused); pages are 1-based. |
| `/status` | job id or prefix | Progress, format, paths, errors, timestamps; ownership enforced. |
| `/cancel` | optional job id | Cancel one job, or list active jobs with cancel buttons. |
| `/disk` | none | Free/total space, thresholds, and active job count. |
| `/history` | optional page | Paginated completed, failed, and cancelled jobs. |
| `/cleanup` | none | Admin only: preview and remove expired completed files. |

## Inline buttons and callback data

Callback payloads use aiogram `CallbackData` classes. Prefixes are short because
`callback_data` is limited to 64 bytes, and every field is validated on unpack.

| Prefix | Fields | Button(s) | Effect |
| --- | --- | --- | --- |
| `menu` | action | New download, Queue, Disk, History, Help, Cleanup | Menu navigation; Cleanup is admin-gated again in the handler. |
| `fmt` | pending, key | 1080p MP4, 720p MP4, Audio MP3 | Stores the choice and opens the confirmation card. Unavailable qualities are not offered. |
| `cfm` | pending, action | Start download, Cancel | Start enqueues and starts the monitor; Cancel clears state. |
| `cnl` | pending | Cancel | Cancels the URL prompt or format picker. |
| `job` | action, job | Pause, Resume, Cancel, Details | Re-checks ownership and applies the transition. |
| `page` | section, page | Previous, Next, Refresh | Paginates queue/history; pages are clamped to valid bounds. |
| `cln` | action | Run cleanup, Cancel | Admin-only retention cleanup with confirmation. |

Malformed or stale callback data falls through to a final fallback handler that answers
with a short alert instead of silently doing nothing.

## Download engines

### aria2 JSON-RPC

`engine/aria2_rpc.py` is a typed httpx client. Every call sends `token:<secret>` as
the first parameter when `ARIA2_SECRET` is set, validates JSON-RPC errors, and applies a
timeout. The methods used are `addUri`, `addTorrent`, `tellStatus`, `pause`,
`unpause`, `remove`, `getGlobalStat`, and `getVersion`.

Status parsing keeps `totalLength`, `completedLength`, `downloadSpeed`,
`uploadSpeed`, `connections`, `errorMessage`, the file list, and the output path.
When aria2 does not return an ETA (it normally does not), the bot derives it from
remaining bytes and current speed. Engine ids are stored so jobs remain visible after a
restart; interrupted aria2 jobs are marked paused and can be resumed, while interrupted
yt-dlp jobs are marked failed because their subprocess cannot be reattached.

### yt-dlp

`engine/ytdlp_runner.py` invokes yt-dlp with argv lists and no shell. Metadata comes from
`--dump-single-json --no-playlist`. The format mapping is:

| Button | Selector | Container |
| --- | --- | --- |
| 1080p MP4 | bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a] / best[height<=1080] | mp4 |
| 720p MP4 | bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a] / best[height<=720] | mp4 |
| Audio MP3 | bestaudio / best with extract-audio | mp3 |

A quality is only offered when the probe reports a source tall enough for it; audio is
always offered. Downloads use a deterministic `<job-id>.%(ext)s` output template, a
custom `PROGRESS|downloaded|total|speed|eta` line, and a post-move `FILE:` line. The
adapter verifies that the final path resolves inside the download root and removes
oversized results.

## Signed download links

Completed files are served by `GET /d/{token}`, where the token is:

```
base64url(payload).base64url(HMAC-SHA256(secret, base64url(payload)))
```

The payload contains the download id, user id, filename, expiry, nonce (`jti`), and
maximum uses. Verification is constant-time and rejects malformed or tampered tokens
with 404, expired tokens with 410, and revoked or exhausted links with 403/410. The nonce
row is consumed atomically in SQLite, so a one-time link cannot be redeemed twice even if
two requests arrive together. Files are resolved through the database path, checked
against the download root after symlink resolution, and streamed with Range support.
Responses never include server-side paths.

## Disk quota and retention

Before queueing, the disk guard requires either a configured minimum free space
(`MIN_FREE_GB`) or enough room for the selected format plus `MIN_FREE_AFTER_BYTES`.
Percent thresholds (10% warning, 5% critical) drive scheduler alerts. Cleanup only
considers jobs in the `completed` state whose file is older than `CLEANUP_TTL_HOURS`;
active jobs are passed explicitly as an exclusion set, and paths outside the download
root are never touched. The admin API exposes the same routine with `dry_run` support.

## Data model

| Table | Purpose | Key columns |
| --- | --- | --- |
| `downloads` | One row per job | id, user_id, chat_id, message_id, source_url, kind, engine, title, state, engine_gid, byte counters, file_path, error, timestamps |
| `download_links` | Signed-link nonces | link_id, download_id, user_id, expires_at, max_uses, uses, revoked, created_at |

SQLite runs in WAL mode with `foreign_keys=ON`, a five-second busy timeout, a row
factory, and `PRAGMA user_version` schema versioning. Every write goes through a
repository and a transaction with rollback on error. Timestamps are timezone-aware UTC
ISO-8601 strings.

## Repository layout

```
.
├── config.py                 pydantic-settings configuration and runtime validation
├── main.py                   bot + web + scheduler startup and graceful shutdown
├── logging_setup.py          JSON logs with credential redaction
├── engine/
│   ├── aria2_rpc.py          typed JSON-RPC client
│   ├── ytdlp_runner.py       metadata, format mapping, sandboxed subprocess
│   ├── progress.py           formatting, bars, ETA, edit throttling
│   ├── disk.py               preflight and retention policy
│   ├── detect.py             URL classification and SSRF checks
│   └── manager.py            queueing, engine sync, progress, links
├── bot/
│   ├── factory.py            Bot/Dispatcher wiring and router factories
│   ├── middlewares.py        allowlist guard and global error handler
│   ├── keyboards.py          inline keyboards and callback data
│   ├── states.py             FSM states
│   ├── views.py              HTML-safe message rendering
│   ├── commands.py           shared view/query helpers
│   ├── download_flow.py      paste → picker → confirm → progress sink
│   └── handlers/             common, jobs, cleanup, misc routers
├── db/
│   ├── schema.sql            idempotent DDL
│   ├── store.py              connection, pragmas, migrations, transactions
│   ├── repositories.py       downloads and signed-link repositories
│   └── models.py             domain records and enums
├── web/
│   ├── temp_links.py         HMAC link creation and verification
│   └── app.py                FastAPI routes, headers, Range, dashboard
├── scheduler/jobs.py         APScheduler jobs and retention coordination
└── tests/                    160 offline pytest tests
```

## Quickstart

Requirements: Python 3.11 or newer, aria2c with RPC enabled, and optionally ffmpeg for
audio extraction. The test suite needs none of those binaries.

```bash
git clone https://github.com/Aria-Abbasi/tg-torrent-and-media-downloader-bot.git
cd tg-torrent-and-media-downloader-bot
cp .env.example .env
# Edit .env: BOT_TOKEN, ALLOWED_USER_IDS, ADMIN_USER_IDS, LINK_SECRET, ADMIN_API_TOKEN.
make install
make test
make lint
```

For a local development run, start aria2 on the host with the same directory used by
`DOWNLOAD_DIR`, then run the bot in the foreground:

```bash
aria2c --enable-rpc --rpc-listen-all=false --rpc-secret=change-me-aria2-rpc-secret \
  --dir=./downloads --continue=true
make run
```

The bot uses long polling. For the full stack in containers (recommended for deployment):

```bash
docker compose up -d --build
docker compose logs -f bot
curl -fsS http://127.0.0.1:8081/healthz
```

The shared `downloads` volume is mounted at `/data/downloads` in both containers, so
the `dir` option sent over RPC points at the same files the bot serves. For a host-run
bot, start aria2 locally with a matching `--dir` and use that path for `DOWNLOAD_DIR`.

## Configuration

Every variable is read from the environment or a local `.env`. Values below match
`.env.example`.

| Variable | Default | Required | Purpose |
| --- | --- | --- | --- |
| `BOT_TOKEN` | empty | yes | Telegram bot token. |
| `ALLOWED_USER_IDS` | empty | yes | Comma-separated allowlist of numeric user ids. |
| `ADMIN_USER_IDS` | empty | yes | Admin ids; must also be allowed. |
| `DOWNLOAD_DIR` | `./downloads` | no | Download root and containment boundary. |
| `DATABASE_PATH` | `./data/downloader.db` | no | SQLite file (WAL sidecars live beside it). |
| `MAX_DOWNLOAD_GB` | `20` | no | Per-job cap; 0 disables. |
| `MAX_DURATION_SECONDS` | `14400` | no | Media duration cap; 0 disables. |
| `TELEGRAM_UPLOAD_LIMIT_MB` | `49` | no | Files up to this size are also uploaded to chat. |
| `ARIA2_RPC_URL` | `http://127.0.0.1:6800/jsonrpc` | no | aria2 JSON-RPC endpoint. |
| `ARIA2_SECRET` | empty | no | RPC token; keep it non-empty outside loopback. |
| `ARIA2_POLL_INTERVAL` | `2.0` | no | Seconds between status polls. |
| `ARIA2_TIMEOUT` | `20.0` | no | Per-request RPC timeout. |
| `YTDLP_BINARY` | `yt-dlp` | no | yt-dlp executable name or absolute path. |
| `ALLOW_PRIVATE_TARGETS` | `false` | no | Permit LAN/loopback HTTP targets. |
| `MIN_FREE_GB` | `2` | no | Minimum free space to accept a new job. |
| `MIN_FREE_AFTER_BYTES` | `536870912` | no | Reserve that must remain after the job. |
| `DISK_WARN_PERCENT` | `10` | no | Free-space warning threshold. |
| `DISK_CRITICAL_PERCENT` | `5` | no | Free-space critical threshold. |
| `CLEANUP_TTL_HOURS` | `72` | no | Age before a completed file is eligible. |
| `CLEANUP_INTERVAL_MINUTES` | `30` | no | Maintenance job interval. |
| `ENABLE_WEB` | `true` | no | Start the FastAPI companion in-process. |
| `WEB_HOST` | `0.0.0.0` | no | Web bind address. |
| `WEB_PORT` | `8081` | no | Web port. |
| `WEB_BASE_URL` | `http://127.0.0.1:8081` | no | Public base for Open links; use HTTPS. |
| `ADMIN_API_TOKEN` | empty | when web enabled | Bearer token for cleanup. |
| `LINK_SECRET` | empty | yes | HMAC key, at least 32 characters. |
| `LINK_TTL_HOURS` | `6` | no | Signed-link lifetime. |
| `LINK_MAX_USES` | `1` | no | Allowed downloads per link. |
| `PROGRESS_EDIT_INTERVAL` | `2.5` | no | Minimum seconds between progress edits. |
| `SCHEDULER_TIMEZONE` | `UTC` | no | Scheduler timezone for interval jobs. |
| `LOG_LEVEL` | `INFO` | no | CRITICAL, ERROR, WARNING, INFO, or DEBUG. |

`python main.py --check` validates the required values without starting the bot and
prints a summary that contains no secrets. It exits 2 with an aggregated error list when
the configuration is incomplete.

## Security model

- **Allowlist first.** Message and callback middlewares run before every router; an
  unknown Telegram id is answered with its own numeric id for onboarding and receives no
  data about jobs or files.
- **Ownership on every mutation.** Status, pause, resume, cancel, and open-link callbacks
  query by `(job_id, user_id)`. A non-owner receives the same "not found" response as a
  missing job, so ids cannot be enumerated.
- **Admin separation.** `/cleanup` and `POST /api/cleanup` re-check the admin role; the
  API also requires a constant-time bearer-token comparison.
- **Signed links.** Server-side paths never appear in responses; the token carries only
  an id, a nonce, an expiry, and a use count. Links are single-use by default and can be
  revoked in bulk when they expire.
- **SSRF and local targets.** Only `http`, `https`, and `magnet` are accepted.
  Credentials in URLs, loopback/private literals (including shorthand such as 127.1),
  `.local` names, and single-label hosts are rejected. Immediately before an adapter is
  called, hostnames are resolved through an injectable resolver and any private answer is
  rejected unless `ALLOW_PRIVATE_TARGETS=true`; torrent redirects are revalidated hop by
  hop.
- **No shell.** yt-dlp and ffmpeg run with argument lists; the aria2 RPC surface is
  JSON-only. Filenames are sanitised and output templates are deterministic.
- **Bounded network I/O.** Every httpx client sets timeouts; RPC calls distinguish
  timeouts, transport errors, and JSON-RPC failures. Progress edits are throttled and
  "message is not modified" is treated as success.
- **Safe errors.** The global handler logs the traceback server-side and tells the user
  only that something went wrong; tokens and secrets are never logged.

## Operations

Run one bot process per database. Telegram long polling must not be duplicated; SQLite
also assumes a single writer. Back up the database with `sqlite3 ... ".backup"` or by
copying the file while the bot is stopped, and back up the download volume separately.
Rotate `LINK_SECRET` to invalidate every outstanding link immediately; rotating it does
not delete files.

For a public deployment, terminate TLS at a reverse proxy and keep uvicorn bound to
loopback. A Caddy example:

```
downloads.example.com {
    encode zstd gzip
    reverse_proxy 127.0.0.1:8081
}
```

Set `WEB_BASE_URL` to the HTTPS origin so Open buttons are valid for Telegram clients.
Do not expose aria2's RPC port to the internet; the compose file publishes it only on
127.0.0.1. Install aria2 and ffmpeg on the host (ffmpeg is only needed for MP3
extraction); the Docker image already contains both binaries plus yt-dlp. The health
check is `GET /healthz`; the dashboard at `/` shows aggregate counts and disk state
only. Scheduled retention runs notify admins with the number of files and bytes freed.

## Tests

The suite is fully offline. It constructs real `aiogram.types.Update` objects for
messages and callbacks, feeds them through a real `Dispatcher` with a recording Bot
session, and uses a temporary SQLite database plus a mocked disk-usage function. aria2
is exercised through `httpx.MockTransport`; yt-dlp through an injected subprocess
factory; signed links through FastAPI's TestClient; and the download manager through
scripted engine doubles.

```bash
make test
make lint
# or directly:
python -m pytest -q
python -m ruff check .
```

Coverage includes allowlist rejection, FSM picker and confirmation transitions, stale
callbacks, queue pagination bounds, cross-user isolation, pause/resume/cancel, aria2 error
propagation and timeouts, yt-dlp metadata and progress parsing, signed-link tamper,
expiry, revocation and Range requests, traversal attempts, disk preflight and cleanup,
scheduler transitions, restart recovery, and the admin API.

## Limitations

- One bot process and one SQLite writer; this is a home-server tool, not a cluster.
- aria2 must already be reachable; the bot does not manage the aria2 daemon.
- yt-dlp behavior depends on upstream site changes and is intentionally not bundled as a
  Python library.
- Signed links are bearer credentials: anyone who receives one before it expires can use
  it. Keep `WEB_BASE_URL` on TLS and lower `LINK_TTL_HOURS` if links are forwarded.
- There is no per-user bandwidth quota; disk quota is global.
- Private-target checks resolve the host immediately before handing it to an engine.
  aria2 resolves it again when it connects, so a hostile DNS server could still answer
  differently between those moments; run the service on a segmented host when that
  threat matters.
- Live streams are downloadable but their total size and ETA are estimates.
- After a restart, aria2 jobs are paused and can be resumed; an interrupted yt-dlp job is
  marked failed because the subprocess cannot be reattached.

## Design decisions

- **One message per download.** Editing a single message keeps chat history readable and
  gives Telegram a stable target for Pause/Resume/Cancel/Open.
- **Repositories over an ORM.** The schema is small, the queries are explicit, and
  parameterised SQL keeps the persistence layer easy to audit.
- **Fail closed on configuration.** `main.py --check` validates the token, allowlist,
  admin subset, secret lengths, and disk thresholds before any service starts.
- **Engine adapters behind a manager.** Disk policy, ownership, persistence, and signed
  links are tested without binaries; replacing an engine does not touch handlers.
- **JSON logs.** One structured line per event, with redaction for token-shaped values,
  keeps the process friendly to journald and container log collectors.

## License

MIT © 2026 Aria Abbasi. See [LICENSE](LICENSE).
