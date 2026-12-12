# Architecture overview

This page describes the physical layout of the repository, what each package
owns, and how the process comes up. The flows drawn as diagrams are in
[the system spine](../flows/system.md).

## Top-level layout

```text
<project root>/
├── tcbot/                  Application package
├── alembic/                Alembic migration scripts and revisions
├── about/                  Bundled About source documents
├── i18n/                   TOML translation catalogs (en-US is the source)
├── tests/                  Pytest suite
├── benchmarks/             Benchmark sources and recorded results
├── scripts/                One-shot operator tools
├── .github/workflows/      CI and deployment workflows
├── .agents/rules/          Agent and contributor rules
├── docs/                   This documentation set
├── config.env.example      Environment variable template
├── docker-compose.yml      Local bot, PostgreSQL, and Redis stack
├── Dockerfile              Container image definition
├── pyproject.toml          Dependencies and tool configuration
├── uv.lock                 Locked dependency graph
├── pyrightconfig.json      Static type checker configuration
├── alembic.ini             Alembic configuration
├── .python-version         Python version pinned for uv
├── README.md               User-facing setup and overview
├── CONTRIBUTING.md         Human contribution workflow
├── SECURITY.md             Security policy
├── CHANGELOG.md            Change history and release index
├── LICENSE                 Project license
├── CLAUDE.md               Pointer to the maintained AGENTS.md guide
└── AGENTS.md               Top-level repository guide
```

## The `tcbot/` package

| Path | Responsibility |
|---|---|
| `tcbot/__init__.py` | Environment parsing and the immutable `Configs` model. `cfg` is built on first access. |
| `tcbot/__main__.py` | Application lifecycle, error reporting, handler registration, Kurigram polling transport, and shutdown drains. |
| `tcbot/alive.py` | Flask keep-alive server with `/health` and `/metrics` (the latter only with the observability extra installed). |
| `tcbot/telegram_actions.py` | Shared member-restriction primitives used by join enforcement, kick handling, connect replay, fail-closed removal, and moderation delivery. |
| `tcbot/workers/enforcement/` | Claim and deliver queued `apply`, `revoke`, and `reconcile` runs with bounded concurrency and repair reporting (`core.py`), plus delivery gates, outcome reporting, and the claim-release registry submodules. |
| `tcbot/workers/review_cards.py` | Retry review-card edits from the durable notification outbox. |
| `tcbot/utils/errors/` | Error taxonomy: Telegram and database exception predicates (`exceptions.py`), classification labels and hints (`classify.py`), and exact-secret redaction (`redaction.py`). |
| `tcbot/database/moderation_delivery.py` | Run, target, attempt, queue, claim, settlement, recovery, repair, and reporting projections. |
| `tcbot/database/moderation_delivery_sql.py` | Raw SQL statements owned by moderation delivery. |
| `tcbot/database/notifications_db.py` | Durable review-card edit outbox, independent of moderation runs. |
| `tcbot/database/` | PostgreSQL schemas, tables, helpers, migrations, cache, scheduler, and MTProto store. |
| `tcbot/modules/` | Telegram command, callback, and event modules plus the `helper/` subpackage. |
| `tcbot/utils/` | Cross-cutting runtime utilities. |

See [Database](database.md), [Security](security.md), and [Runtime](runtime.md).

## Startup sequence

`main()` in `tcbot/__main__.py` owns startup:

1. Set up logging and initialize Sentry when a DSN is configured.
2. Start the Flask keep-alive server on `cfg.bind_host` and `cfg.port`. The port
   is probed first so a bind failure fails fast.
3. `_run_polling()` reads the single shared Kurigram client from
   `mtproto_mod.client()` and calls
   `init_shared_subsystems()`: it loads the catalog off the event loop, connects
   PostgreSQL (migrations run inside `connect()`), then in parallel seeds the
   Owner, registers infrastructure destinations, registers the primary group,
   and connects Redis.
