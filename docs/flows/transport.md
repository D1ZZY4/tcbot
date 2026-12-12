# Rich message transport

This page documents the rich-only message path: how every user-facing payload
is assembled, sent, edited, answered, and logged, and exactly when an unconvertible
keyboard is dropped instead of being converted to rich buttons. Callback names and
state constants are in [reference/callbacks.md](../reference/callbacks.md).

## Payload shape

`modules/helper/rich/block.py` owns payload assembly; `send_msg.py`, `reply_msg.py`, `edit_msg.py`, and `forward_msg.py` own the send, reply, edit, and forward transports.
`html_message(*blocks, rtl=False, skip_entity_detection=False, media=None)` returns a
dictionary with `html` as the newline-joined non-empty blocks. It adds `is_rtl`,
`skip_entity_detection`, and `media` only when supplied. `media` carries the
`InputRichMessageMedia` objects referenced by `tg://` links in the HTML.
`blocks_message(blocks)` returns `{"blocks": blocks}` for callers that supply
explicit block objects. `text_message(text)` is the entry point for rendered
multiline fragments: it passes the text through `blocks(text, command_table=False)`
and wraps the result with `html_message()`. Transports use it for sends, replies,
edits, and logs, so a notice keeps its paragraphs and lists. Structured markup
that already carries a block tag is returned unchanged by `blocks()`.

`message_with_buttons(message, reply_markup)` converts the markup with
`buttons_from_markup()` and, when rows exist and `message["html"]` is a string,
appends the rows to the HTML with a newline. It returns the payload and drops
any keyboard it cannot express as rich buttons, logging an ERROR. An empty
markup produces no rows and no error for a send, a reply, or an edit. Rich edits
never send a native `reply_markup` beside `rich_message`: Kurigram serializes an
empty `InlineKeyboardMarkup([])` as `ReplyInlineMarkup(rows=[])` and Telegram
rejects that combination with `REPLY_MARKUP_INVALID`, so replacing the content
without button rows is what clears rich buttons on edit. Removing a keyboard
without replacing content is also available as a separate keyboard-only
primitive (`clear_markup`), not a second copy of the message.
The send and edit helpers always embed convertible buttons as rich markup; they
never attach a native keyboard to a rich payload.
Conversion is all-or-nothing for real cells: one unmappable cell, a row longer
than eight buttons, or an overlong callback drops the whole keyboard instead of
embedding any rich button rows. Empty navigation rows from paged keyboards are
dropped losslessly before that decision. Each rich button carries exactly one
action, with callback data limited to 1-64 bytes and copy text to 1-256
characters, matching Kurigram's `RichMessageButton.write()`. An unconvertible
keyboard is not sent at all; this is a deliberate error, never a second
transport or a plain-text fallback.

| Field | Set by | Meaning |
|---|---|---|
| `html` | `html_message`, `message_with_buttons` | Newline-joined rich HTML, including any converted `<tg-button-row>` blocks. |
| `is_rtl` | `html_message(rtl=True)` | Right-to-left layout hint. |
| `skip_entity_detection` | `html_message(skip_entity_detection=True)` | Disable automatic entity detection. |
| `media` | `html_message(..., media=[...])` | Embedded media referenced by `tg://photo|video|document|audio?id=` links. |
| `blocks` | `blocks_message(blocks)` | Explicit block payload; buttons are not embedded into it and a supplied keyboard is dropped with an ERROR. |
| `rich_message` | `send_rich`, `edit_rich` | API key carrying the payload above. |

## Send and reply

```mermaid
flowchart TD
    CALL[send_text or send_log] --> BUILT[text_message payload]
    BUILT --> CONVERT{buttons_from_markup returns rows and html is a string?}
    CONVERT -->|yes| EMBED[Append tg-button-row markup to html]
    CONVERT -->|no| DROP[Drop keyboard and log ERROR]
    EMBED --> API[Client.send_rich_message with InputRichMessage]
    DROP --> API
    API --> MSG[Message returned by send_rich]
    REPLY[reply_rich] --> SEND[msg.reply_rich with InputRichMessage]
    SEND -->|exception| LOG[log.debug or log.warning by log_label]
```

