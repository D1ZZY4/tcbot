# System spine

This is the anchor flow page. It describes the runtime spine from startup through
update dispatch, authorization, persistence, and transport. The domain flows are
listed in the [flow index](README.md). The main domain pages are
[Banning](banning.md), [Unbanning](unbanning.md), [Kicking](kicking.md),
[Muting](muting.md), [Warning](warning.md), [Proof](proof.md),
[Appeals](appeals.md), [Connection](connection.md), [Roles](roles.md),
and [Check and statistics](statistics.md).

## Topology

`flowchart` is used because the subject is the shape of the system and the
direction of data between components.

```mermaid
flowchart TD
    U[Telegram update] --> KUR["Kurigram client: native long polling"]
    KUR --> CTX["Ctx: application context and (chat,user) state"]
    CTX --> FILT["prefix and command filters"]
    FILT --> DEC["decorators: ratelimiter, tier guard, log_execution"]
    DEC --> CMD["Command handler in tcbot/modules"]
    CMD --> GATE["auth: guards, identity, extraction, targets"]
    GATE --> FLOW["Flow in helper/pipelines"]
    FLOW --> DB[("PostgreSQL via engine.db_call")]
    FLOW --> CACHE[("Memory L1 and optional Redis L2 cache")]
    FLOW --> RICH["rich send, reply, edit and forward helpers"]
    RICH --> U
    DB --> WK["tcbot/workers/enforcement, tcbot/workers/review_cards, scheduler"]
    WK --> U
```

The single Kurigram client is created by `tcbot/database/mtproto.py` and owns the
bot session. It receives updates through long polling; there is no webhook path,
HTTP receiver, or second framework in the application.

## Startup sequence

`sequenceDiagram` is used because startup is an ordered set of calls between the
application, the database, the scheduler, and the Telegram transport.

```mermaid
sequenceDiagram
    participant Main as __main__.py
    participant Config as Configs
    participant KUR as Kurigram client
    participant DB as PostgreSQL
    participant Sched as APScheduler
    Main->>Config: load environment and validate required secrets
    Main->>DB: connect engine and apply Alembic migrations in a worker thread
    Main->>DB: seed owner and destinations, register the primary group, and connect Redis in parallel
    Main->>KUR: register handlers, then start the client session
    Main->>KUR: read MAIN_GROUP with the startup budget and validate it
    Main->>Sched: sync pg_cron ownership, register schedules, and reconcile persisted jobs
    Main->>KUR: enter the idle loop
```

The primary-group validation reads `MAIN_GROUP` through `get_chat`, which also
resolves and stores the peer in the PostgreSQL-backed MTProto storage. It uses
the wider startup lookup budget and retries once, so a cold peer cache or a
brief database stall does not abort the boot; a chat Telegram never returns, or
one that is not a supergroup or forum, still fails it.

Module discovery and the `MODULES_LOAD` and `MODULES_NO_LOAD` filters are
centralized in `tcbot/modules/__init__.py`. All deployments use the same
Kurigram long-polling transport. Shutdown runs `_shutdown_subsystems()`, which
first drains proof sessions while the Kurigram client is still connected, so a
flush that finishes within the bounded drain can upload its proof and enforce.
It then stops the scheduler and drains the Telegram-dependent work while the
client is still connected: error reports, identity refreshes, member harvests,
pending reports, and both workers' detached claim releases. Only then does it
extend the MTProto lease, stop the heartbeat, disconnect the client, and
release the lease only after the client is confirmed disconnected. A free
lease with a still-connected client would let a rolling-restart peer reuse the
same auth key. A runtime park exits the process non-zero so the supervisor
restarts it instead of leaving a live process that receives no updates. The
dispatcher, detached park teardowns, speedtest worker, member cache, startup
warm-up, and Redis mutations then drain within their bounded budgets. Every
step runs even if an earlier one is cancelled, and Redis and PostgreSQL close
last.

## Update dispatch layers

```mermaid
flowchart TD
    U[Update] --> KIND{Message or CallbackQuery}
    KIND -->|Message| M1[prefix resolution]
    M1 --> M2[command parser]
    M2 --> M3[rate limiter]
    M3 --> M4[tier guard owner staff mod basic mod permission]
    M4 --> M5[execution logging]
    M5 --> H[Handler]
    KIND -->|CallbackQuery| C1[q.answer before visible work]
    C1 --> C2[parse callback data segments]
    C2 --> C3[scope.callback_is_current]
    C3 -->|stale tap| DROP[acknowledge and discard]
    C3 -->|current| C4[re-authorize executor rank]
    C4 --> C5[rich edit of prompt]
    H --> F[Flow state machine]
```

