# Muting

This document describes the mute pipeline: duration parsing at command entry,
the conversation, the apply and revoke decisions, the timed state machine, join
and connect replay, and unmute. The shared spine is in [system.md](system.md).

## Entry and duration parsing

`cmd_mute` in `modules/mute.py` uses `ratelimiter(THROTTLE_MODERATION)`,
`basic_mod_only` (moderator tier), and `log_execution`. It resolves with
`allow_private=False` because a restriction is a Telegram group action. After
target resolution it strips a restated reply target, then tries the first
remaining token with `parse_duration()` from `time_and_date.py`. A token is
popped only when it parses; an unparsable token stays in the reason text so
nothing is silently dropped.

```mermaid
flowchart TD
    CMD[/tcmute target duration reason/] --> RES[resolve_mod_target min_role moderator]
    RES --> STRIP[strip restated reply target token]
    STRIP --> PARSE{parse_duration first token}
    PARSE -->|parsed| DUR[set mute_duration and pop token]
    PARSE -->|not parsed| REASON[token stays in reason text]
    DUR --> REASON
    REASON --> TOO_LONG{is_reason_too_long}
    TOO_LONG -->|yes| STOP[stop with reason_too_long_text]
    TOO_LONG -->|no| INFO[extra_info is target id and formatted duration]
    INFO --> INLINE{inline reason}
    INLINE -->|yes| PROOF[WAITING_PROOF noted prompt]
    INLINE -->|no| RWAIT[WAITING_REASON prompt]
```

`cmd_unmute` is a single-action command that delegates to
`targets.run_staff_action(action="unmute", min_role="moderator", execute=execute_unmute)`.
The mute conversation is built by `mute_conversation()` with
`BuildReason("mute", skip_allowed=False)`, `BuildProof("mute")`, and an escape
filter so `/tcunmute` is not swallowed as a reason. Before writing its keys,
`cmd_mute` calls `scope.retire_moderation_flows()` so a previous moderation
flow in the same conversation is ended; stray media is not buffered as proof.

Accepted duration suffixes are `s`, `m`, `h`, `d`, `w`, `mo`, and `ye`. Telegram
treats a restriction longer than 366 days as indefinite, so the parser rejects
anything above 366 days; for example `2ye` is refused with an explicit duration
notice instead of becoming reason text and a permanent mute. Timed mutes
shorter than 60 seconds are raised to the 60-second floor that Telegram needs
to apply a finite restriction. Zero duration is rejected instead of becoming a
permanent mute.

## Conversation states and callbacks

| Owner | State | Value |
|---|---|---|
| `mod_action_steps.py` | `WAITING_REASON` | 0 |
| `mod_action_steps.py` | `WAITING_PROOF` | 1 |

| Callback data | Meaning |
|---|---|
| `mute_cancel` | Cancel the live mute prompt. |
| `mute_done_proof` | Flush collected proof and execute. |
| `mute_skip_proof` | Execute without proof. |

The executor adapter `_exec_mute()` copies the `mute_` keys out of the flow scope
and calls `execute_mute()`. Done and Skip claim the execution slot before their
first await and re-check the tapper's rank.

## Apply decision and delivery

`execute_mute()` computes `until = utc_now() + duration` for a timed mute or
`None` for a permanent mute, and relies on `telegram_actions` for the mute
permissions. It runs the enforcement rank gate three times at
`min_role="moderator"`: before proof, after proof, and after the demote gate but
before the decision write.

```mermaid
sequenceDiagram
    participant Flow as execute_mute
    participant Guard as guards
    participant DB as mutes_db and moderation_delivery
    participant Work as tcbot.workers.enforcement.core
    participant Bot as Telegram
    Flow->>Guard: enforcement_refusal min_role moderator
    Flow->>DB: active_groups and with_primary_groups
    Flow->>Bot: upload_proof_for_action optional
    Flow->>Guard: enforcement_refusal again after proof
    Flow->>Bot: demote_before_enforcement trigger mute
    Flow->>Guard: enforcement_refusal again after demote
    Flow->>DB: record_mute with until and enforcement chats
    DB-->>Flow: decision id and apply run id
    Flow->>Work: deliver_queued_run for apply run
    Work->>Bot: resolve target once then mute_member in each group
    Work-->>Flow: run report and delivery outcome
    Flow->>Bot: post mute log and edit summary prompt
```

`mutes_db.record_mute()` writes the decision, case, optional proof archive, and
apply run in one transaction with idempotency key
`moderation:{action_id}:apply:v1`. A failed write aborts before any group is
touched. `demote_before_enforcement()` is best effort and runs before that
write: a lookup or demote failure is logged and the mute proceeds, so a
transient database problem cannot block enforcement. The executor's later gate
still re-reads the target at the mutation point.

A later mute supersedes the prior one: a new permanent mute clears the expiry,
and a new timed mute keeps the later of the new and stored deadlines. The
stored `duration_seconds` is the remaining lifetime while the moderator's
original request is kept in metadata. A timed mute never shortens a longer
expiry or replaces a permanent one.

## Timed state machine