| Helper | Signature summary | Returns |
|---|---|---|
| `send_rich` | `send_rich(bot, chat_id, message, *, reply_markup=None, message_thread_id=None, disable_notification=None, reply_to_message_id=None)` | `Message` |
| `reply_rich` | `reply_rich(msg, text, *, log_label="reply", reply_markup=None, disable_notification=None, media=None)` | `None` |
| `html_message` | `html_message(*blocks, rtl=False, skip_entity_detection=False, media=None)` | payload dictionary; `media` is forwarded to `InputRichMessage` for embedded files |
| `text_message` | `text_message(text)` | payload dictionary built from a rendered fragment converted by `blocks(text, command_table=False)` |
| `blocks_message` | `blocks_message(blocks)` | payload dictionary |

`reply_rich` is the single fire-and-forget reply owner for commands and flows. It
calls `msg.reply_rich()` with a native `InputRichMessage` carrying the HTML, so
Telegram renders the payload and Kurigram only transports it. There is no bot
lookup, no test-double fallback and no capability check. The signature names
only the reply target, the label, an optional rich keyboard, and the
notification flag; a parse mode is not accepted.

## Edits

```mermaid
flowchart TD
    CALL[safe_edit, safe_edit_cb or safe_edit_message] --> RICH[Native edit with rich_message payload]
    RICH --> BAD{Dispatch edit classifier matches a benign refusal?}
    BAD -->|yes| DONE[Return silently or False]
    BAD -->|no| CATCH{catch_all enabled?}
    CATCH -->|no| RAISE[Re-raise]
    CATCH -->|yes| LEVEL[Log at log_level with log_label]
```

| Helper | Signature summary | Notes |
|---|---|---|
| `edit_rich` | `edit_rich(bot, chat_id, message_id, message, *, reply_markup=None, clear_markup=False)` | Calls `bot.edit_message_text(..., rich_message=InputRichMessage(...))` and returns the edited `Message`. `clear_markup` needs no native field; the replacement content carries no button rows, which strips decided buttons. |
| `safe_edit` | `safe_edit(msg, text, *, log_level="warning", log_label=None, catch_all=False, clear_markup=False, reply_markup=_KEEP_MARKUP)` | Edits via `msg.edit_text(rich_message=...)`; buttons live in the replacement content, so a markup-less edit carries no buttons and no native `reply_markup` is ever sent. |
| `safe_edit_cb` | `safe_edit_cb(q, text, *, log_level="warning", log_label=None, catch_all=False, clear_markup=False, reply_markup=_KEEP_MARKUP)` | Edits via `q.edit_message_text(rich_message=...)`; same keyboard rule. |
| `safe_edit_message` | `safe_edit_message(bot, chat_id, message_id, text, *, log_level="warning", log_label=None, catch_all=False, clear_markup=False, reply_markup=_KEEP_MARKUP)` | Edits by id via `bot.edit_message_text(rich_message=...)`; same keyboard rule. |
| `cb_error_edit` | `cb_error_edit(q, text, *, log_label, log_level="warning")` | `safe_edit_cb` with `catch_all=True` and `clear_markup=True`; a refusal always removes the old keyboard. `clear_markup_cb` stays a standalone helper for other call sites. |
| `clear_markup` | `clear_markup(bot, chat_id, message_id)` | Removes the inline keyboard by chat and message id; keeps benign gone-target refusals silent. |
| `clear_markup_cb` | `clear_markup_cb(q)` | Callback-query form of the same keyboard-only edit. |

The three `safe_edit*` helpers convert their text with `text_message()` before
editing, so a multiline prompt keeps its paragraphs and lists. `send_text()` and
`send_log()` do the same for sends and log posts.

