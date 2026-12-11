# Security and authorization

This page defines who may act, on whom, and in which chat. Every ambiguous case
is resolved against denying the action. The guards themselves are part of the
[system spine](../flows/system.md).

## Tier hierarchy

The federation tiers are `owner`, `admin`, `developer`, and `moderator`. Ranks
are compared numerically; a higher rank wins, and equal rank never grants
permission over a peer. The single source of truth is
`tcbot/database/users_roles.py`.

| Tier | Rank | Label | Assignable | Set membership |
|---|---|---|---|---|
| `owner` | 4 | Owner | No, set only by the seed or a direct assignment | `OWNER_ADMIN_ROLES` |
| `admin` | 3 | Admin | Yes, by Owner only | `STAFF_ROLES`, `OWNER_ADMIN_ROLES` |
| `developer` | 2 | Developer | Yes | `STAFF_ROLES`, `VALID_ROLES` |
| `moderator` | 1 | Moderator | Yes | `STAFF_ROLES`, `VALID_ROLES` |

`VALID_ROLES = ("developer", "moderator")`; `STAFF_ROLES` is admin, developer,
and moderator; `OWNER_ADMIN_ROLES` is owner and admin. `role_rank()` maps an
unknown or missing role to `0`, and `get_effective_role()` ignores stored values
outside the vocabulary. `guards.required_rank()` maps an unknown tier name to a
value no real role reaches, so a typo can only refuse an action.

## Decorator gates

Handlers apply decorators in a fixed order: `ratelimiter()` outermost, the
required authorization guard second, and `log_execution` innermost.

| Gate | Minimum |
|---|---|
| `owner_only` | Owner. |
| `staff_only` | Admin. |
| `mod_only` | Developer. |
| `basic_mod_only` | Moderator. |

All gates refuse the anonymous-admin placeholder, fail closed on a lookup
error, and re-raise `asyncio.CancelledError`. The `owner_only` gate refreshes the
cached owner role before the rank check later in the same request. The three
rank gates also refuse a caller under an active federation ban: rank alone
admits nothing, because a banned holder keeps the role row whenever the
best-effort demote failed and needs no landed group ban to act from DM. The
Owner tier keeps its id-only rule, since no protected path can leave the
Owner under an active ban.

## Permission catalog

Capability checks call `users_roles.has_permission(uid, key)` directly, which
runs the SQL function `actor_has_permission(user_id, permission_key)`. That
function resolves the active assignment, walks its role permissions, and
returns false for a missing, expired, or unknown permission. Key format is
`^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$`.

The seed catalog defines keys across the `audit`, `automation`, `community`,
`groups`, `members`, `moderation`, and `roles` resources. Representative grants:

| Permission | admin | developer | moderator | owner |
|---|---|---|---|---|
| `roles.promote` | yes | no | no | yes |
| `roles.demote` | yes | no | no | yes |
| `roles.review_promotion_requests` | no | no | no | yes |

Capability checks are explicit at the call site; there is no separate decorator
gate. Current authorization uses the tier gates and executor-versus-target
guards below, so no production flow calls `has_permission()` today.

## Executor and target checks

The decorator answers "may this user run this command at all". The guards in
`modules/helper/guards.py` answer "may this executor act on this specific
target". Both are required; neither substitutes for the other.

| Function | Purpose |
|---|---|
| `resolve_and_check` | Read both roles fresh, check tier and outrank, reply on refusal. |
| `classify_and_check` | Run `identity.classify` and `resolve_and_check` in parallel. |
| `enforcement_verdict`, `enforcement_refusal` | Re-check tier and outrank at enforcement time, after the proof window. |
| `recheck_executor_rank` | Verify a tapper still holds rank on a late conversation tap. |
| `check_callback_staff`, `check_callback_executor` | Answer the callback spinner and re-check rank. |
| `outranks` | Single owner of the rank comparison; equal rank refuses; a role-less target passes. |
| `can_demote_admin` | Demoting an Admin requires the Owner; the Owner is never demotable. |
| `banned_target_refusal` | A banned target must not gain rank. |