```mermaid
stateDiagram-v2
    [*] --> Active_permanent: record_mute with no expiry
    [*] --> Active_timed: record_mute with until in future
    Active_timed --> Expired: expiry passes at query time
    Active_permanent --> Revoked: revoke_mute_and_queue_unmute
    Active_timed --> Revoked: revoke_mute_and_queue_unmute
    Active_timed --> Superseded: a later mute extends or outranks it
    Active_permanent --> Superseded: a later mute is permanent
    Superseded --> Active_permanent
    Superseded --> Active_timed
    Expired --> [*]
    Revoked --> [*]
```

A mute is one decision in `moderation_actions`, keyed by a partial unique index
that allows one active mute per target. `record_mute()` serializes per user with
an advisory lock, so two simultaneous mutes of one user record instead of
surfacing a database error. Expiry is evaluated at query time by
`get_active_mute()` and `active_mute_docs()` using
`expires_at is null or expires_at > now()`, so no background sweep is needed
for an honest active view. An apply run whose decision expired while it waited
is cancelled by the worker instead of muting a user after the deadline.

## Unmute and replay

`execute_unmute()` loads the active mute, fetches the groups before revoking,
and calls `mutes_db.revoke_mute_and_queue_unmute()` with the mute id it read, so
a newer re-mute cannot be revoked by a stale unmute. It also refuses the unmute
when an active federation ban exists: the Telegram mute and unban call both
replace the participant's complete banned rights, so lifting the mute would
also lift the ban while the database still records it. The transaction moves the
decision to `revoked` and queues a `revoke` run with idempotency key
`moderation:{action_id}:revoke:manual:v1`. The worker restores full permissions
with an explicit all-allowed `ChatPermissions(...)` object, because the client
has no all-permissions shorthand and an omitted right would be written as a
restriction by `ChatPermissions.write()`, including tag editing on Kurigram
2.2.28. `revoked == 0` is an idempotent "no active mute" reply, including when a
newer re-mute superseded the decision this command read. The record clear runs
before the success announcement, so a failed clear cannot announce a successful
unmute.

```mermaid
flowchart TD
    JOIN[Member joins a connected group] --> LIVE[active_mute_docs]
    LIVE --> APPLY[restrict again with stored until]
    CONNECT[Group connects] --> REPLAY[queue_connect_replay]
    REPLAY --> RUN[one apply run per active ban or mute for the new chat]
    RUN --> WORK[worker delivers to the one chat]
```

Join handling replays active mutes through `active_mute_docs()`. Both the join
and replay paths share `telegram_actions.mute_is_enforceable()`: a timed mute
with under 35 seconds left is left to expire instead of being applied as a
permanent Telegram restriction.

When a group
connects, `moderation_delivery.queue_connect_replay(chat_id, user_ids)` reads every
active ban or mute for those users and queues one bounded apply run per decision
with idempotency key
`moderation:{action_id}:connect-replay:{chat_id}:{event}:{type}:v1`. A revoke run
is cancelled by the worker when `newer_active` is true, so a replayed restriction
cannot undo a newer decision. The eager replay also skips a mute for a target
with an active ban, because `channels.editBanned` replaces the complete
restriction object and the mute would replace the ban. See
[Connection](connection.md).

## Database impact

A mute is one `moderation_actions` row with `action_type = 'mute'` and a partial
unique index allowing one active mute per target. Fields include `expires_at`,
`duration_seconds`, `case_id`, `evidence_upload_id`, and `metadata`. The apply
and revoke runs are durable work in the enforcement tables, with per-target
statuses and up to three attempts. See [Persistence](persistence.md).

## Logging and edge cases

`mute_log()` and `unmute_log()` in `tcbot/modules/helper/logs/moderation.py`, and the proof caption builders
produce federation log posts. The moderator prompt is edited with a delivery
summary. Duration display uses `fmt_duration()` from `time_and_date.py`; a
partial unit keeps its remainder so the displayed value never understates the
stored deadline. All user-facing text comes from the catalog, and messages are
sent through the rich transport with no parse mode.

- A mute whose deadline passes while its apply run waits is cancelled rather
  than served late.
- A revoke run with `newer_active` true is cancelled so a replayed restriction
  cannot undo a newer decision.
- A duration-shaped token the parser rejects stops the command with a duration
  notice; it never becomes reason text or a permanent mute.
- A timed mute that expires needs no row rewrite; the active views read the
  deadline at query time.
- Self, bot, Telegram, and protected targets are refused; lower staff roles are
  demoted at enforcement time.

## Exact names and validation

| Name | Owner | Role |
|---|---|---|
| `cmd_mute`, `cmd_unmute` | `mute.py` | Command entry points. |
| `parse_duration`, `fmt_duration` | `time_and_date.py` | Duration parsing and display. |
| `mute_conversation` | `mute_conversation.py` | ConversationHandler factory. |
| `execute_mute` | `mute_executor.py` | Apply orchestration. |
| `execute_unmute` | `mute_executor.py` | Revoke orchestration. |
| `record_mute` | `mutes_db.py` | Decision, case, proof, apply run. |
| `revoke_mute_and_queue_unmute` | `mutes_db.py` | Atomic revoke and revoke run. |
| `get_active_mute`, `active_mute_docs` | `mutes_db.py` | In-force views. |
| `queue_connect_replay` | `moderation_delivery.py` | Durable replay for a new chat. |

```bash
uv run pytest tests/ -q -k mute
```

Relevant tests include `tests/moderation/mute_*_cases.py` and `tests/runtime/time_and_date_cases.py`.
