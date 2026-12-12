# Buttons

This page is the reference for every inline keyboard builder in TCF Bot.
Keyboard builders live in `tcbot/modules/helper/buttons/`; the rich button
primitives they feed (`button`, `mention_button`, `button_row`) live in
`rich/button.py`. Most builders are re-exported by the package `__init__.py`,
so existing dotted imports keep working; builders in `common.py` are reached
through their own submodule. Exact
callback payloads and `WAITING_*` states are in [callbacks.md](callbacks.md);
how the messages that carry these keyboards are rendered is in
[Transport](../flows/transport.md).

## Rendering contract

A button is built as a Kurigram `InlineKeyboardButton` and converted to a rich
`<tg-button>` by `rich/button.py`. A rich button carries exactly one action:

| Keyword | Action type | Notes |
|---|---|---|
| `data` | `callback_data` | 1-64 UTF-8 bytes. |
| `url` | `url` | Public HTTPS link. |
| `copy` | `copy_text` | 1-256 characters, copied on tap. |
| `web_app` | `web_app` | Private chats only. |
| `login_url` | `login_url` | Optional forward text and write access. |
| `switch_inline_query` | `switch_inline_query` | Opens inline mode. |
| `switch_inline_query_current_chat` | `switch_inline_query_current_chat` | Current-chat variant. |
| `switch_inline_query_chosen_chat` | `switch_inline_query_chosen_chat` | With optional chat-type flags. |
| `disabled` | `disabled` | Inert button. |

Convenience wrappers in `rich/button.py` (`url_button`, `copy_button`,
`web_app_button`, `login_button`, `switch_button`, `switch_current_button`,
`switch_chosen_button`, `disabled_button`) are thin
aliases over `button()`. `mention_button()` is the exception: it emits a rich
button whenever Telegram can address the user, using a
`https://t.me/{username}` URL when a shape-valid username is known and the
`tg://user?id=` mention URL otherwise. A private-chat caller that would have
that mention refused passes `mention_url=False`, so only a known username
becomes a button and every other id renders as its label. A refused profile
mention degrades to its label once at the transport, never to a second native
keyboard. A degraded mention inside a rich button row leaves the row with its
remaining buttons and moves the label outside the row; a row with no button
left becomes plain text, so no text remains inside a button row.

Style names map to API values: `default` to none, `blue` to `primary`, `green`
to `success`, `red` to `danger`, and `link` to `link`. The `link` style is valid
only for callback buttons; direct `button()` calls reject it for other actions
and keyboard conversion drops it. Names are case-insensitive. Rows hold at
most eight buttons and come from `button_row()`/`button_rows()`; an unknown
alignment is dropped. In keyboard conversion an unknown style is dropped too,
but a direct `button()` caller should pass only the names above. A single-button
row is the supported way to give a button a whole row.

`button_row(buttons, *, align=None)` renders one row and raises `ValueError`
outside the 1-8 range. `button_rows(rows, *, align=None)` renders several rows
with the same alignment and drops empty rows.

### Color semantics

| Color | Style | Used for |
|---|---|---|
| Blue | `PRIMARY` | Default for actions, detail opens, navigation, and links. |
| Green | `SUCCESS` | Positive commits and navigation: Approve, Agree, proof Done, Back, Prev, Next, and the selected locale. |
| Red | `DANGER` | Destructive or rejecting actions and every Cancel: Reject, Demote Confirm, Discard, Close, destructive confirmations. |
| None | default | No remaining primary action; plain informational cells stay uncolored. |

Older clients ignore the style field, so color is purely additive.

### Rich-only keyboard conversion

`buttons_from_markup(reply_markup)` is all-or-nothing for real cells: one cell
that cannot map drops the whole keyboard and logs an ERROR. Empty navigation
rows from single-page keyboards are dropped losslessly, so they do not trigger
the error. Every supported cell action has a rich equivalent, so a cell fails to
map only when its `callback_data` exceeds 64 bytes, its text is not a non-empty
string, it carries a native-only action (profile, payment, game), or its copy text exceeds
the documented limit. A cell with no action is rendered as a disabled rich
button. Payloads using `blocks` instead of `html` are not embedded. No native
keyboard is ever sent alongside a rich message. Clearing an old keyboard is a
separate keyboard-only primitive because Telegram has no rich clear; it carries
no message content. There is no parse-mode send path.

`table_cell(button("Go", data="go"), raw=True)` places an inline rich button
inside a table cell. A raw cell is the explicit opt-in that keeps trusted button
markup verbatim while every other cell stays escaped.

### Symbol vocabulary

Labels use text arrows and marks, not pictograph emoji. The arrow leads for
backward actions and trails for forward ones; the symbol set is shared across
both catalogs so the same action looks the same in every locale.