Fail-closed rules that apply everywhere: both roles are read with `fresh=True`;
a role-lookup failure refuses; `identity.classify()` raises rather than
degrading a target to `"user"`; cancellation propagates; every tier gate and
capability check rejects on lookup failure. The executor's own active-ban
state is part of the same check: `enforcement_verdict` returns
`BANNED_EXECUTOR` when the executor is federation-banned, `staff_access` and
`recheck_executor_rank` refuse a banned role holder, and an unreadable ban
read fails closed everywhere.

## Protected targets

`identity.classify()` produces an `Identity` with a `kind` from `IdentityKind`.
`identity.refuse_message()` and `identity.refuse_role()` consult `_REFUSE_KEYS`,
the single table of refused `(action, kind)` pairs.

| Action | Refused identity kinds |
|---|---|
| `ban`, `kick`, `mute` | `self`, `this_bot`, `telegram`, `anon_admin`, `owner` |
| `warn` | `self`, `this_bot`, `telegram`, `other_bot`, `anon_admin`, `owner` |
| `unban` | `self`, `this_bot`, `telegram`, `anon_admin`, `owner`, `admin`, `developer`, `moderator` |
| `unmute` | `self`, `this_bot`, `telegram`, `other_bot`, `anon_admin`, `owner` |
| `promote` | `self`, `this_bot`, `telegram`, `other_bot`, `anon_admin`, `owner`, `admin` |
| `demote`, `unwarn`, `resetwarns` | `self`, `this_bot`, `telegram`, `other_bot`, `anon_admin`, `owner` |

Special IDs are `TELEGRAM_USER_ID = 777000` and `ANONYMOUS_BOT_ID = 1087968824`.
Lower staff roles are deliberately absent from the ban, kick, and mute rows
because those paths demote the target first; refusing there would make the
documented demote unreachable.

## Demote gates

| Gate | Policy | Used by |
|---|---|---|
| `demote_before_enforcement` | Best effort. A lookup or demote failure is logged and enforcement still runs. | Ban, kick, mute, warn threshold, join enforcement, connect replay. |
| `demote_before_unban` | Fail closed. A failed or no-op demote while the role still resolves blocks the action. | `/tcunban`, appeal approval. |

The best-effort rule exists because a transient database failure must not block
the Telegram enforcement; on the direct ban and mute paths the demote runs
before the decision write, and the caller's later gate re-reads the target at
the mutation point. Unban and appeal approval fail closed because a staff holder
must never keep rank after a ban lifts. A no-op demote re-reads the live role: a
target that became Owner during the proof window is returned as `owner` and
refused, a different staff role is retried once against the live role, and a
role that still survives is reported loudly while enforcement continues. The
unban gate treats a surviving Owner as protected because the Owner row is not
demotable. See [Roles](../flows/roles.md) and
[Connection](../flows/connection.md).

Telegram stores a participant's ban and mute as one `ChatBannedRights` object.
The application therefore refuses a mute while a ban is active, refuses an
unmute while a ban is active, and makes a mute revoke yield to an active ban. A
new ban revokes the active community mute in the same transaction, because the
ban replaces the whole restriction object. The symmetry now holds in the
delivery worker too: a ban revoke and a kick repair are refused while a mute
is active (the lift would clear the mute at Telegram while its row stays
active), and a stale lift that already cleared chats queues a durable
corrective re-apply of the mute for them.

## Role cache freshness

| Cache | L1 TTL | Redis TTL | Prefix |
|---|---|---|---|
| `effective_role_cache` | 60 s | 90 s | `role` |
| `owner_id_cache` | 300 s | 360 s | `owner` |

Display reads use the cached path; enforcement reads pass `fresh=True`, which
routes through `TwoLevelCache.refresh()`. A generation guard discards a fresh
result that overlapped a revocation. Role writes invalidate the effective-role
cache. An owner assignment uses a generation-guarded owner refresh, verifies
exactly one owner row, then clears all role cache keys.