4. It then registers every handler on the still-unstarted client (the
   member-cache harvester at group `-1`, the modules, a last-responder callback
   handler at group `20`, and the error handler), so the dispatcher can never
   consume an update handlerless, and starts the Kurigram session.
5. After the session is up it attaches the error reporter, then reads and
   validates `MAIN_GROUP` with the startup budget, reads the live Owner, and
   caches the bot identity. `_run_polling()` then configures both workers, syncs pg_cron
   schedules, starts the scheduler, spawns hot-cache warming, and enters the
   native long-polling idle loop. There is one transport in every environment.
   Per-handler `ratelimiter()` decorators provide throttling.

Shutdown runs `_shutdown_subsystems()`. It drains proof sessions first while the
Kurigram client is still connected, so a flush that finishes within the bounded
drain can upload its proof and enforce. It stops the scheduler next, then drains
the work that still needs the connected client: error reports, identity
refreshes, member harvests, and pending reports. Only then does MTProto stop:
it extends the lease, stops the heartbeat, and disconnects the client. The lease
is released only after the client is confirmed disconnected, because a free
lease with a still-connected client lets a rolling-restart peer reuse the same
auth key. The dispatcher, detached park teardowns, the speedtest worker, member
caches, startup warm-up and Redis mutations drain within their bounded budgets,
and Redis and the database close last. Every step runs even when an earlier one
fails or is cancelled; the first cancellation is re-raised at the end. A
runtime park exits the process non-zero so a supervisor restarts it.

## Module discovery and registration

`tcbot/modules/__init__.py` is the single owner of module discovery. It finds
every `*.py` file in `tcbot/modules/` except `__init__.py`, plus every
subdirectory with an `__init__.py` except `helper` and `__pycache__`. Names are
sorted so registration order is deterministic. `MODULES_LOAD` and
`MODULES_NO_LOAD` are validated against the discovered set; an invalid name
exits startup with an error. Each module exposes `__handlers__` and, where it
describes itself, `get_help(locale)`.

`register_handlers()` attaches, in order, the member-cache harvester, the
collected module handlers, the unowned-callback responder at group `20`, and
the error handler.
Most module handlers sit in Kurigram group `0`, where the dispatcher runs the
first matching handler. A handler that does not own an update must hand it on
with `ContinuePropagation` instead of returning normally; a later group does not
suppress earlier groups. The unowned-callback responder sits in group `20` and
runs after every tap. It sends an answer only when no handler before it did. Commands are matched by
`build_prefixed_filters()` against all configured prefixes. See
[Commands](../reference/commands.md) for the ownership table.

## Handler anatomy

Handlers are small orchestration functions. A typical handler guards
`effective_message`, `effective_user`, and `effective_chat`; resolves the locale
once with `locale_for_update`; delegates authorization to decorators and guards;
delegates persistence to `*_db.py` helpers; delegates multi-step work to a
domain-named pipeline module; and sends replies through the rich transports in
`tcbot/modules/helper/rich/` (`reply_rich` in `rich/reply_msg.py`).

Decorator order is fixed: `ratelimiter()` outermost, the required authorization
guard second, and `log_execution` innermost. Message-event handlers are exempt
from per-handler rate limits. Callback-query handlers answer the query before
visible work. See [Security](security.md) for the tier and guard contracts.

## Helper package

`tcbot/modules/helper/` owns shared code and never registers handlers itself:

