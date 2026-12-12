# Banning

This document follows one federation ban from command entry to appeal delivery.
It is the worked example for the whole system: the spine is in
[system.md](system.md), the authorization chain in
[permissions.md](permissions.md), and the worker lifecycle in
[persistence.md](persistence.md).

## Purpose and ownership

A federation ban records a `ban` decision in `moderation_actions` and applies a
Telegram ban across all active connected groups plus the primary groups. A ban
requires a reason and landed proof, archives every uploaded item, posts a
federation log with an appeal deep link, and queues durable enforcement. Proof
and log message ids, the appeal link, and the review slot are part of the
decision document.

Ownership: the command entry lives in `bans.py`; the flat modules
`ban_executor.py`, `ban_conversation.py`, `ban_proof_handlers.py`, and
`ban_session.py` own execution, the conversation factory, proof handlers, and
the proof-session registry. `ban_confirmation.py` owns the re-ban freshness
guard; `menus/proof.py` owns the shared proof prompt. Durable delivery lives in
`tcbot/workers/enforcement/core.py`; persistence lives in `bans_db/` and
`moderation_db.py`.

## Commands and access

| Command | Alias | Access | Origin |
|---|---|---|---|
| `/tcban <target> <reason>` | `/tcb` | Developer and above (`mod_only`) | Bot DM or a connected or primary group. |

The handler uses `ratelimiter(THROTTLE_FEDERATION)` outermost, then `mod_only`,
then `log_execution`. A disconnected group is refused, and a connection-state
outage blocks the action rather than letting a non-federation chat drive
federation-wide enforcement.

Targets resolve by reply, numeric ID, or `@username`. A typed ID or username
that verifies as a real user different from the quoted sender overrides the
reply; a restated ID naming the quoted user is dropped from the reason. A reason
is required and shares the common 1000-character cap. Overlong inline reasons
fail fast before any role lookup. See
[Extraction and user data](extraction-user-data.md).

## Conversation states and callbacks

```mermaid
stateDiagram-v2
    [*] --> WAITING_UPDATE_CONFIRM: active ban found and re-ban offered
    [*] --> WAITING_PROOF: reason inline
    WAITING_UPDATE_CONFIRM --> WAITING_PROOF: ban_continue from live prompt
    WAITING_UPDATE_CONFIRM --> [*]: ban_cancel
    WAITING_PROOF --> COLLECT: media arrives
    COLLECT --> WAITING_PROOF: more media
    WAITING_PROOF --> EXECUTE: Done tap silence window or 60s cap
    WAITING_PROOF --> [*]: cancel or fallback timeout
    EXECUTE --> [*]: record deliver audit summary and DM
```

| State | Value | Meaning |
|---|---|---|
| `WAITING_PROOF` | 0 | Collecting proof media. |
| `WAITING_UPDATE_CONFIRM` | 1 | Confirming a re-ban of an active ban. |

| Callback | Effect |
|---|---|
| `ban_continue` | Continue a re-ban from a live prompt. |
| `ban_cancel` | Cancel the prompt. |
| `ban_done_proof` | Flush collected proof now. |

The re-ban confirmation shows existing and new reasons plus `View Log` and
`View Proof` links. Prompt freshness is checked with `scope.callback_is_current()`
using `ban_prompt_chat_id` and `ban_prompt_msg_id`, so a tap from an older
prompt is discarded. The scope carries `ban_awaiting_confirm` while this card
is open; the flat proof-media handler releases those updates until Continue is
tapped, so an existing ban is never updated without explicit confirmation.

## Entry to proof collection

```mermaid
flowchart TD
    CMD[/tcban target reason/] --> G{rate tier origin guards}
    G -->|denied| REFUSE[Refusal reply]
    G -->|ok| RESOLVE[resolve_mod_target min_role developer allow_private true]
    RESOLVE --> REASON[parse_inline_reason and reason length cap]
    REASON --> SAVE[retire previous moderation flow and write BAN_USER_DATA_KEYS]
    SAVE --> OLD{get_active_ban}
    OLD -->|found| CONF[WAITING_UPDATE_CONFIRM with ban_continue and ban_cancel]
    CONF -->|ban_continue| PROOF[WAITING_PROOF]
    OLD -->|none| PROOF
```

The active-ban lookup fails closed: an outage replies with the database retry
notice and clears the flow scope instead of degrading into a fresh ban that
wastes a proof round.

`ban_confirmation.py` owns `stale_ban_callback()`. `on_ban_update_continue()`
answers the query, re-checks the tapper with
`recheck_executor_rank(min_role="developer")`, clears `ban_awaiting_confirm`,
and continues to proof collection. Every moderation command entry calls
`scope.retire_moderation_flows()` first, so starting a different action ends
the previous one instead of letting two flows share one conversation scope.

## Proof flush