## Cross-group isolation

`KeyedUpdateProcessor` serializes updates per `(chat, user)` pair, and
`modules/helper/scope.py` returns the matching per-chat, per-user
`ctx.user_data` payload through `flow_scope()`. The application-level
`ConversationHandler` only flattens entry points, states, and fallbacks into
Kurigram handlers; it does not own conversation keying. Two actions of one
moderator in different groups therefore cannot overwrite each other.
`callback_is_current()` rejects buttons from an older prompt or a callback
with no recorded prompt identity.

`guards.require_federation_origin()` allows private chats only when
`allow_private` is set, short-circuits on `cfg.is_primary_group(chat_id)` or
  `cfg.is_infrastructure_chat(chat_id)`, and
otherwise requires `groups_db.is_connected(chat_id, fresh=True)`. A disconnected
group or a lookup outage blocks the action, which prevents a non-federation chat
from aggregating into a federation-wide threshold ban. Callback prompts may
carry the opener as a trailing `:{executor}` segment so a different tapper gets
an alert while the prompt stays live.

## Telegram API surface is not an authorization bypass

Kurigram 2.2.28 speaks MTProto and exposes a much wider method surface than the
HTTP Bot API. Telegram documents that a session authorized with a bot token is
still a bot identity, that bots may call most MTProto methods, and that each
method's own eligibility note decides whether bots may use it. The moderation
methods this application calls build requests such as `channels.editBanned` and
`messages.deleteChatUser`, which Telegram documents as callable by users and bots
while still listing `CHAT_ADMIN_REQUIRED`, `PEER_ID_INVALID`, and target-state
errors. `CHAT_WRITE_FORBIDDEN` is documented for `channels.editBanned` but not
for `messages.deleteChatUser`, and `RIGHT_FORBIDDEN` is a Kurigram error rather
than a documented error of either method. A raw call therefore cannot supply
a right the acting bot was not granted. This bot does not call
`channels.editAdmin`: federation roles are database roles, not Telegram
administrator grants.

The layers stay separate in code: `tcbot/telegram_actions.py`
is the single owner of member-restriction primitives. It calls the `Client`
wrappers (`ban_chat_member`, `unban_chat_member`, `restrict_chat_member`) and
resolves a numeric target once before federation fan-out. A local peer miss
means no group can receive the action, so the run is cancelled as one terminal
outcome instead of failing in every group; a server-side refusal is propagated
unchanged. A zero access hash is only a lookup hint for bots, not a usable final
peer for `channels.editBanned`, so no raw shortcut bypasses Telegram's checks.
The application's own role and group checks decide whether to call any of them
at all. `BOT_CHANNELS_NA` and `BOT_GROUPS_BLOCKED` are account-level limits
documented by Telegram, not something the bot can override. Flood waits, target
state, and chat membership remain server-side checks. Expected refusals
(missing rights, a refused rights object (`BANNED_RIGHTS_INVALID`), an absent
participant, a deleted account, or a target Telegram cannot address) are
terminal ledger outcomes with no automatic retry. The
shared partial-delivery reporter reads that stored classification: a confirmed
Telegram refusal or an expected terminal cancellation is logged as a warning,
while an internal cancellation or a failure with no recognized refusal code
still reaches the error channel. A numeric id Telegram cannot address
cancels the whole run once before any group is claimed; only a server peer
refusal becomes a permanent target-level failure. Rich message transport is also a single
owner: no feature module calls a raw send, reply, edit, or forward method
outside `modules/helper/rich/`.

Official references: Telegram's [Working with bots using MTProto](https://core.telegram.org/api/bots),
[Bot API](https://core.telegram.org/bots/api), [channels.editBanned](https://core.telegram.org/method/channels.editBanned),
and [channels.editAdmin](https://core.telegram.org/method/channels.editAdmin).
The Kurigram documentation site was unavailable behind a bot challenge during
this review; the installed package source and the upstream README were used
instead.