Decorator order is fixed: `ratelimiter()` outermost, the required authorization
guard second, and `log_execution` innermost. Message-event handlers are exempt
from per-handler rate limits. A callback query is answered before visible work; a
branch that must answer with an alert, such as the appeal decision, answers at
that branch because Telegram accepts one answer and an early ack would swallow
the alert.

Rate limiting is applied by the per-handler `ratelimiter()` decorator; there is no
globally registered flood handler. Flow state is keyed by `(chat, user)` in the
bounded TTL store owned by `modules/helper/context.py`, so two moderators acting
in different groups cannot overwrite each other's target, reason or prompt.

The application-level `ConversationHandler` in `modules/helper/handlers.py` groups
a flow's entry points, state handlers and fallbacks into native Kurigram handlers.
Its command fallback is narrowed with `build_conversation_escape_filter()` from
`utils/prefixes.py`: every registered command except the flow's own re-entry
commands passes through to its own handler. A moderator who sends `/tcunban`
during ban proof collection therefore unbans the target instead of silently
cancelling the ban, while re-entering the same command still ends the previous
flow. Commands are registered by `build_prefixed_filters()` and
`build_prefixed_arg_filters()`; a command added through either builder escapes a
flow automatically, so there is no separate list to maintain.

## Authorization and target resolution

Every moderation entry passes through the same chain. `guards.resolve_and_check()`
reads both roles fresh, refuses an executor below `min_role`, refuses an equal or
higher ranked target through `outranks()`, and fails closed on a lookup error.
`guards.classify_and_check()` runs `identity.classify()` alongside the rank check.

```mermaid
flowchart TD
    ENTRY[Command with optional target] --> ORIGIN{require_federation_origin}
    ORIGIN -->|denied| STOP[Reply and stop]
    ORIGIN -->|allowed| EX[extract_mod_target]
    EX --> VERIFY[verified ID or username or reply target]
    VERIFY --> CC[classify_and_check: identity plus fresh rank]
    CC --> VERDICT{Allowed}
    VERDICT -->|no| REFUSE[Refusal or retry notice]
    VERDICT -->|yes| PROTECTED{refuse_message hit}
    PROTECTED -->|yes| BLOCK[Block protected identity]
    PROTECTED -->|no| ACTION[Continue to flow]
```

A ban has four rank gates. The entry gate is `resolve_and_check()` with
`min_role="developer"` plus the `mod_only` decorator. `execute_ban()` then calls
`guards.enforcement_refusal()` three more times: before any proof upload or
record write, again before the decision write, and a third time after the demote
gate. Every enforcement-path check re-reads the executor's rank, so a moderator
demoted or a target promoted during the proof and demote windows cannot complete
the ban. The full authorization contract is in
[Security](../architecture/security.md).

## Persistence and transport boundary

All database work goes through `engine.db_call()` or `engine.run_transaction()`,
which apply the circuit breaker and the call timeout. Decisions, cases, proof,
messages, and appeals live in the community moderation tables. Durable per-group
work lives in `moderation_enforcement_runs`, `moderation_enforcement_targets`,
and `moderation_enforcement_attempts`; `database/moderation_delivery.py` owns
those operations and `workers/enforcement/core.py` owns delivery.

User-facing messages render through `rich/send_msg.py`, `rich/reply_msg.py`,
`rich/edit_msg.py`, and `rich/forward_msg.py`. Text sends, replies, and edits use
Kurigram's native `InputRichMessage`. Keyboards are rich buttons only; a markup
that cannot be converted is dropped with an ERROR, never sent as a native
keyboard. Removing an existing keyboard is a separate keyboard-only Telegram
primitive: it carries no message content and Telegram has no rich equivalent,
so `clear_markup` is the one allowed native edit and it never renders a second
copy of a message. Forwards keep the original sender header and are owned by
`forward_rich`. Plain notices and callback alerts are rendered as text inside a
rich payload. No parse mode is used anywhere. Every decision
commits to PostgreSQL before any Telegram call, and unfinished per-group
deliveries are queued for the workers described in [Runtime](../architecture/runtime.md).
