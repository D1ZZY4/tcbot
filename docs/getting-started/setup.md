# Setup

This page covers local, Docker, and hosted setup. The project targets Python
3.14 and uses `uv` for dependency management. For the repository overview use
the [root README](../../README.md).

## Prerequisites

- Python 3.14, pinned in `.python-version`.
- `uv` for dependency installation and command running.
- PostgreSQL. The bot applies its own Alembic migrations at startup.
- Optional Redis for the L2 cache. Without it the bot runs on in-memory L1 only.
- A Telegram bot token from BotFather and API credentials from `https://my.telegram.org`.

## Install

```bash
uv sync --locked
```

Always use `uv`, never `pip`, `uv pip`, or manual paths into `.venv`. Install
from a checkout or use the container image. A built wheel is not runnable: the
locale catalogs, Alembic scripts, `alembic.ini`, and schema SQL are resolved
relative to the project root and are not included in the wheel.

## Configuration

Copy the template and fill it in:

```bash
cp config.env.example config.env
```

`python-dotenv` loads `config.env`, falling back to `.env`, when present. In
hosted deployments use the platform secret manager instead of a file. Never
commit real credentials. The complete list of variables, defaults, and
validation rules is in [Configuration](../reference/configuration.md).

Required values:

| Variable | Purpose |
|---|---|
| `BOT_TOKEN` | Telegram bot token. |
| `DATABASE_URL` | PostgreSQL connection string. |
| `OWNER_ID` | Positive numeric Telegram user id of the initial Owner. |
| `PROOFS` | Negative group or channel id for ban evidence; `chat_id/thread_id` is accepted. Boot refuses without it. |
| `API_ID` | Telegram API id for MTProto lookups. Boot refuses without it. |
| `API_HASH` | Telegram API hash matching `API_ID`. |

Commonly configured values:

| Variable | Default | Purpose |
|---|---|---|
| `COMMUNITY_NAME` | `Bot` | Display name in messages and logs. |
| `PREFIXES` | `["/", "!", "."]` | Command prefixes. |
| `DB_SCHEMA` | `public` | Schema the bot reads and writes: `public`, `test`, or `development`. Any other value refuses boot instead of silently selecting `public`. |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | `5`, `5` | Connection pool size and overflow. Must fit the server limit. |
| `REDIS_URL` | empty | Optional Redis L2 cache. |
| `PG_CRON_ENABLED` | `false` | Let pg_cron own database-only jobs. |
| `MAIN_GROUP` | unset | Primary community group id; must be negative. |
| `MAIN_CHANNEL` | unset | Main community channel behind the menu link; must be negative. |
| `LOGS`, `LOGS_ERRORS`, `APPEALS` | unset | Log and appeal destinations; `chat_id/thread_id` is accepted. |
| `ALBUM_DEBOUNCE_SECONDS` | `4` | Proof silence window, minimum 1. |
| `WARN_LIMIT`, `WARN_EXPIRY_DAYS`, `FED_WARN_LIMIT` | `3`, `0`, `0` | Warning thresholds and expiry. |
| `PROMOTION_REQUEST_TTL_DAYS` | `7` | Pending request lifetime; 0 disables expiry. |
| `PORT`, `BIND_HOST` | `5000`, `0.0.0.0` | Keep-alive and health listener. |
| `SENTRY_DSN` | empty | Opt-in error monitoring with the observability extra. |
| `MODULES_LOAD`, `MODULES_NO_LOAD` | empty | Module allowlist and denylist. |
| `MTPROTO_SESSION` | `tcbot_mtproto` | Namespace for the shared MTProto session in PostgreSQL. |

Community menu links derive from `MAIN_CHANNEL`, `MAIN_GROUP`, `LOGS`, and
`APPEALS` through `rich/link.py`; no static URL variables remain.

## Run locally

```bash
uv run python -m tcbot
```

The bot runs a single Kurigram client in native long-polling mode. No public
URL, webhook secret, or TLS certificate is required. Startup loads the
configuration, sets up logging, starts the Flask health server, loads the
locale catalog off the event loop, connects PostgreSQL (applying migrations
inside the connection), then seeds the Owner, registers destinations, and
connects Redis in parallel. Handlers are registered before the Kurigram
session starts, so no update can arrive handlerless; the session, error
reporter, workers, and scheduler follow, and then long polling begins.
Health endpoints:

