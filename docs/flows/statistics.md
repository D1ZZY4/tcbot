# Check and statistics views

This page documents the `/check` and `/tcstats` drill-down trees, their
pagination and callback navigation, the batched database reads behind each
panel, the rich rendering helpers, and the access tiers on the staff-only panes.
The callback registry is in [reference/callbacks.md](../reference/callbacks.md).

## Commands and entry points

| Command | Aliases | Handler | Rate limiter |
|---|---|---|---|
| `/checkme` | `/cme` | `check.py::cmd_checkme` | `THROTTLE_READ` |
| `/check` | `/c` | `check.py::cmd_check` | `THROTTLE_READ` |
| `/tcstats` | `/tcs` | `stats.py::cmd_stats` | `THROTTLE_READ` |

`/checkme` and the overview counts in `/tcstats` are available to any user.
`/check` and the stats drill-down panes are gated, as described in
[Access tiers](#access-tiers).

`/checkme` reads the caller role and active ban in parallel with
`asyncio.gather(..., return_exceptions=True)`. A failed ban read fails closed
with `checking.error.status_retry` instead of a clean verdict. An active ban
always renders `build_ban_summary()` with `checkme_ban_btn()`, even for staff, so
a banned staff member keeps the appeal link. The summary is a rich card: a
centered `Ban Status` title, a marked banned badge, the identity table, the
reason as a quote credited to the moderator, and a footer pointing at Details.

## `/check` drill-down tree

```mermaid
flowchart TD
    CMD([/check target or /c target]) --> PROFILE[Check.profile identity and counters]
    PROFILE --> BANS[check_bans target 0]
    PROFILE --> APPEALS[check_appeals target 0]
    PROFILE --> WARNS[check_warns target]
    PROFILE --> KICKS[check_kicks target 0]
    PROFILE --> MUTES[check_mutes target 0]
    BANS --> BANITEM[check_ban_item target ban_id]
    APPEALS --> BANITEM
    WARNS --> WARNCHAT[check_warn_chat target chat 0]
    KICKS --> KICKLIST[Paginated kick records]
    MUTES --> MUTELIST[Paginated mute records]
    BANITEM --> BACK[check_main target]
    WARNCHAT --> BACK
    KICKLIST --> BACK
    MUTELIST --> BACK
```

`/check` resolves its target with
`extract_target(update, args, ctx.bot, prefer_explicit=True)`, so a typed id or
username wins over a quoted message. `Check.profile()` then runs one
`gather_bounded` of ten independent reads plus an optional recognition note.
Per-group warn counts are summed into the federation total so no second query is
needed. A regular user with no role assignment sees `Not assigned` in the
assignment rows, a known role without stored assigner or date sees
`Not recorded`, and `Unknown - retry in a moment` is reserved for a failed role
read. See [Extraction and user data](extraction-user-data.md).

| Pane | Callback | Renderer |
|---|---|---|
| Profile | `check_main:<target_id>` | `menus/check/profile.py::CheckProfileMixin.profile` |
| Ban list | `check_bans:<target_id>:<page>` | `CheckBansMixin.bans_list` via `_ban_list_render` |
| Ban detail | `check_ban_item:<target_id>:<ban_id>` | `CheckBansMixin.ban_detail` using `build_ban_detail()` |
| Appeal list | `check_appeals:<target_id>:<page>` | `CheckBansMixin.appeals_list` via `_ban_list_render` |
| Warn groups | `check_warns:<target_id>` | `menus/check/events.py::CheckEventsMixin.warns_by_group` |
| Warns in one group | `check_warn_chat:<target_id>:<chat_id>:<page>` | `CheckEventsMixin.warns_in_group` |
| Kicks | `check_kicks:<target_id>:<page>` | `CheckEventsMixin.kicks_list` via `_event_list` |
| Mutes | `check_mutes:<target_id>:<page>` | `CheckEventsMixin.mutes_list` via `_event_list` |

The profile is one table with two centered group header rows, `Identity` and
`Activity`. Status values use a marked active label and an italic inactive
label; a failed read keeps the localized unknown label. The reason is never a
nickname: an unresolved target renders the localized unknown name while the
numeric ID keeps its own row. The configured Owner is classified as staff even
without a stored role assignment, so `/checkme` names the Owner role instead of
claiming a clean non-staff record.

The ban and appeal histories are tables with a `#`, `Ban ID`, `Status`, optional
`Reason`, `Date`, and `Time` column. Text stays left-aligned, IDs and status sit
in the centre, and a long reason is top-aligned so a wrapped row does not shift
the date and time. The number opens the ban detail. A page footer carries the
total and the page position. The ban detail is a centered `Ban Detail` title, an
identity table (user, user ID, banned by, admin ID), the reason as a quote
credited to the moderator, and a notes table (ban ID, status, date, time). The
status is marked while active and italic once lifted.

Warning groups render as a two-column table (group, warnings) with one drill-in
button per shown group, capped at 20 groups (`_WARN_GROUPS_CAP`); the header
still names the true warn and group totals, and an overflow notice names the
unshown remainder. A failed title lookup renders the localized unknown-group
label, never the numeric chat id as the group name. Warnings inside a group
render one collapsible `details` card per record whose summary names the warning
and its number, and whose body carries the date, time, reason, and actor on
separate lines. Kicks and mutes use the same card shape: the summary names the
group, a kick adds its delivery status in the body, and a mute adds the requested
and stored duration there. The cards start closed so a long history stays
compact.

`/checkme` has its own two-pane tree. `checkme_detail:<ban_id>` calls
`on_checkme_detail`, which verifies `ban["target_user_id"] == q.from_user.id`
before rendering `build_ban_detail()` with `checkme_detail_back_btn()`.
`checkme_back:<ban_id>` returns to `build_ban_summary()` with
`checkme_ban_btn()`. Both handlers answer the callback and edit through
`safe_edit_cb()`. A ban lifted while the detail card is open is refused with
`checking.error.ban_inactive` instead of rendering a stale summary. A cache miss
on the back path renders the localized unknown name, never the numeric ID.

## `/tcstats` drill-down tree

```mermaid
flowchart TD
    CMD([/tcstats or /tcs]) --> MAIN[Stats.main overview counts]
    MAIN --> STAFF[stats_admins staff roster]
    MAIN --> USERS[stats_users 0 owner only]
    MAIN --> CHATS[stats_chats 0 staff only]
    MAIN --> BANS[stats_bans 0 staff only]
    USERS --> USERTABLE[table rows with separate last-seen date and time]
    CHATS --> CHATTABLE[table rows with id connector separate date and time]
    BANS --> BANTABLE[table rows with id reason separate date and time]
    BANS --> SEARCH[stats_bans_search]
    SEARCH --> SEARCHTABLE[table rows with full ban details]
    SEARCHTABLE --> BACK[stats_search_back]
    SEARCH --> CANCEL[stats_search_cancel]
    STAFF --> MAINBACK[stats_main]
    USERTABLE --> MAINBACK
    CHATTABLE --> MAINBACK
    BANTABLE --> MAINBACK
```

Every stats pane opens with the same centered header, `Title - Community`, built
by `rich/formats.py::panel_header()` (the shared `page_title()` plus divider).
The overview then renders the Owner row, a
`Staff` section table, and a `Details` section table; a degraded read marks only
the affected values and closes with a footer. The staff roster opens with the
title, a centered staff count, and one compact table per role whose first row is
a centered `Role (n)` header. Each role table shows at most 40 sorted members
(`ROSTER_ROLE_CAP`) plus an overflow notice naming the unshown remainder; the
caption and subtitle still count every member. It ends with Back and Close and
has no duplicate count footer. The roster uses the full `Developer` label, and the user list
labels its activity columns `Last seen date` and `Last seen time`.

Each list is one rich table with a page footer. A row carries the whole record,
so the stats lists have no per-item detail card and no numbered drill-in
buttons. The keyboard keeps only Prev/Next, the Search shortcut on bans, and
Back. A private-chat pane passes `mention_url=False` to `user_ref`, so a known
username is a tappable link and every other name is plain text instead of a
`tg://user` button Telegram would refuse.

| Pane | Callback | Renderer |
|---|---|---|
| Overview | `stats_main` | `menus/stats/overview.py::OverviewViews.main` |
| Staff roster | `stats_admins` | `OverviewViews.staff_roster` (one table per role, sorted names, capped at 40 per role with a more-notice) |
| Cached users | `stats_users:<page>` | `PeopleViews.users_list` (User, ID, Username, Last date, Last time) |
| Connected groups | `stats_chats:<page>` | `ChatViews.chats_list` (Group, ID, Connected by, Date, Time) |
| Active bans | `stats_bans:<page>` | `BanViews.bans_list` (User, ID, Ban ID, Reason, Date, Time) |
| Ban search | `stats_bans_search` | `SearchViews.open_search`, `search_run`, `search_results` (User, ID, Ban ID, Reason, Date, Time) |
| Search back | `stats_search_back` | `SearchViews.search_results` |

`stats_main_btn(show_staff=..., show_users=...)` hides drill-down buttons when
the viewer lacks the rank; the callbacks re-check rank fresh, so a crafted or
stale tap cannot open a gated pane. The Owner sees `Users` first, then the
`Staff Roster` and `User Bans` row, then `Connected Chats`; staff see the roster,
bans, and chats; a non-staff viewer receives only Close.

The ban search accepts a plain message in any chat through a group-5 message
handler (`filters.TEXT & ~ALL_PREFIXES_CMD_FILTER`), so a panel opened in a group
can be answered there. Input from a different chat is ignored. A numeric
query calls `get_active_ban(int(query))`; a name query calls
`users_cache.search_by_name(q, limit=_SEARCH_LIMIT)` and then
`bans_db.active_bans_for_users(uids)`. `_SEARCH_LIMIT` is `30`. The prompt and
the results carry the same `Title - Community` header; results render a summary
line and a rich table with an explicit empty state. The keyboard offers New
Search and Back. Search context is stored in `ctx.user_data` and cleared on
exit.

## Pagination and navigation

```mermaid
sequenceDiagram
    participant Tap as Callback tap
    participant Handler as check.py or stats.py handler
    participant Flow as menus/* view
    participant DB as database helpers
    participant Buttons as buttons/nav.py and buttons/common.py
    Tap->>Handler: prefix:page or prefix:page:idx stable
    Handler->>Flow: View.build page locale
    Flow->>DB: count and page read with skip and limit
    DB-->>Flow: rows and total
    Flow->>Flow: clamp_page total page page_size
    Flow->>DB: batch resolve names and group titles
    DB-->>Flow: lookup maps
    Flow->>Buttons: nav_row and back row
    Buttons-->>Flow: prefix:page-1 and prefix:page+1
    Flow-->>Handler: text markup
    Handler-->>Tap: ack_and_render or safe_edit_cb
```

| View family | Page size | Page callbacks |
|---|---|---|
| `/check` ban, appeal, warn, kick, mute lists | `PAGE_SIZE = 5` in `check_common.py` | `<prefix>:<page - 1>`, `<prefix>:<page + 1>` |
| `/tcstats` users, groups, bans | `PAGE_SIZE = 5` in `menus/stats/common.py` | Same `nav_row` shape |
| `/tcstats` search results | `_SEARCH_LIMIT = 30` hits, no paging row | No item callbacks |

`utils/pagination.py` owns `clamp_page(total, page, page_size)` and
`paginate(items, page, page_size)`. `buttons/nav.py::nav_row(page, total_pages,
cb_prefix, locale)` emits a previous button when `page > 0` and a next button
when `page < total_pages - 1`. `buttons/drills.py::stats_list_nav_btn` combines
that row with the optional Search shortcut and Back; no numbered item callbacks
are emitted. Telegram allows up to 32768 UTF-8 characters, 500 blocks, and 20
table columns per rich message, so five rows of five or six short cells stay
well inside the limit.

Every drill-down ends with a back row: `check_main:<target_id>` for `/check`,
`check_warns:<target_id>` for the warns-in-group list, and `stats_main` or
`stats_search_back` for `/tcstats`.

## Batched database reads

| Helper | Owner | Used by |
|---|---|---|
| `get_mention_data_batch(user_ids)` | `users_cache.py` | Staff roster, user-ban list, and ban search resolve names and usernames in one call. |
| `get_first_names_batch(user_ids)` | `users_cache.py` | Warn, kick, and mute rows resolve actor or target names. |
| `get_user_mention_data(user_id)` | `users_cache.py` | Stats owner line, group detail connected-by line. |
| `get_group_titles(chat_ids)` | `groups_db.py` | Check warn and event lists, stats group rows. |
| `user_bans`, `user_appealable_bans`, `user_ban_count`, `user_appeal_count` | `bans_db/_queries.py` | Check ban and appeal pages. |
| `active_bans_page`, `active_ban_count`, `active_bans_for_users`, `get_active_ban` | `bans_db/_queries.py` | Stats ban pages and search. |
| `user_warn_groups`, `user_total_warns`, `warn_count`, `get_warns` | `warns_db.py` | Check warn panes. |
| `user_kicks`, `user_kick_count`, `user_mutes`, `user_mute_count` | `kicks_db.py`, `mutes_db.py` | Check kick and mute panes. |
| `all_users_page`, `total_users`, `search_by_name` | `users_cache.py` | Stats user pages and search. |
| `active_groups` | `groups_db.py` | Stats group list and detail. |

`Check.profile()` runs its ten reads through `gather_bounded()`. Each paginated
list resolves its total and display name in parallel, then fetches the page
because that needs the clamped page number. `_event_list()` and
`warns_in_group()` gather group titles and actor names in one batch after the
page read, avoiding one lookup per row. A failed count falls back to the fetched
row count so a partial outage still renders the rows that could be read and
marks the total as incomplete.

The shared paging prologue and user resolution live in
`pipelines/check_common.py`; the title helper, reason markup, status markup, and
timestamp projections live in `menus/check/common.py`. The warn, kick, and mute
builders live in `menus/check/events.py`; the profile and ban/appeal builders
live in `menus/check/profile.py` and `menus/check/bans.py`, and
`menus/check/__init__.py` composes the `Check` class from all three mixins.

## Rich rendering

All panels are assembled as localized rich text and delivered through
`reply_rich()`, `safe_edit_cb()`, or `ack_and_render()` from
[Transport](transport.md). The shared renderers are:

| Helper | Responsibility |
|---|---|
| `rich/formats.py::panel_header` | Centered bold `Title - Community` header plus divider, shared by every stats and check pane. |
| `rich/formats.py::centered_text` | Centered borderless line for a staff count, a banned badge, or a group name. |
| `ban_info.build_ban_detail` | Full ban detail card plus proof link, used by `/check` and `/checkme`. Stats ban rows show the key fields inline instead. |
| `ban_info.build_ban_summary` | `/checkme` ban summary card and back navigation. |
| `menus/info.py::about_msg` | About section index rendered from `about.index.*` catalog keys; each of the three section pages uses `about.section.*`. |
| `menus/info.py::render_groups` | Group list as a compact rich table: one Group column in the simple view and Group plus ID in Details. Truncated at `_MAX_RENDER_CHARS = 3800` to keep the menu scannable. |

Dynamic values are wrapped with `Safe()` only after passing through `code()`,
`bold()`, `italic()`, `user_ref()`, `fmt_date()`, or `fmt_time()`. The `t()` call
owns escaping of ordinary placeholders. `Check` and `Stats` view builders return
a `(text, InlineKeyboardMarkup)` pair; handlers never build text themselves.

Staff rows whose cached name is only a numeric fallback are resolved live with
a bounded lookup so the roster stays readable. `buttons/check.py` caps a group
title in a warn button at `_WARN_GROUP_TITLE_MAX = 24` characters, and the
warns-by-group list caps shown groups at 20.

## Access tiers

| Pane | Requirement | Enforcement |
|---|---|---|
| `/checkme`, overview counts | Any user | No authorization decorator; only `THROTTLE_READ` and `log_execution`. |
| `/check` | Moderator or higher | `cmd_check` resolves `guards.staff_access(user_id, min_role="moderator")` and fails closed. |
| `/checkme` detail and back callbacks | The ban must belong to the tapping user | `on_checkme_detail` and `on_checkme_back` compare `ban["target_user_id"]` with `q.from_user.id`. |
| Stats staff panes (`stats_admins`, `stats_chats`, `stats_bans`, search callbacks) | Moderator or higher | `_require_staff_pane` delegates to `_gated_locale`, which gathers the locale and `guards.staff_access(user_id, min_role="moderator")` together. |
| Stats free-text ban search | Moderator or higher | `_require_staff_input` calls the same gate and replies with a plain notice. |
| Stats users pane (`stats_users:<page>`) | Owner only | `_require_owner_list` delegates to `_gated_locale` with `guards.staff_access(user_id, min_role="owner")`. |

`_gated_locale()` treats `guards.StaffAccess.LOOKUP_FAILED` as a retry alert and
fails closed; `guards.StaffAccess.DENIED` gets a staff-only or owner-only alert.
`OverviewViews.main()` computes `show_staff` and `show_users` from the viewer's
fresh role. Buttons are a convenience, not the gate: every `stats_*` callback
re-checks rank before it renders. See [Permissions](permissions.md).

## Edge cases

- A degraded overview marks each failed count and the Owner line as unavailable instead of showing zeros or claiming no Owner is set. The caveat is a real footer block below the tables, and its wording refers to affected values rather than to removed "totals".
- A page beyond the available range is clamped to the last page by `clamp_page`.
- A failed background refresh leaves the cached value visible; it does not
  block the view.
- Search is read-only and never exposes proof media directly, only a link.
- A lookup outage never renders an empty history that would claim zero records.
- A lifted ban on the `/checkme` back path renders the inactive notice instead of the stale summary.

## Validation

```bash
uv run pytest -q -k stats
```

Relevant tests include `tests/rich/stats_roles_cases.py`, `tests/rich/stats_list_headers_cases.py`,
`tests/rich/check_pagination_cases.py`, `tests/rich/check_rich_panel_cases.py`, and
`tests/runtime/pagination_cases.py`.
