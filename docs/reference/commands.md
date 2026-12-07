# Commands

This page lists every command, its aliases, access tier, and allowed origin.
Commands are matched by `build_prefixed_filters()` against all configured
prefixes (`/`, `!`, and `.` by default), so each alias works with every prefix.
Callback-only panels are listed at the end.

## Moderation

| Module | Commands | Access | Origin |
|---|---|---|---|
| `bans.py` | `/tcban`, `/tcb` | Developer and above | Bot DM, connected or primary supergroup/forum. |
| `unban.py` | `/tcunban`, `/tcunb` | Developer and above | Bot DM, connected or primary supergroup/forum. |
| `kick.py` | `/tckick`, `/tck` | Moderator and above | Connected or primary supergroup/forum. |
| `mute.py` | `/tcmute`, `/tcm`, `/tcunmute`, `/tcunm`, `/tcum` | Moderator and above | Connected or primary supergroup/forum. |
| `warns.py` | `/tcwarn`, `/tcw`, `/tcunwarn`, `/tcunw`, `/warns`, `/warnlist`, `/resetwarns`, `/clearwarns` | Moderator and above | Connected or primary supergroup/forum. |
| `check.py` | `/checkme`, `/cme` | Anyone | Any chat. |
| `check.py` | `/check`, `/c`, and the history drill-down callbacks | Moderator and above | Any chat; the profile of another user is a staff surface. |
| `spy.py` | `/spy` | Moderator and above | Any chat. Lists the connected groups the target is in now, checked live per group. |
| `appeals.py` | `/start appeal_<ref>` deep link, `#appeal` in the main group, appeal review callbacks | Banned member or staff reviewer | Deep link is private; group tag requires the primary group. |

## Groups

| Module | Commands | Access | Origin |
|---|---|---|---|
| `connect.py` | `/tcconnect`, `/tccon`, plus `MY_CHAT_MEMBER` events | Group owner; event driven | Supergroup or forum only. |
| `connect.py` | `/tcreconnect` | Owner only | Any chat; re-prompts every joined supergroup that is not connected. |
| `disconnecting.py` | `/tcdisconnect`, `/tcdiscon` | Group creator or federation staff; `/rmtc` is Admin and above only | In-group or numeric chat id. |

## Roles

| Module | Commands | Access |
|---|---|---|
| `admins.py` | `/tcpromote`, `/tcp`, `/tcdemote`, `/tcd` | Staff and Owner. |
| `promote_requests.py` | `/tcpromotelist`, `/tcplist` | Staff and Owner. |
| `promote_requests.py` | `/tcpromoterequests`, `/tcreqs` | Anyone; opens a self-request to the Owner and refuses callers who already hold a role. |
| `promote_requests.py` | `promo_approve:*`, `promo_reject:*` callbacks | Owner. |
| `admins.py` | `promo_role:*`, `demote_confirm:*` callbacks | Staff prompts. |

## Information and utilities

| Module | Commands | Access |
|---|---|---|
| `language.py` | `/language`, `/lang`, `/langs`, language callbacks | Anyone; group scope requires manage rights. |
| `stats.py` | `/tcstats`, `/tcs`, stats callbacks | Anyone; drill-downs check rank. |
| `start.py` | `/start`, main-menu callbacks | Anyone. |
| `help.py` | `/help`, help callbacks | Anyone. |
| `about.py` | `about_menu` callback | Anyone. |
| `additional.py` | `additional_menu` callback | Anyone. |
| `privacy.py` | privacy callbacks | Anyone. |
| `greeting.py` | New-member, join-request, left-member, and migration events | Event driven. |

## Operator tools

| Module | Commands | Access |
|---|---|---|
| `maintenance.py` | `/leaveall`, `/exitall`, `/tcleave` | Owner only. |
| `maintenance.py` | `/cleanup`, `/tcclean`, `/tcc`, `/tcrepair`, `/tcr` | Staff and Owner. |
| `netspeed.py` | `/ping`, `/p`, `/speedtest`, `/st` | Owner. |

## Handler conventions

- Decorator order is `ratelimiter()` outermost, the required authorization guard
  second, and `log_execution` innermost. Message-event handlers are exempt from
  per-handler rate limits.
- Callback handlers answer `q.answer()` before visible work.
- Multi-step actions are built by factories under `modules/helper/pipelines/`
  and flattened by the `ConversationHandler` in `modules/helper/handlers.py`.
  Flow state is keyed per `(chat, user)` by `KeyedUpdateProcessor` and
  `flow_scope()`, not by the handler container.
- Every callback payload and conversation state is listed in
  [Callbacks and states](callbacks.md).

The authoritative command ownership table for developers is in
[Architecture overview](../architecture/overview.md#module-discovery-and-registration).
