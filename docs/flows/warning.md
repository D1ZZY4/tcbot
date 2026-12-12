# Warning

This document describes the warning pipeline: how warns are filed, how the
per-group and federation thresholds trigger an automatic ban, how staff are
exempted, and how warnings are cleared after a successful or partial enforcement.
The shared spine is in [system.md](system.md).

## Entry and filing

`cmd_warn` in `modules/warns.py` uses `ratelimiter(THROTTLE_MODERATION)`,
`basic_mod_only` (moderator tier), and `log_execution`. It resolves with
`allow_private=False` and `bot_check=True`, because a warning is scoped to the
origin group and a proven bot cannot accumulate meaningful warnings. A staff
target emits `identity.staff_notice()` but the warning still proceeds.

The conversation is built by `warn_conversation()` with
`BuildReason("warn", skip_allowed=False)`, `BuildProof("warn")`,
and `min_role="moderator"`. An escape filter keeps
`/tcunwarn`, `/warns`, and `/resetwarns` out of the reason fallback. The executor
adapter `_exec_warn()` pops the warn keys and calls `execute_warn()`. Before
writing those keys, `cmd_warn` calls `scope.retire_moderation_flows()`, which
ends a live ban proof session and clears every moderation key in this
conversation; a photo with no active target is released to other handlers.

| Callback data | Meaning |
|---|---|
| `warn_cancel` | Cancel the live warn prompt. |
| `warn_done_proof` | Flush collected proof and execute. |
| `warn_skip_proof` | Execute without proof. |

## Filing a warning

`execute_warn()` runs the enforcement rank gate five times at
`min_role="moderator"`: at entry, after proof, before the staff-exemption
demote, immediately before the threshold demote, and immediately before the
automatic ban record. It uploads optional proof before filing. `warns_db.add_warn()` takes a
user-wide advisory lock and then a per-chat lock, opens a case, archives optional
proof, inserts a completed `warn` decision with an expiry derived from
`cfg.warn_expiry_days`, closes the case, and reads the count from the
`warn_counts` view in the same transaction.

```mermaid
sequenceDiagram
    participant Flow as execute_warn
    participant Guard as guards
    participant DB as warns_db
    participant Bot as Telegram
    Flow->>Guard: enforcement_refusal min_role moderator
    Flow->>Bot: upload_proof_for_action optional
    Flow->>Guard: enforcement_refusal again after proof
    Flow->>DB: add_warn under user and chat advisory locks
    DB->>DB: case, proof, decision, close, count from view
    DB-->>Flow: current group warn count
    Flow->>Bot: warn log and issued or threshold reply
```

The two-lock order is fixed: the user lock always comes first, so a filing and a
clear cannot deadlock on the per-chat lock. The count read inside the transaction
always agrees with the row that was just written.

## Threshold evaluation and exemption

```mermaid
flowchart TD
    ADD[add_warn returns count] --> PG{"count >= cfg.warn_limit"}
    PG -->|yes| TG[threshold_trigger per_group]
    PG -->|no| FED{"cfg.fed_warn_limit > 0"}
    FED -->|no| ISSUE[plain issued reply]
    FED -->|yes| FC[federation_warn_count]
    FC --> FG{"fed_count >= fed_limit"}
    FG -->|yes| TG2[threshold_trigger fed_global]
    FG -->|no| ISSUE
    TG --> ROLE[get_effective_role fresh]
    TG2 --> ROLE
    ROLE --> FAIL{lookup failed}
    FAIL -->|yes| RETRY[database retry reply]
    FAIL -->|no| STAFF{role is staff}
    STAFF -->|yes| S_GUARD[enforcement_refusal Warn staff exemption]
    S_GUARD -->|refused| RETRY
    S_GUARD -->|allowed| DEM[Demote.execute trigger warn then exempt reply]
    STAFF -->|no| GUARD[enforcement_refusal Warn threshold demote]
    GUARD -->|refused| RETRY
    GUARD -->|allowed| ENF[demote_before_enforcement trigger ban]
    ENF --> OWNER{returned owner}
    OWNER -->|yes| PROTECTED[exempt failed reply no ban]
    OWNER -->|no| B_GUARD[enforcement_refusal Warn threshold ban]
    B_GUARD -->|refused| RETRY
    B_GUARD -->|allowed| BAN[automatic federation ban]
```

| Threshold | Condition | Notice key |
|---|---|---|
| `per_group` | `count >= cfg.warn_limit` (default 3, minimum 1) | `warnings.autoban.notice_per_group` |
| `fed_global` | `cfg.fed_warn_limit > 0` (default 0, disabled) and `federation_warn_count >= cfg.fed_warn_limit` | `warnings.autoban.notice_fed` |
| none | Neither condition holds | `warnings.issued.title` |

A failed `federation_warn_count()` read aborts with an honest failure reply
rather than silently skipping a federation threshold. The role read fails closed
as well.