| Symbol | Meaning | Buttons |
|---|---|---|
| `⤎` | go back | Back |
| `↤` / `↦` | previous / next, continue | Prev; Next, Continue, Connect |
| `↧` / `↥` | expand / collapse | Details, Simple |
| `🗸` / `🗶` | confirm / refuse | Done, Confirm, Approve; Cancel, Reject, Close |
| `↷` | defer | Skip |
| `🗩` | respond to a decision | Appeal, Submit Appeal, View Appeal |
| `↝` / `🖈` | open elsewhere / pinned evidence | View Log, Open in PM, Logs Channel; View Proof, Proof, Proof id |
| `⤎` + `🗶` | leave a panel | Back (green) and Close (red) on read-only menus, including help sections |
| `☶` | additional | Additional |
| `🕬` / `🗪` / `🗫` | announcement / discussion / appeals channel | Main Channel, Discussion Group, Appeals Channel |
| `⌕` | search | Search, New Search |
| `ⓘ` / `◈` | information | Help, Privacy Policy; About, Privacy |
| `⌘` | locale | Language |

Read-only menus (stats main, help index and section, privacy index) carry a
Close button. `start.py::on_close` always answers the callback, then deletes the
panel message only in a private chat; a group tap is acknowledged and ignored,
because any member could tap it and the panel carries no opener record to check
against. Interactive moderation flows never carry Close, because closing the
prompt would discard an in-flight action. Help section
titles join the module name and section label with `➛` in the catalog, then the
renderer centers them. Help section command tables omit the column header row;
other command tables keep the Alias header whenever an alias marker is present,
and the marker's parentheses are stripped from the cell.

### Label ownership

Shared button labels live in `i18n/<locale>/button.toml`, and each label is
defined once. A domain panel may keep its own labels in that domain's catalog
(`stats.toml` `[button]`, `checking.toml` `[profile.button]`).
Locale-dependent builders take an explicit `locale` argument. Role names in the
promotion picker are canonical English identifiers from `ROLE_LABEL`, not
translated prose. `help_topics_menu_btn` and `help_topics_btn` take a `locale`
for their Back and Close controls; their topic names are stable module
identifiers. Builders never hardcode user-facing labels. Builders in `common.py`
are reached through their submodule rather than the package root.

## Shared helpers (`common.py`, `nav.py`)

| Builder | Emits | Style | Purpose |
|---|---|---|---|
| `back_button`, `back_row(callback_data, locale)` | `back_to_start`, `check_main:*`, `stats_main`, or a module-specific target | green | Single owner of the Back button. |
| `back_markup`, `with_back_row` | same | green | Wrap a Back row alone or append it to other rows. |
| `back_close_row(callback_data, locale)` | same callback plus `close_msg` | green + red | Shared Back and Close row for read-only panels. |
| `close_btn(locale)` | `close_msg` | red | Dismiss a read-only panel by deleting its message (private chats only; see above). |
| `_build_topic_rows` | caller-supplied callbacks | caller-supplied | Pair items into two-column rows. |
| `nav_row(page, total_pages, cb_prefix, locale)` | `<prefix>:<page-1>`, `<prefix>:<page+1>` | green | Prev/Next row for paged views. |

## Moderation (`ban.py`, `flows.py`)

| Builder | Emits | Style |
|---|---|---|
| `ban_log_btn` | Proof and appeal URLs, one per row, plus an optional previous-proof URL row | blue |
| `ban_update_confirm_btn` | View Log / View Proof URLs (blue), `ban_cancel` (red), `ban_continue` (blue) | mixed |
| `appeal_button_btn` | Appeal deep link URL | blue |
| `action_proof_btn` | Proof URL | blue |
| `join_ban_btn` | View Log / View Proof URLs (blue), appeal URL (blue) on its own row | blue |
| `detail_btn` | Proof / appeal URLs plus a Back callback | blue + green |
| `reason_step_btn(action, *, skip_allowed)` | `<action>_skip_reason` (blue), `<action>_cancel` (red) | mixed |
| `proof_step_btn(action, *, skip_allowed)` | `<action>_skip_proof` (blue), `<action>_done_proof` (green), `<action>_cancel` (red) | mixed |
| `connect_join_btn` | `tc_join` (blue), `tc_cancel` (red) | mixed |
| `connect_verify_btn(step, …, total_steps)` | `tc_verify_<step>` navigation (green), `tc_join` on the last page (blue), `tc_cancel` on its own row (red) | mixed |

Ban proof is mandatory, so the ban flow uses `skip_allowed=False` and emits no
Skip button. Kick, mute, and warn allow Skip. Done and Skip claim the
`{action}_executing` flag synchronously before their first await.

## Roles (`admin.py`)

| Builder | Emits | Style |
|---|---|---|
| `promote_role_btn(target_id, roles, executor_id)` | `promo_role:<role>:<target>:<executor>` and `promo_role_cancel:...` | role buttons blue, Cancel red |
| `role_change_btn(target, roles, current, executor_id)` | `role_change:<role>:<target>:<executor>` and `role_change_cancel:...` | role buttons blue, Cancel red |
| `demote_confirm_btn(target_id, executor_id)` | `demote_confirm:<target>:<executor>` (red), `demote_cancel:...` (red) | red |
| `promo_decision_btn(request_id)` | `promo_approve:<id>` (green), `promo_reject:<id>` (red) | mixed |

