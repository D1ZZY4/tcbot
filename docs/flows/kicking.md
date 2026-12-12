# Kicking

This document describes the group kick pipeline: its conversation, the
ban-then-unban enforcement in one chat, optional proof and audit, and the
durable reconcile run that repairs a failed rejoin. The shared spine is in
[system.md](system.md).

## Scope and entry

A kick acts in the current chat only and is implemented as a Telegram ban
immediately followed by an unban, which lets the user rejoin. Because Telegram
rejects ban attempts in private chats, `cmd_kick` in
`modules/kick.py` resolves its target with `allow_private=False`. The decorators
are `ratelimiter(THROTTLE_MODERATION)`, `basic_mod_only` (moderator tier), and
`log_execution`.

```mermaid
flowchart TD
    CMD[/tckick target reason/] --> RES[resolve_mod_target min_role moderator allow_private false]
    RES --> REASON{inline reason}
    REASON -->|yes| TOO_LONG{is_reason_too_long}
    TOO_LONG -->|yes| STOP[reason_too_long_text and end]
    TOO_LONG -->|no| PROOF[WAITING_PROOF with noted prompt]
    REASON -->|no| RWAIT[WAITING_REASON prompt]
    RWAIT --> PROOF
    PROOF --> EXEC[on_done_proof claims execution slot]
```

The conversation is built by `kick_conversation()` through
`mod_action_steps.build_modaction_conv()` with `BuildReason("kick",
skip_allowed=False)`, `BuildProof("kick")`, and `min_role="moderator"`. The executor adapter
`_exec_kick()` pops the kick keys
from the flow scope and calls `execute_kick()`. Before writing its keys,
`cmd_kick` calls `scope.retire_moderation_flows()` so a previous ban or warn
flow in the same conversation cannot also execute; media with no active kick
target is released to other handlers instead of being buffered as proof.

## Conversation states and callbacks

| Owner | State | Value |
|---|---|---|
| `mod_action_steps.py` | `WAITING_REASON` | 0 |
| `mod_action_steps.py` | `WAITING_PROOF` | 1 |

| Callback data | Meaning |
|---|---|
| `kick_cancel` | Cancel the live kick prompt. |
| `kick_done_proof` | Flush collected proof and execute. |
| `kick_skip_proof` | Execute without proof. |

Done and Skip claim the `kick_executing` flag in the flow scope before their
first await, so a double tap cannot run the executor twice.
`recheck_executor_rank(min_role="moderator")` re-verifies the tapper before
execution. See [Proof](proof.md) for the shared collection model.

## Kick executor

`execute_kick()` in `kick_executor.py` runs the same three-position enforcement
gate as ban and mute, but at the moderator tier. It runs before proof upload,
again before the audit record, and a third time after the demote gate and before
the ban, so a moderator demoted during the demote gate's role write or message
sends cannot still kick the target. A refusal at the last gate marks the audit
row failed and leaves no Telegram restriction behind.

Two further fresh reads check for an active federation ban or mute: once before
the proof upload and again immediately before the Telegram ban. A kick is a ban
followed by an unban, and Telegram replaces the complete restriction object, so
kicking a banned or muted target would clear the stronger decision. The refusal
directs the moderator to `/tcunban` or `/tcunmute`; a failed read refuses as
well.

```mermaid
sequenceDiagram
    participant Flow as execute_kick
    participant Guard as guards
    participant DB as kicks_db
    participant Bot as Telegram
    participant Work as tcbot.workers.enforcement.core
    Flow->>Guard: enforcement_refusal min_role moderator
    Guard-->>Flow: allowed or refusal reply
    Flow->>Bot: upload_proof_for_action optional
    Flow->>Guard: enforcement_refusal again after proof
    Flow->>DB: log_kick audit row status completed
    Flow->>Bot: demote_before_enforcement trigger kick
    Flow->>Guard: enforcement_refusal again after demote
    Flow->>DB: get_active_ban / get_active_mute
    DB-->>Flow: active decision refused
    Flow->>Bot: ban_member in the current chat
    par rejoin and audit
        Flow->>Bot: unban_member for the kicked user
    and
        Flow->>Bot: send kick log with proof button
    end
    Bot-->>Flow: result of unban and log
    Flow->>Mod: edit the proof prompt with summary
```