Staff members are exempt from the threshold ban. `Demote.execute(trigger="warn")`
removes the role instead, and the reply distinguishes a real demotion from a
failed one based on the return value. `demote_before_enforcement(trigger="ban")`
then runs again immediately before the ban so a promotion between the exemption
read and the ban cannot leave rank after the ban lands. A fresh executor gate
runs directly before that demote, so a moderator demoted during the warning
reads cannot remove a role under cover of a ban that will then be refused. If
the demote gate reports `owner`, the protected role stops the automatic ban. See
[Permissions](permissions.md#demote-gates-best-effort-versus-fail-closed).

## Automatic ban and clearing rules

For a threshold ban, `execute_warn()` gathers `active_groups()` and
`get_active_ban()` before the demote gate. A failed group fetch aborts the
automatic ban before any demotion or decision write: the warning stays
recorded, no federation ban is filed, and the reply (`warnings.autoban.groups_fail`,
with the proof button) directs the moderator to ban manually. The origin group
joins the scope through `with_primary_groups(groups, (cfg.main_group,), chat_id)`.
When no ban is active
it calls `bans_db.create_ban(action_origin="automated", origin_chat_id=chat_id, ...)`
with the warn proof attached but not required, then posts the log, hands the
apply run to the enforcement worker, and reads `delivery_outcome()`. The
executor never clears warnings itself.

```mermaid
flowchart TD
    BAN[ban created and delivered by the worker] --> OK{any_ban_ok}
    OK -->|no| FAIL[threshold failure notice]
    OK -->|yes| WORK[worker clears each landed chat]
    WORK --> DONE[warning history stays for failed or disconnected chats]
```

`any_ban_ok` is true when an active ban already existed before this warning, at
least one group accepted the new ban, or a delivery is still pending. A newly
created decision row alone is not success; a pending delivery is not a failure.
Clearing is owned by `workers/enforcement/core.py`:

- The worker reads the per-target outcome and calls `clear_warns_for_chats` only
  for the chats where the automated ban landed.
- A failed group keeps its warnings, so its threshold can fire again once the
  delivery succeeds.
- A disconnected group is not in the run scope; its warnings stay in the
  history and are not replayed on reconnect. A later unban does not delete
  warning history, and the count shown by `/warns` remains honest.

## Expiry, management, and history

`cfg.warn_expiry_days` sets `expires_at` when the warning is filed; a value of
`0` creates no expiry. The `warn_counts` view, `get_warns()`, and
`remove_last_warn()` all exclude expired decisions at query time, so an expired
warning is history rather than an active warning. Clearing moves rows to
`revoked` instead of deleting them, preserving the audit trail.

| Command | Executor | Behavior |
|---|---|---|
| `/tcunwarn` | `execute_unwarn` | Reads count, revokes the newest live warning, logs new count. |
| `/warns` | `execute_warnlist` | Renders up to 50 newest warnings under an honest total header. |
| `/resetwarns` | `execute_resetwarns` | Clears all warnings in the current group and logs the count. |

All management commands fail closed with the database retry notice on a read or
write failure, and treat a zero count as a "no warnings" reply rather than an
error.

## Database impact

Warnings are `moderation_actions` rows with `action_type = 'warn'` and
`scope_type = 'chat'`. `warns_db` owns `add_warn`, `federation_warn_count`,
`clear_warns`, and `clear_warns_for_chats`. The `warn_counts` view,
`get_warns()`, and `remove_last_warn()` exclude expired decisions at query
time. `cfg.warn_expiry_days = 0` disables expiry. Every mutation of one target
takes a user-wide transaction lock, with a per-chat lock layered on top for a
filing. See [Persistence](persistence.md) for the case and evidence write path.

## Logging and edge cases

`warn_log()`, `unwarn_log()`, and `resetwarns_log()` in
`tcbot/modules/helper/logs/moderation.py` build the federation log posts. Threshold notices and issued replies use catalog
keys. Failures log with the target and chat identifiers.

- A total enforcement failure leaves warnings in place and reports a threshold
  failure notice.
- A failed group-list load files no automatic ban and removes no role; the
  moderator is directed to ban manually once the database recovers.
- A ban delivery still pending is reported as pending, not failed.
- Expired warnings remain in history but no longer count toward a threshold.
- The `>=` limit is deliberate: after a total failure the count still equals
  the limit, so the next warning re-fires the auto-ban.
- Concurrent warnings reach the threshold in order and both land instead of one
  getting a database-failure retry reply.

## Exact names and validation

| Name | Owner | Role |
|---|---|---|
| `cmd_warn` | `warns.py` | Command entry point. |
| `warn_conversation` | `warn_conversation.py` | ConversationHandler factory. |
| `execute_warn` | `warn_executor.py` | Filing and threshold orchestration. |
| `_clear_landed_warns` | `workers/enforcement/gates.py` | Complete versus partial clearing after an automated ban. |
| `execute_unwarn` | `warn_manage.py` | Single warn removal. |
| `execute_warnlist` | `warn_list.py` | Paginated history view. |
| `execute_resetwarns` | `warn_manage.py` | Group-wide clear. |
| `add_warn` | `warns_db.py` | Locked filing transaction. |
| `federation_warn_count` | `warns_db.py` | Federation-wide live sum. |
| `clear_warns`, `clear_warns_for_chats` | `warns_db.py` | Threshold and group clearing paths. |

```bash
uv run pytest tests/ -q -k warn
```

Relevant tests include `tests/moderation/warn_*_cases.py`.