`utils/dispatch.py` owns the edit-error classifiers. They normalize Telegram
RPC codes such as `MESSAGE_NOT_MODIFIED` and `MESSAGE_ID_INVALID` as well as the
older spaced prose, so a real no-op edit is treated as success. `_edit_via()`
and `safe_edit_message()` return `True` on success or an unchanged message, and
`False` when the target message is gone so a caller that owns a durable slot can
send a fresh post instead of re-editing a dead id. Unexpected exceptions are
logged and return `False`, or are re-raised when `catch_all` is false. The safe
helpers accept no parse mode and no arbitrary keyword arguments.

## Forward

`forward_rich(msg, chat_id, *, message_thread_id=None)` lives in
`rich/forward_msg.py` and calls `msg.forward(...)`. A forward keeps the original
sender header, so it cannot be rendered as a bot-authored `InputRichMessage`.
It is the single owned forwarding path used by appeal record posting; it
has no parse-mode variant and no alternate text transport. See
[Appeals](appeals.md#atomic-submit-and-review-posting).

## Inline keyboard to rich buttons

`modules/helper/rich/button.py` owns `buttons_from_markup(reply_markup)` and
`button_from_cell(cell)`. `buttons_from_markup` is all-or-nothing: one unmappable
cell makes the whole keyboard drop. `_markup_dict()` accepts a dict directly
or reads `inline_keyboard` from a Kurigram markup object and serializes its cells.

```mermaid
flowchart TD
    MARKUP[reply_markup] --> DICT[_markup_dict]
    DICT --> CELLS{inline_keyboard list present and non-empty?}
    CELLS -->|no| DROP[Drop keyboard and log ERROR]
    CELLS -->|yes| EACH[For each cell: button_from_cell]
    EACH --> TEXT{text is a non-empty string?}
    TEXT -->|no| DROP
    TEXT -->|yes| DATA{callback_data present?}
    DATA -->|yes| SIZE{len data UTF-8 is at most 64 bytes?}
    SIZE -->|no| DROP
    SIZE -->|yes| RICH[tg-button type callback_data]
    DATA -->|no| URL{url present?}
    URL -->|yes| RICHURL[tg-button type url]
    URL -->|no| DROP
    RICH --> ROW[button_row with align left center or right]
    RICHURL --> ROW
    ROW --> HTML[Embed rows in html]
```

Before the button rows, `message_with_buttons()` inserts a divider unless the
HTML already ends with one, so the last content line never sits flush against
the keyboard. That separator is added only when buttons are embedded.

The rich button tags are `<tg-button ...>label</tg-button>` inside
`<tg-button-row align="...">`. `button()` in `rich/button.py` can emit callback,
url, copy-text, Web App, login URL, three switch-inline-query variants, and
disabled buttons for direct rich callers. `button_from_cell()` maps the same
supported Kurigram cell types, including the chosen-chat variant with its query
and four chat-type flags, so normal keyboards ship as rich buttons.

| Condition | Result |
|---|---|
| `callback_data` longer than 64 bytes (`_CALLBACK_MAX_BYTES = 64`) | Whole keyboard is dropped with an ERROR. |
| `web_app`, `login_url`, `switch_inline_query*`, `switch_inline_query_chosen_chat`, `copy_text`, or `disabled` cell | Converted to the matching rich button type. |
| Cell without a non-empty string `text` | `button_from_cell()` returns `None`; whole keyboard is dropped. Telegram refuses a button with no label. |
| Cell with an action that is not one of the mapped types | `button_from_cell()` returns `None`; whole keyboard is dropped. |
| Cell with no action at all | Rendered as a disabled rich button. |
| Unsupported Kurigram style value | Style is dropped to `None`; the button still converts. |
| Payload has `blocks` rather than `html` | `message_with_buttons()` does not embed; no buttons are attached. |
| No markup at all | No buttons in either representation. |

A button is inline rich text, so it can also live inside a table cell:
`table_cell(button(...), raw=True)` keeps the trusted button markup verbatim in
one cell. Block-level `<tg-button-row>` rows stay outside the table, appended
after the content with a divider. Both forms ship in the same
`InputRichMessage`; no separate inline keyboard is needed.

Accepted Kurigram styles are `primary`, `success`, `danger`, and `link`. Friendly
names map as `default` to empty, `blue` to `primary`, `green` to `success`, and
`red` to `danger`. Rows hold up to eight buttons; an unknown alignment is
ignored. Which style each button uses is a semantic decision documented in
[Buttons](../reference/buttons.md).

## Multiline text to rich blocks

Rich HTML collapses plain newline characters, so a catalog string or a view
built with `"\n".join(lines)` must be grouped into real blocks before sending.
`rich/block.py::blocks()` owns that conversion:

| Input lines | Rich output |
|---|---|
| Consecutive `` `/command` `` lines, optionally followed by a second `` `/alias` `` code span | A two-column table whose second header is Alias if any row carries an alias, otherwise Details. Only when `command_table=True`; `text_message()` sets it to `False` so ordinary notices keep these lines as paragraphs. |
| `- ...` or `* ...` | A rich bullet list. |
| `1. ...` | A rich ordered list when the run is consecutive 1..n and no line is indented; otherwise one paragraph per numbered record, keeping its number and its indented fields joined by `<br/>`. |
| Any other line | Its own `<p>` paragraph. Blank lines only flush a list or command group. |
| Already-structured markup | Returned verbatim, so owning renderers keep their tables and lists. |
| A single plain line | Returned verbatim, preserving short notices exactly. |

Help sections use this conversion with `command_table=True`, so the Admin
Commands & Aliases section is a table headed by the module name rather than one
long bullet. Stats and check detail views apply the same helper to their
assembled text. Send, reply, edit, and log transports call `text_message()`,
which sets `command_table=False` so a command-looking line in a notice is not
mistaken for a help table. Telegram refuses rich HTML past 32,768 characters,
so `text_message()` caps the converted fragment at 30,000 characters (leaving
headroom for appended button rows): plain text is halved and reconverted until
it fits, and structured markup is cut at a block boundary. A truncated send
logs a warning with the original length.

Key-value cards use richer structure directly. The ban detail card is a centered
title, an identity table, the reason as a quote credited to the moderator, and a
notes table with the ban id, status, date, and time; cells are marked raw so
mentions and code spans stay live. That keeps identity, reason, and the record
metadata scannable without a run of bullets. The appeal instruction prompt uses
an `h2` heading, a rich checklist for its three required sections, and a
preformatted example block.

## Tables and lists

`rich/table.py::table(headers, rows, ...)` escapes each cell by default. Use
`raw_cells=True` only when every cell is trusted inline markup, or set `raw=True`
on one `table_cell()` to keep just that cell's markup. `table_cell()` carries
`header`, `colspan`, `rowspan`, `align` (`left`/`center`/`right`), `valign`
(`top`/`middle`/`bottom`), and `raw`; spans are emitted only above one and
non-positive spans are rejected. `title` becomes a `<caption>` inside the table,
not an outer heading. A headerless table starts directly with its data rows.
Telegram allows at most 20 columns per table, counting colspans; `table()`
rejects an over-wide grid before it can fail the whole message. Data rows must
also fill the same number of columns as the header, or as the first row for a
headerless table: Telegram lays the grid out as a rectangle, so a short row
would shift every later cell. `table()` raises `ValueError` for a ragged grid at
the call site instead of shipping a broken table. Empty rows are ignored when
the width is checked.

`rich/list.py` owns `bullet_list()`, `ordered_list()`, `ordered_item()`,
`checklist()`, and `details(summary, body, open=False)`. Ordered markers are
limited to `a`, `A`, `i`, `I`, and `1`; unsupported markers are dropped.
`checklist()` takes `(label, checked)` pairs and is display-only, not an
interactive control. List items are trusted markup: escape user text first and
use inline formatting only, never a nested block. Whitespace-only items are
skipped.

The verbatim rule of `blocks()` is fragment-wide: one structured tag such as a
`<hr/>` divider returns the whole string untouched, so assemble real `<p>` and
list blocks instead when a fragment already contains a divider. Structured
lists with attributes and bare media are recognized as blocks too.

## Callback answers

| Helper | Behavior |
|---|---|
| `answer_ack(q)` | `q.answer()` with no text; ordinary failures are logged, cancellation propagates. |
| `answer_alert(q, text)` | `q.answer(text, show_alert=True)`; ordinary failures are logged, cancellation propagates. |
| `answer_and_edit(q, text, **kwargs)` | `q.answer()` and `safe_edit_cb()` in one `asyncio.gather(..., return_exceptions=True)`. |
| `ack_and_render(q, data_coro)` | `q.answer()` parallel to a data coroutine returning `(text, markup)`, then `safe_edit_cb()`. |
| `cb_error_edit(q, text, *, log_label, ...)` | Catch-all replacement of the message with a notice; the existing keyboard is always cleared. |
| `clear_markup_cb(q)` | `q.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup([]))` to remove the keyboard. |

Callback answers are plain text and have no rich equivalent. Handlers call
`await q.answer()` before visible work; the shared answer helpers are used where
the call site needs either a silent ack or an alert. `callback_args`,
`callback_args_optional`, and `callback_numbers` in `rich/edit_msg.py` split `q.data`
on `:` and return `None` on malformed payloads.

## Parse mode

No parse mode is selected or accepted anywhere in the application. Every text
send, reply, and edit carries an `InputRichMessage`; the only remaining direct
Kurigram calls are keyboard-only edits (`clear_markup`, `clear_markup_cb`),
which send no text and select no mode. Passing `parse_mode=` to a transport
helper raises `TypeError` instead of being silently ignored.
The decided-appeal card closure uses `edit_rich` with `clear_markup=True` and no
native `reply_markup` beside `rich_message`, as traced in
[Appeals](appeals.md#durable-card-edits).
There is no application-level default parse-mode setting in `__main__.py`.

User-facing wording comes from `t()` in `utils/i18n.py`, which owns the `Safe`
marker, the catalog, and locale resolution only. Markup helpers are imported
directly from their owners: `esc` from `utils/text.py`; `bold`, `italic`,
`underline`, `strike` from `rich/style.py`; `code`, `pre` from `rich/formats.py`; `link`
from `rich/link.py`; and user mentions as `mention_button` from
`rich/button.py`. Catalogs use
one style convention: `` `code` `` for commands and IDs, `*bold*` for field
labels, and `~italic~` for short secondary qualifiers. Stats and check panels
open with `page_title(title, community=...)`, a centered bold
`Title - Community` line built by `rich/formats.py`; help pages keep
`heading()`. A divider separates content from any keyboard.
Rich HTML escaping for button labels and attributes is `esc()` in
`utils/text.py`, backed by `html.escape`. The richer formatting primitives live in `rich/formats.py`
(`heading`, `centered_text`, `page_title`, `paragraph`, `quote` with an optional author, `pull_quote`,
`highlight` with an optional author, `code`, `pre`, `footnote`,
`footnote_ref`, `divider`, `footer`, `anchor`, `math`, `math_block`,
`time_tag`, `emoji`), `rich/style.py` (`bold`, `italic`, `underline`, `strike`,
`spoiler`, `subscript`, `superscript`), `rich/link.py` (`link`), `rich/list.py`
(`bullet_list`, `ordered_list` with `start`/`marker`/`reversed_order` and
per-item `ordered_item` labels, `checklist`, `details`), `rich/table.py`
(`table`), and `rich/media.py` (`photo`, `video`, `document`, `slideshow`,
`collage`).
`rich/block.py` owns `html_message`, `blocks_message`, `text_message`,
`blocks()`, which converts a rendered multiline fragment into rich block
markup, and the payload helpers the transports share: `markup_has_buttons`,
`message_with_buttons`, and `input_rich`. Rich messages carry their own markup, so sends and edits must use the
rich helpers; a direct Kurigram send leaves the HTML tags visible to users.

## Audit logs and deep links

`modules/helper/logs/common.py` owns `LogBuilder`, a fluent builder with
`detail_field`, `field`, `code_field`, `mention_field`, `link_field`, `raw`,
`block`, `section`, `date`, and `build`. Field entries render as compact two-column
rich tables; `raw` keeps free-form prose and `section` inserts a divider between
tables. `send_log(bot, text, *, reply_markup=None)` in `rich/edit_msg.py` always posts to
`cfg.logs` (chat and thread) through `send_rich`. Error reports take the separate
`cfg.logs_errors` path and do not use `LogBuilder`.

| Builder group | Names |
|---|---|
| Ban and proof | `ban_log`, `ban_update_log`, `proof_caption_new`, `proof_caption_update`, `unban_log` |
| Kick, mute, warn | `kick_log`, `mute_log`, `unmute_log`, `warn_log`, `unwarn_log`, `resetwarns_log` |
| Appeals | `appeal_received_log`, `appeal_submitted_log`, `appeal_approved_edit`, `appeal_rejected_edit`, `appeal_unban_log` |
| Roles | `promoted`, `demoted`, `promote_request_log`, `promote_approved_log`, `promote_rejected_log` |
| Groups | `group_connected_log`, `group_connection_rejected_log`, `group_disconnected_log`, `group_bot_removed_log` |

`modules/helper/rich/link.py` owns every link builder:

| Function | Output |
|---|---|
| `chat_id_to_link_id(chat_id)` | Strip the `-100` supergroup prefix for a `t.me/c/` URL. |
| `message_link(chat_id, message_id, thread_id=None)` | `https://t.me/c/<id>/<message_id>` plus `?thread=<id>` when provided. |
| `appeal_deep_link(bot_username, ban_id)` | `https://t.me/<username>?start=appeal_<ban_id>`, or empty when the username is unknown. |
| `resolve(bot, chat_id)` | Public username or invite link, cached for 300 s (3600 s for an exported primary invite link), with a private 10 s budget (`rich/link.py` `_LOOKUP_TIMEOUT_S`, deliberately wider than the 3 s hot-path budget). |
| `display(bot, chat_id)` | `resolve()` result, falling back to the numeric chat id. |
| `forget(chat_id)`, `clear()` | Drop one cached link or every cached link. |

A URL button is dropped when its link is empty: `additional_menu_btn()`,
`group_start_btn()`, `checkme_ban_btn()`, `appeal_button_btn()`, and
`join_ban_btn()` all omit that button rather than send a dead link.

## Error reports

`errors/report.py` builds a rich payload with `build_error_report_payload()`
using `rich.formats.heading`, `rich.list.details`, `rich.list.bullet_list`,
`rich.formats.code`, and `rich.formats.pre`. Every dynamic value passes through
`_scrub_secrets()` before placement in the HTML. `_ship_throttled()` sends to
the configured error destination with `send_rich`, capped at 20 reports per 60
seconds and rolling the suppressed count into one summary.
`send_to_owner()` sends the same rich payload to the owner DM through
`send_rich`. Sentry is opt-in through `SENTRY_DSN` and uses the same redaction
hook.

## Transport tuning

`utils/transport.py` owns the application-level deadlines
`TELEGRAM_LOOKUP_TIMEOUT = 3.0`, `TELEGRAM_STARTUP_LOOKUP_TIMEOUT = 30.0`, and
`TELEGRAM_ACTION_TIMEOUT = 20.0`. Every rich
send, reply, edit, forward, keyboard clear, and callback acknowledgement is
wrapped in `TELEGRAM_ACTION_TIMEOUT`, so a stalled call cannot sit through the
client's internal retry budget. `TELEGRAM_LOOKUP_TIMEOUT` bounds a hot-path
lookup; `TELEGRAM_STARTUP_LOOKUP_TIMEOUT` bounds the primary-group readiness
check, whose `get_chat` also resolves and stores the peer through PostgreSQL.
The Kurigram client owns its HTTP timeouts and connection pool. The notification
worker's card edits rely on the edit transport's own per-attempt deadline
instead of an additional outer timeout.