| Path | Responsibility |
|---|---|
| `decorators/` | Rate-limit and authorization decorators plus execution logging. |
| `guards.py`, `identity.py`, `targets.py`, `extraction/` | Who may act, on whom, and how a target is resolved. |
| `locale.py`, `scope.py` | Per-update locale and per-conversation payload scope. |
| `context.py`, `handlers.py` | Kurigram update context, per-conversation state, and handler construction. |
| `ban_info.py`, `replies` via `menus/replies.py` | Shared ban details and localized replies. |
| `pipelines/` | Domain-named backend and flow modules (`*_executor.py`, `*_conversation.py`, `*_steps.py`, and focused shared modules such as `check_common.py`), plus error-report delivery (`errors/report.py`); the error taxonomy itself lives in `tcbot/utils/errors/`. |
| `demote_actions.py` | Shared demote-before-enforce gates for ban, kick, mute, warn, unban, and appeal approval. |
| `menus/` | Presentation surfaces grouped by domain: `stats/` (overview, roster, lists, search), `check/` (profile, ban/appeal lists, event histories), and the shared reason/proof prompt builders. |
| `buttons/` | Every inline keyboard builder. |
| `logs/` | Audit log surfaces by domain (bans, moderation, appeals, proof captions, roles, promotions, groups); import each builder from its domain module. |
| `rich/` | Rich HTML primitives, links and mentions, buttons, block conversion, media, and the send, reply, edit, and forward transports. |

## Worker package

`tcbot/workers/` owns the application's background delivery loops. It is above
the database and Telegram-primitive layers and below the command handlers.

| Path | Responsibility |
|---|---|
| `workers/enforcement/core.py` | Claim queued moderation runs, validate the action and target, deliver in bounded chunks, settle each target, and report a partial outcome. |
| `workers/review_cards.py` | Claim due review-card edits, respect the Telegram circuit, and settle only the claim it observed. |

Workers never import command modules or conversation flows. The two shared
helper gates they do import are `helper/demote_actions.py` (demote before
enforcement) and `helper/guards.outranks`; executors in turn drive
`deliver_queued_run` from the worker core for immediate delivery after
queueing. The database layer
never imports a worker. Startup passes the worker entry points into the
scheduler, so a schema tool or a health-only host does not load delivery code.
Claim sizing and probe ownership stay in `enforcement/core.py`: they share the
breaker's admission state with the delivery loop and do not form a separate
domain boundary. The refusal matrix and corrective queueing live in
`enforcement/gates.py`, outcome recording in `enforcement/reporting.py`, and
the detached claim-release registry in `enforcement/releases.py`.

## Runtime utilities

`tcbot/utils/` owns cross-cutting behaviour without domain rules. The main
modules are `i18n.py`, `text.py` (`esc`, `display_width`, `truncate`),
`dispatch.py`, `circuit_breaker.py`, `transport.py`,
`time_and_date.py`, `prefixes.py`, `logger.py`, `metrics.py`, `tasks.py`,
`update_processor.py`, `pagination.py`, `redaction.py`, and the `errors/`
subpackage (exception predicates, classification, exact-secret redaction).
Error-report delivery lives in
`tcbot/modules/helper/pipelines/errors/report.py`. See [Runtime](runtime.md).

## Service boundaries

| Service | Owner | Notes |
|---|---|---|
| Telegram transport | Single Kurigram client | Native long polling is the only path. |
| HTTP health | Flask in a daemon thread | Serves `/`, `/health`, and `/metrics` when the observability extra is installed; it never receives Telegram updates. |
| PostgreSQL | `database/engine.py` | Every call runs through `db_call` with a circuit breaker and timeout. |
| Cache | `database/cache/` | In-memory L1 always, optional Redis L2. |
| Scheduling | `database/scheduler/` | APScheduler with a SQLAlchemy job store; optional pg_cron ownership for database-only jobs. |
| MTProto | `database/mtproto.py` | Bot-token identity lookups with PostgreSQL-backed session storage. |

## Conventions

- Source files stay at or below 1,000 lines. Oversized modules split into a
  same-named package with focused submodules.
- Python 3.14 syntax, four-space indentation, and Ruff formatting.
- Configuration is parsed once in `tcbot/__init__.py`; no other module reads raw
  environment variables in the running application.
- All user-facing wording lives in `i18n/<locale>/*.toml`.
- There is no parse mode and no MarkdownV2 fallback send path.

Validation commands are listed in the [setup guide](../getting-started/setup.md).