```mermaid
sequenceDiagram
    participant Mod as Moderator
    participant Flow as ban proof handlers
    participant Reg as proof_session registry
    participant Bot as Telegram
    Mod->>Flow: photo video animation or document
    Flow->>Reg: append message to (chat_id, user_id) session
    Reg->>Flow: deadline is first arrival plus 60 seconds
    Mod->>Flow: ban_done_proof tap
    Flow->>Reg: set flushing flag synchronously
    Flow->>Reg: cancel the debounce timer task
    Reg-->>Flow: one claim wins over the timer
    Flow->>Bot: send rich slideshow(s) to PROOFS
    Bot-->>Flow: landed rich message ids and expected count
```

The session is keyed by `(chat_id, user_id)` and carries a snapshot of the flow
scope. `_flush_session()` owns the session from its first await. It sleeps in
slices bounded by `cfg.album_debounce` and the hard 60-second deadline, then
flips `flushing` as a synchronous claim so `Done` and the timer cannot both
execute. Its `finally` block removes the registry entry and clears that
conversation's ban keys only when it still holds the same session. At shutdown
`drain_proof_sessions()` waits for running flushes up to 30 seconds, then
cancels those still in their silence window. See [Proof](proof.md).

## Enforcement gate and decision write

The enforcement path re-checks the executor three times: before any proof upload
or record write, again before the decision write, and a third time after the
demote gate. A refusal edits the prompt and leaves no decision record or
delivery run behind.

```mermaid
flowchart TD
    EX[execute_ban] --> G1[enforcement_refusal min_role developer]
    G1 -->|refused| EDIT1[edit prompt with refusal]
    G1 -->|allowed| PRE[prefetch active_groups and gather target locale plus active ban]
    PRE --> UP[upload_proof_media to PROOFS]
    UP --> COMPLETE{proof complete for new ban}
    COMPLETE -->|no| FAIL[edit prompt with proof failure]
    COMPLETE -->|yes| SCOPE[with_primary_groups with primary and origin groups]
    SCOPE -->|groups fetch failed| GFAIL[edit prompt with groups failure, no decision written]
    SCOPE --> G2[enforcement_refusal again after proof]
    G2 -->|refused| EDIT2[edit prompt with refusal]
    G2 -->|allowed| DEMOTE[demote_before_enforcement]
    DEMOTE --> G3[enforcement_refusal again after demote]
    G3 -->|refused| EDIT3[edit prompt with refusal]
    G3 -->|allowed| WRITE[execute_ban_record]
```

`groups_db.with_primary_groups()` merges connected groups, the configured
primary group, and the originating group. A ban issued from bot PM has no group
origin, so the scope is the primary group alone. A failed connected-group fetch
aborts before any decision is written (`banning.groups_fail.body`): the prompt
is edited with the failure notice and the moderator retries once the database
recovers, instead of filing a reduced-scope ban that would stay unenforced in
the other connected groups.