The executor segment is required: it lets a handler refuse a different
tapper, and legacy shapes without it are refused as expired because no
current builder emits them.

## Appeals (`appeal.py`)

| Builder | Emits | Style |
|---|---|---|
| `appeal_cancel_btn` | `cancel_appeal` | red |
| `appeal_review_btn(ban_id, review_message_id)` | `appeal_approve_<ban>_<review>` (green), `appeal_reject_<ban>_<review>` (red) | mixed |

The review id rides in the payload so an older card cannot decide a newer
appeal; a legacy payload without the suffix falls back to the tapped message id.

## Check and statistics (`check.py`, `stats.py`, `drills.py`)

| Builder | Emits | Style |
|---|---|---|
| `check_profile_btn` | Bans, Appeals, Warnings, Kicks, Mutes drill-downs | blue |
| `check_warn_groups_btn` | `check_warn_chat:<target>:<chat>:0` | blue |
| `checkme_ban_btn` | Details, Proof URL, Appeal URL | blue |
| `checkme_detail_back_btn` | Proof URL, Back | blue + green |
| `stats_main_btn(*, show_users, show_staff)` | Users first (blue, Owner only), then Roster and Bans, then Chats (blue, staff only), then Close (red) | mixed |
| `stats_search_row` | `stats_bans_search` | blue |
| `stats_search_panel_btn` | `stats_search_cancel` | red |
| `paged_drill_btn` | Numbered detail grid plus Prev/Next, used by the `/check` ban and appeal histories | mixed |
| `stats_list_nav_btn` | `nav_row` (Prev/Next), optional Search row, Back (green); no numbered buttons | mixed |
| `stats_search_results_nav_btn` | New Search (blue), Back (green) | mixed |

`stats_list_nav_btn` and `stats_search_results_nav_btn` are the live table
navigation builders. `paged_drill_btn` remains the numbered detail grid for
the `/check` ban and appeal histories, while `check_warn_groups_btn` owns the
warning-group buttons.

## Menus, help, and language (`menus.py`, `topics.py`, `language.py`)

| Builder | Emits | Style |
|---|---|---|
| `main_menu_btn` | About, Help, Additional, Privacy, Language | blue |
| `group_start_btn` | Open PM URL, `help_menu_group` | blue |
| `open_pm_btn(bot_username, start, locale)` | Shared Open in PM button; the caller chooses the deep-link target | blue |
| `additional_menu_btn` | Main Channel URL alone, then Discussion Group and Appeals URLs, then Logs URL, then Back | blue + green |
| `back_to_start_btn` | `back_to_start` | green |
| `groups_menu_btn` | Detailed/Simple toggle | blue |
| `help_topics_menu_btn`, `help_topics_btn`, `module_help_btn` | `helpc_*`, `helps_<module>:<index>` | blue |
| `back_to_module_btn(callback, locale, close=False)` | module callback plus `close_msg` when the help section opts in | green + red |
| `privacy_btn`, `privacy_policy_sections_btn` | `privacy_policy_menu`, `privacy_section_<n>`, Back and Close | blue + green + red |
| `about_sections_btn`, `back_to_about_btn` | `about_section_<n>` and the About index | blue + green |
| `back_to_help_btn`, `back_to_help_cmd_btn`, `back_to_privacy_policy_btn` | Help and privacy return rows | green |
| `stats_back_btn`, `stats_back_close_btn`, `check_back_markup`, `check_back_row`, `check_paged_markup`, `check_warns_back_row` | Stats and check return rows; the Close variant adds `close_msg` | green + red |
| `language_list_btn(scope, items, selected)` | `lang:set:<scope>:<code>` | blue, selected green |

A URL button is dropped when its resolved link is empty, so no dead button is
sent. The selected locale gets a green style and a checkmark text prefix.

## Parsing and freshness

`callback_is_current()` compares `query.message.chat.id` and
`query.message.message_id` with the values recorded at flow entry and fails
closed when no integer identity was recorded. Stale taps are answered and
discarded. The freshness keys per call site and the payload parsers are listed
in [callbacks.md](callbacks.md#parsing-and-freshness).

Privileged callbacks re-authorize at tap time: role prompts carry the opener as
an executor segment, and stats and moderation panes re-check rank. See
[Permissions](../flows/permissions.md).

## Validation

```bash
uv run pytest tests/ -q -k keyboard
```

Relevant tests include `tests/rich/keyboards_cases.py`, `tests/rich/drill_kb_cases.py`,
`tests/rich/keyboard_locale_contract_cases.py`, `tests/rich/rich_modules_cases.py`, and
`tests/authz/callback_freshness_cases.py`.