Proof is optional for a kick. A failed upload is logged and degrades to a kick
without evidence. The audit row is written before enforcement, so an applied
kick can never be unaudited; the row starts `failed` with a dormant reconcile
run queued in the same transaction, and the executor flips it to `completed`
once the ban and its follow-up unban land. `demote_before_enforcement(trigger="kick")`
runs best effort after proof. The user-facing summary is composed only after the
unban result is known, so the moderator never sees success while the target is
still banned.

## Failed unban and reconcile run

The unban and the federation log send run in parallel with
`asyncio.gather(return_exceptions=True)`.

```mermaid
flowchart TD
    U[unban_member result] --> OK{accepted}
    OK -->|yes| DONE[mark kick delivered and post summary]
    OK -->|no| RETRY[one bounded retry]
    RETRY --> OK2{accepted}
    OK2 -->|yes| DONE
    OK2 -->|no| BENIGN{benign Telegram error}
    BENIGN -->|yes| WARN[summary carries unban warning]
    BENIGN -->|no| FAIL[mark_kick_failed]
    FAIL --> QUEUE[queue_kick_unban_repair]
    QUEUE --> RUN[reconcile run for the one chat]
```

The reconcile run is durable work with idempotency key
`moderation:{action_id}:kick-unban:v1` and exactly one target, the kick's own
chat. The worker accepts a `reconcile` run when the action type is `kick` and
its status is `completed` or `failed`. It cancels the run when `active_ban` is
true: a federation ban now holds the target, and the repair unban would lift
that ban. On a successful unban the worker calls `_close_repaired_kick()`, which
moves the kick row from `failed` back to `completed`.

| Helper | Owner | Role |
|---|---|---|
| `log_kick` | `kicks_db.py` | Insert the audit row as `failed`, archive optional proof, and queue the dormant reconcile run. |
| `mark_kick_failed` | `kicks_db.py` | Keep or return the row to `failed`. |
| `mark_kick_completed` | `kicks_db.py` | Close a repaired kick. |
| `queue_kick_unban_repair` | `moderation_delivery.py` | Queue the one-chat reconcile run. |
| `_close_repaired_kick` | `workers/enforcement/core.py` | Restore completed status. |

A kick that fails at the ban step cancels any in-flight proof upload, marks the
audit row failed, and replies with the kick error. Because a kick records no
federation ban, the reconcile run is the only durable repair for a target left
banned.

## Logging and edge cases

`kick_log()` in `tcbot/modules/helper/logs/moderation.py` builds the federation log posted to `cfg.logs` with a proof
button when evidence landed. Reason and proof prompts use the rich transport
with no parse mode. Module and flow failures log through the module logger with
the target and action identifiers.

- A failed ban cancels any in-flight proof upload and marks the audit row failed.
- A timeout or cancellation while the ban RPC is in flight is treated as an
  uncertain landed ban, so the reconcile unban is queued before the error or
  cancellation propagates.
- A failed unban gets one bounded retry. If it still fails with a benign
  Telegram refusal, the summary carries a warning; otherwise the row is marked
  failed and the reconcile run is queued.
- A kick never creates a federation ban, so the reconcile run is the only
  durable repair for a target left banned.
- Self, bot, Telegram, anonymous-admin, and Owner targets are refused by
  `identity.classify()`, with lower staff roles demoted first.

## Exact names and validation

| Name | Owner | Role |
|---|---|---|
| `cmd_kick` | `kick.py` | Validated entry point. |
| `kick_conversation` | `kick_conversation.py` | ConversationHandler factory. |
| `execute_kick` | `kick_executor.py` | Full enforcement orchestration. |
| `_exec_kick` | `kick_executor.py` | Adapter from flow scope to executor. |

```bash
uv run pytest tests/ -q -k kick
```

Relevant tests include `tests/authz/kick_guard_cases.py` and `tests/moderation/kick_summary_cases.py`.