`demote_before_enforcement(trigger="ban")` runs before the decision is written,
because creating the ban also queues its durable apply run. A protected-role
verdict therefore refuses the action before any record, proof reference, or
enforcement run exists. A role-lookup failure inside the gate is logged loudly
and enforcement still runs, so a transient database outage cannot block the
action. The ban path then verifies the demote with a fresh role read: a
successful read that still finds a role refuses the ban (the banned user
cannot rejoin to trigger join-time repair), while a failed verify read keeps
the best-effort semantics. See
[Permissions](permissions.md#demote-gates-best-effort-versus-fail-closed).

## Decision, delivery, audit, and summary

```mermaid
sequenceDiagram
    participant Flow as execute_ban
    participant DB as bans_db and moderation_delivery
    participant Work as tcbot.workers.enforcement.core
    participant Bot as Telegram
    participant Mod as Moderator
    participant Target as Banned user
    Flow->>Bot: demote_before_enforcement trigger ban best effort
    Flow->>DB: create_ban or update_ban with proof and apply run in one transaction
    DB-->>Flow: canonical ban_id and enforcement_run_id
    Flow->>Bot: post federation log with proof and appeal buttons
    Flow->>DB: set_log_message_id
    Flow->>Work: deliver_queued_run for the apply run
    Work->>Bot: resolve target once then ban_member in each group
    Work-->>Flow: run report and delivery outcome
    Flow->>Mod: edit prompt with applied summary
    Flow->>Target: DM appeal deep link
```

`create_ban()` and `update_ban()` write the decision, open and close its case,
archive proof, and queue the `apply` run with idempotency key
`moderation:{action_id}:apply:v1` in one transaction. A unique partial index
permits one active ban per user; the loser of an insert race reuses or supersedes
the canonical record, so the log, appeal link, and target button all name the
surviving record.

Proof is mandatory for every filed ban. A partial gallery, measured by
`expected_item_count` against landed items, or a total upload failure aborts
the ban. A re-ban must supply a fresh complete batch: it is a new decision with
a new reason, so the previous evidence is never reused. The prior proof link is
shown in the re-ban caption only as a reference.

## Enforcement worker retry lifecycle

```mermaid
stateDiagram-v2
    [*] --> Queued: decision commits with a run
    Queued --> Running: claim_run or claim_runs
    Running --> Succeeded: Telegram accepted
    Running --> Skipped: benign Telegram refusal
    Running --> Failed: transient failure with attempts remaining
    Running --> Terminal: permanent failure or attempts exhausted
    Failed --> Queued: after its retry deadline or stale requeue
    Succeeded --> [*]
    Skipped --> [*]
    Terminal --> [*]
```

An OPEN circuit pauses the worker entirely so no attempt is burned without a
delivery; a HALF_OPEN circuit claims a single probe. Claims are sized by the
breaker's `admission_headroom` and delivered in chunks so a mid-batch opening
cannot skip a claimed target. After each chunk the worker re-reads the action; if
a revoke or expiry committed while the chunk was in flight, it stops before the
next chunk, queues a durable corrective revoke for the chats the chunk reached,
and cancels the apply run. When that corrective queue cannot be written, the
run is deferred back to the queue instead of cancelled, so no chat is stranded
with a stale restriction. Each target has three attempts. `_record_target()`
appends an attempt row and moves the target to `succeeded`, `skipped`, or
`failed` with a retry deadline: five minutes by default, or the flood wait
Telegram asks for. A refusal from a demoted bot or lost
membership is a permanent failure with no retry deadline, so it stays visible
for operator repair. `redrive_run()` lets an operator bring failed targets
forward without creating a new decision. Full detail is in
[Persistence](persistence.md#enforcement-worker-lifecycle).

## Audit, summary, and appeal handoff

`ban_log()` and `ban_update_log()` in `tcbot/modules/helper/logs/bans.py` build the federation log
posted to `cfg.logs` through `send_log`. The keyboard carries a proof link and an
appeal deep link built by `rich.link.appeal_deep_link()`. The moderator's prompt is
edited in place with the applied, failed, and pending counts from
`delivery_outcome()`. The target receives a DM with the same deep link only
when a durable run exists and at least one group applied or is pending, so a
fully failed delivery never tells the target they are banned; a
`Forbidden` there is expected. The proof caption uses `proof_caption_new` for a
new ban and `proof_caption_update` for a re-ban.

## Edge cases

- An active-ban lookup failure fails closed with the database retry notice and
  clears the flow scope instead of starting a proof round that would abort.
- Any ban with partial or missing proof is refused before any record is
  written, including a re-ban; the previous proof link is a caption reference
  only, never the new decision's evidence.
- A failed group ban is recorded per target and retried; it does not roll back
  the decision. A group that refused because the bot lost rights is a permanent
  failure and stays visible for operator repair.
- A timed decision that expired while its run waited is cancelled rather than
  served late.
- The demote step is best effort: a role-lookup failure is logged and ban
  enforcement still runs. A successful post-demote verify read that still
  finds a role refuses the ban instead (see above).
- The proof conversation is per chat and per user, so simultaneous flows stay
  isolated.
- A late command sent while a flush is already executing does not cancel the ban.
- Other registered commands sent during proof collection pass through to their
  own handlers; re-entering the ban command still ends the pending flow.
- A proof prompt is rendered only for a positive resolved target. Text handlers
  that have no live ban pass the message through, so ordinary group text cannot
  start a target-less "Banning 0" evidence session. Cancelling a proof session
  awaits its flush task before clearing the scope.

## Exact names

| Name | Owner | Role |
|---|---|---|
| `cmd_ban_start` | `bans.py` | Validated entry point. |
| `_ask_update_confirm` | `bans.py` | Re-ban prompt and prompt identity. |
| `ban_conversation` | `ban_conversation.py` | ConversationHandler factory. |
| `on_proof_received` | `ban_proof_handlers.py` | Buffer proof into a session. |
| `on_done_proof` | `ban_proof_handlers.py` | Claim and run the flush from Done. |
| `_flush_session` | `ban_session.py` | Debounce timer flush owner. |
| `execute_ban` | `ban_executor.py` | Full enforcement orchestration. |
| `execute_ban_record` | `ban_executor.py` | Decision write and federation log. |
| `on_ban_update_continue` | `ban_confirmation.py` | Re-ban confirmation handler. |
| `stale_ban_callback` | `ban_confirmation.py` | Prompt freshness guard. |
| `demote_before_enforcement` | `helper/demote_actions.py` | Best-effort pre-fanout demote. |
| `run_once`, `deliver_queued_run` | `workers/enforcement/core.py` | Durable delivery. |

## Persistence touchpoints

| Table or helper | Writer | Purpose |
|---|---|---|
| `moderation_actions` | `bans_db._writes` | Ban decision and lifecycle. |
| `moderation_cases` | `moderation_db` | One investigation per incident. |
| `moderation_evidence_uploads`, `moderation_evidence_items` | `moderation_db` | Landed proof batch. |
| `moderation_messages` | `bans_db._writes` | Federation log references. |
| `moderation_enforcement_runs`, `_targets`, `_attempts` | `moderation_delivery` | Durable apply queue and ledger. |
| `moderation_appeals` | `bans_db._writes` | Appeal record and review slot. |
| `moderation_notification_tasks` | `notifications_db` | Durable review-card edits. |

## Validation

```bash
uv run pytest tests/ -q -k ban
```

Relevant tests include `tests/moderation/ban_*_cases.py`, `tests/moderation/proof_items_cases.py`, and
`tests/moderation/moderation_enforcement_cases.py`.