- `GET /` returns `OK`.
- `GET /health` returns JSON with HTTP 200 when core subsystems are ready and
  503 when degraded. Its `polling` field reports whether the Kurigram loop is
  actually running, so a live process that has stopped consuming updates reads
  degraded. Redis is a hint only; a Redis outage does not page the instance.
- `GET /metrics` is available when the optional `prometheus-client` extra is installed.

## Run with Docker Compose

```bash
cp config.env.example .env
# Fill in .env before starting: compose reads it through env_file.
docker compose up --build
```

The compose file starts the bot, PostgreSQL, and Redis, and reads runtime
settings from `.env`. Keep secrets in the environment or the platform secret
manager, not in committed files.

## Hosted deployment

Run `uv run python -m tcbot` as a long-lived process. The Kurigram client fetches
updates itself, so no inbound port, public domain, or reverse proxy is needed for
Telegram traffic. Keep exactly one process per bot token running, since two
clients polling the same identity conflict. One `MTPROTO_SESSION` namespace also
belongs to exactly one bot identity; after rotating `BOT_TOKEN`, use a new
namespace or purge the old session rows. The stored session is verified against
the token's numeric bot id and the bot flag at startup, and a mismatch refuses
boot. The Flask keep-alive server only serves `/`, `/health` and `/metrics`, and
can be bound to `127.0.0.1` behind a local reverse proxy when those endpoints are
scraped privately.

On shutdown the process first drains proof sessions while the shared Kurigram
client is still connected, so a flush that finishes within the bounded drain can
upload its proof and enforce. It then stops the scheduler, extends the shared
MTProto lease, stops the heartbeat, and disconnects the client. The lease is
released only after the client is confirmed disconnected; a free lease with a
still-connected client would let a rolling-restart peer reuse the same auth key.
A failed or timed-out start follows the same rule: the client is stopped before
the lease is released, and the lease is retained when disconnection cannot be
confirmed. Detached park teardowns and the dispatcher, error reports, identity
refreshes, caches and queued Redis mutations drain within their bounded budgets.
Every step runs even if an earlier one is cancelled; work that needs the stopped
client is best-effort, and Redis and PostgreSQL close last.

## Validate

```bash
uv run ruff format --check .
uv run ruff check .
uv run pyright .
uv run pytest tests/ -q -m "not postgres and not redis"
```

The marker expression excludes the integration groups, so the command above does
not contact a deployment server. Those groups need `TCBOT_TEST_DATABASE_URL` and
`TCBOT_TEST_REDIS_URL` pointed at disposable services: the PostgreSQL tests
rebuild the dedicated `test` schema with `DROP SCHEMA ... CASCADE`, and the Redis
tests write and delete keys in the `test` schema namespace (`tcbot:test:...`),
never the deployment `tcbot:public:...` keys. See
[CI/CD](../operations/ci-cd.md) for the workflows and
[Backup and restore](../operations/backup-and-restore.md) for database operations.

## First-run checklist

1. Confirm `PROOFS` is a negative group or channel id the bot can post to.
2. Confirm `API_ID` and `API_HASH` are set so boot does not refuse to start.
3. Confirm the configured `OWNER_ID` can be reached by the bot.
4. Send `/start` in private chat and check the main menu.
5. Set `MAIN_GROUP` to the primary group's negative chat id. The bot anchors it automatically; `/tcconnect` deliberately refuses it and the other infrastructure destinations.
6. Post a test log action and confirm delivery to `LOGS`.

If `MAIN_GROUP` is a basic group, upgrade it to a supergroup before using
federation moderation: a basic group has no per-user ban or mute primitive, so
moderation commands are refused there. Telegram assigns a new chat id when the
group migrates. The migration handler repoints the database rows and logs a
warning, but the loaded configuration is immutable. Update `MAIN_GROUP` to the
new supergroup id and restart the bot; until then join enforcement and
chat-scoped moderation in that group are disabled.
