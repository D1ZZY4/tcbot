# Telegram API surface

This page records the Telegram stack this checkout actually runs and the
authorization boundaries that follow from it. It is engineering reference
material, not a claim that MTProto grants privileges.

## Installed distribution

- Declared dependency: `kurigram[fast]>=2.2.28,<3` in `pyproject.toml`.
- Locked and installed version: Kurigram **2.2.28** (wheel
  `kurigram-2.2.28-py3-none-any.whl` in `uv.lock`).
- Runtime import: `pyrogram`, resolved from the project's UV-managed
  `.venv/lib/python3.14/site-packages/pyrogram/`. There is no importable
  `kurigram` module and no separate `pyrogram` distribution.
- Generated TL layer: **234**. The session announces it once at connection setup
  by wrapping the initial `InitConnection` in `InvokeWithLayer(layer=234)`;
  ordinary requests are sent directly by `Session.invoke()`.
- The only client is built in `tcbot/database/mtproto.py` with `bot_token`,
  `api_id`, `api_hash` and a PostgreSQL-backed storage engine. There is no
  user-account login and no HTTP Bot API client in the application.

### Evidence and verification limits

- Installed package inventory: 4,448 Python files under
  `.venv/lib/python3.14/site-packages/pyrogram/`. The relevant moderation call
  chain was read completely: `methods/advanced/invoke.py`,
  `methods/advanced/resolve_peer.py`, `methods/chats/ban_chat_member.py`,
  `unban_chat_member.py`, `restrict_chat_member.py`, `raw/functions/channels/edit_banned.py`,
  `raw/types/chat_banned_rights.py`, `session/session.py`, `errors/rpc_error.py`,
  `methods/auth/sign_in_bot.py`, and the bot-token branch of `client.py`.
  The generated raw tree was counted but not read line by line.
- Context7 resolved `/kurigram-org/kurigram` (Kurigram, Medium reputation) and
  served v2.2.27 because v2.2.28 was not indexed. Queries covered raw
  `Client.invoke` and bot authorization. Context7 resolved
  `/websites/core_telegram_bots_api`; its `banChatMember`, `restrictChatMember`,
  `getChatMember`, and `ChatPermissions` results were changelog fragments, so
  the method pages under `core.telegram.org/bots/api/methods/` were read instead.
- Official pages read: `core.telegram.org/api/bots`,
  `core.telegram.org/method/channels.editBanned`,
  `core.telegram.org/api/rights`, and the Bot API method pages for
  `banChatMember`, `unbanChatMember`, `restrictChatMember`, and `getChatMember`.
- The Kurigram documentation site `docs.kurigram.icu` returned a transport
  error for the MTProto-versus-Bot-API page, so that page is not cited as read.
  The installed source and the official Telegram pages were the deciding
  evidence.

## Layers that stay separate

1. **Transport.** MTProto is Telegram's protocol. Speaking it does not grant
   rights that Telegram withholds from the authenticated identity.
2. **API surface.** Kurigram exposes generated raw TL functions beyond the
   documented HTTP Bot API subset. The bot uses one raw call directly:
   `contacts.ResolveUsername` in `tcbot/database/mtproto.py` through
   `Client.invoke`. Member restrictions use Kurigram's high-level wrappers
   after one peer preflight; there is no raw `channels.editBanned` shortcut.
3. **Identity.** A bot-token session remains a bot. `auth.importBotAuthorization`
   does not turn it into a user account. The stored session is verified at
   startup against the numeric id encoded in `BOT_TOKEN` and the `is_bot` flag;
   a user session or another bot's session under the same `MTPROTO_SESSION`
   namespace refuses boot instead of running as that identity.
4. **Chat authorization.** Telegram still checks membership, the exact
   administrator right, target state, and account-level flood or privacy rules.
   A raw call cannot supply a missing `ban_users`, `delete_messages`, or
   `invite_users` right. The installed 2.2.28 source routes a basic-group ban to
   `messages.DeleteChatUser` and every mute, unmute, and unban to
   `channels.EditBanned`, so federation per-user moderation is only available
   in a supergroup or channel; the bot refuses to connect a basic group.
5. **Participant rights are one object.** `channels.EditBanned` replaces the
   participant's complete `ChatBannedRights`. A federation mute can therefore
   clear a ban, an unmute can clear a ban, and an unban can clear a mute. The
   application treats a ban as the stronger decision: it refuses a mute while a
   ban is active and refuses to lift a mute while a ban is active. A mute expiry
   also cannot revoke an active ban. A zero access hash is rejected as a final
   peer in the target preflight.

## Method capability matrix

| Operation | Wrapper used here | Raw TL method | Identity | Telegram-side checks |
|---|---|---|---|---|
| Ban in supergroup/channel | `telegram_actions.ban_member` | `channels.editBanned` with a fully resolved target peer | users and bots | `CHAT_ADMIN_REQUIRED`, `PEER_ID_INVALID`, `USER_ADMIN_INVALID`, `INPUT_USER_DEACTIVATED`, `BANNED_RIGHTS_INVALID`, plus universal `FLOOD_WAIT_X` |
| Ban in basic group | wrapper exists (`messages.deleteChatUser`) but is **not used** | `messages.DeleteChatUser` | users and bots | `CHAT_ADMIN_REQUIRED`, `CHAT_ID_INVALID`. A basic-group "ban" only removes the member and cannot prevent a rejoin, so the bot refuses to connect a basic group. |
| Unban / kick rejoin | `telegram_actions.unban_member` | `channels.editBanned` with empty banned rights | users and bots | same `editBanned` family; the wrapper exposes no `only_if_banned` parameter, while the HTTP Bot API method does. A basic group is refused because `EditBanned` needs a channel peer. |
| Mute / unmute | `telegram_actions.mute_member` / `unmute_member` | `channels.editBanned` with `ChatBannedRights` | users and bots | same `editBanned` family; finite durations must be at least 30 seconds. Per-user restrictions are not available in a basic group, which is why it is refused. |
| Promote Telegram admin | `Client.promote_chat_member` exists but is **not called** | `channels.editAdmin` | users and bots | `BOT_CHANNELS_NA`, `BOT_GROUPS_BLOCKED`, `ADMIN_RANK_INVALID`, rights errors |
| Read one member | `Client.get_chat_member` | `channels.getParticipant` / `messages.getFullChat` | users and bots | `USER_NOT_PARTICIPANT`, `CHAT_ADMIN_REQUIRED` |
| Resolve username | `Client.invoke` | `contacts.ResolveUsername` | users and bots | read-only lookup; no chat admin right involved |
| Rich send / edit | `Client.send_rich_message`, `edit_message_text`, and the bound `Message.edit_text` / `CallbackQuery.edit_message_text` | `messages.SendMessage` / `messages.EditMessage` with rich-message types | users and bots | chat write rights and rich-markup validity |
| Callback toast | `CallbackQuery.answer` | `messages.SetBotCallbackAnswer` through `Client.answer_callback_query` | bots | only a live callback may be answered; the TL type carries a string, not a rich payload |
| Keyboard clear | `edit_message_reply_markup` with empty markup | `messages.EditMessage` with `ReplyInlineMarkup(rows=[])` | bots | the only native primitive used; carries no message content |
| Delete messages | `Client.delete_messages` | `channels.DeleteMessages` for a supergroup or channel peer, `messages.DeleteMessages` otherwise | users and bots | own messages always; another member's message needs the delete right; bots may delete only messages under 48 hours old |
| Forward a panel | `Message.forward` | `messages.ForwardMessages` | users and bots | protected-content and privacy rules still apply |
| Resolve chat or user | `Client.get_chat` (default `force_full=True`; the startup readiness check asks for the lightweight chat payload), `Client.get_users` | `channels.GetFullChannel` / `users.GetFullUser` / `messages.GetFullChat`, and `users.GetUsers` | users and bots | read-only lookups bounded by the transport timeout |
| Enumerate members | `Client.get_chat_members` | `channels.GetParticipants` / `messages.GetFullChat` | users and bots | `CHAT_ADMIN_REQUIRED` for `channels.GetParticipants` in a supergroup or channel |
| Leave a group | `Client.leave_chat` | `channels.LeaveChannel` / `messages.DeleteChatUser(InputUserSelf)` | users and bots | membership rules still apply |
| Decline a join request | `Client.decline_chat_join_request` | `messages.HideChatJoinRequest(approved=False)` | users and bots | requires the `can_invite_users` administrator right |
| Export an invite link | `Client.export_chat_invite_link` | `messages.ExportChatInvite` | users and bots | requires administrator rights; exporting the primary link revokes the previous one |
| Bound rich reply | `Message.reply_rich` | `messages.SendMessage` with a rich message | users and bots | same chat-write checks as a rich send |

The error column lists a representative subset of the errors Telegram documents
for each raw method, not a complete table. The installed generated TL functions
carry no per-method error lists, so the names are cross-checked against the
official method pages and mapped by Kurigram's global `RPCError` table. General
Telegram RPC errors such as `RIGHT_FORBIDDEN` and `USER_NOT_PARTICIPANT` are not
specific to `channels.editBanned`. The Identity column names the eligibility of
the wrapper used here; where a wrapper is narrower than its raw method, the row
names the wrapper. The public method pages lag installed layer 234 for the
rich-message fields, so the installed generated TL is the deciding evidence for
those rows.

`channels.editBanned` accepts one complete `ChatBannedRights` object. Ban,
unban, mute, and unmute are therefore not independent Telegram states even
though they are separate rows in this matrix. A finite mute must retain a
35-second safety margin on top of Telegram's 30-second cliff; a shorter value
is treated by the server as permanent. The primary group must be a supergroup
or forum: a basic group has no per-user mute state and a channel has no member
list.

Federation roles in `users_roles` are database roles. Demotion before
enforcement removes a federation role; it does not call `channels.editAdmin` and
does not change Telegram administrator rights.

## Documentation record

Retrieved on 2026-11-28 when the installed floor was 2.2.27; re-checked on
2026-11-29 at 2.2.28 below:

- Official Telegram Bot API and rich-message pages on `core.telegram.org`,
  including `channels.editBanned`, `channels.editAdmin`,
  `messages.deleteChatUser`, `editMessageReplyMarkup`, rights, and rich HTML.
- Official Kurigram repository and README, version-matched to 2.2.27.
- Context7 library `/kurigram-org/kurigram`, version 2.2.27. Version-pinned
  queries about rich-button constraints and keyboard clearing returned no
  method-level documentation; unpinned queries returned generic signature
  snippets. Those gaps were filled from the installed source and official
  Telegram documentation instead of inferred from Context7.
- The generated source tree under `.venv/lib/python3.14/site-packages/pyrogram/`
  was read for `send_rich_message`, `InputRichMessage`,
  `InputRichBlockButtons`, `RichMessageButton`, session error conversion, and
  `edit_message_reply_markup`.

Re-checked on 2026-11-29 after the dependency refresh: the generated raw
layer is 234; `resolve_peer()` raises a local `PeerIdInvalid` for a numeric
user id it cannot resolve, and `RPCError.__init__` builds local and server
messages from the same template (wire errors add a `caused by` suffix), so
`exc.raw` is the robust discriminator. Context7 has
no indexed 2.2.28 documentation and served the current branch instead; those
answers were cross-checked against the installed 2.2.28 source and the
official `channels.editBanned` and peer-database pages. Telegram documents a
zero access hash for bots as a lookup hint when only a min or no hash is
cached, but production showed that using it as the final peer in
`channels.editBanned` is refused with `PEER_ID_INVALID` in every group. The
raw route was removed. The worker now resolves the target once before fan-out
and cancels the run when it is unaddressable; Telegram's administrator,
target-state and flood enforcement still applies to every wrapper call. No live
RPC was sent while producing this record; the server behavior is taken from
the reported production outcomes.

Re-checked on 2026-11-30: `CallbackQuery.answer` resolves to
`Client.answer_callback_query`, which builds `messages.SetBotCallbackAnswer`
over MTProto; it is not an HTTP Bot API call. The same check confirmed the
installed 2.2.28 source for the added member-enumeration, delete, forward,
and lookup rows above.

Re-checked on 2026-11-30 against the installed 2.2.28 source: the delete row
names both raw methods because `Client.delete_messages` selects
`channels.DeleteMessages` for a channel peer; the lookup row reflects the
default `force_full=True` used by every call site except the startup
readiness check, which passes `force_full=False`; the leave, join-request,
invite-link and bound-reply rows were added; and the error column is explicitly
sourced from Telegram's method documentation rather than from generated TL
docstrings. The installed wrapper for `edit_message_reply_markup` and
`answer_callback_query` is bot-only, matching the matrix. No method eligibility
in this table implies that Telegram grants a chat right the acting bot was not
given.

Re-checked on 2026-12-02: Context7 still has no indexed 2.2.28 documentation
for `/kurigram-org/kurigram`; it served v2.2.27 again. A query for the raw
`Client.invoke` and bot-authorization path returned only the advanced-methods
index, so the installed 2.2.28 source remains the deciding evidence. Context7
`/websites/core_telegram_bots_api` returned changelog fragments for the
`banChatMember` and `restrictChatMember` query, so the official method pages stay
the source for rights and errors. The official `channels.editBanned` page still
marks the method as callable by both users and bots while listing
`CHAT_ADMIN_REQUIRED` and `USER_ADMIN_INVALID`, which confirms that method
eligibility and chat-level authorization are separate checks. No live Telegram
RPC was sent for this re-check.

Re-checked on 2026-12-03 against the installed 2.2.28 source and the official
Telegram method pages. A pinned Context7 query for `/kurigram-org/kurigram`
version 2.2.28 returned no exact 2.2.28 index and served v2.2.27 as the closest
indexed release; the unpinned query returned current branch snippets with no
version field and was used only as corroboration. The
reachable Kurigram documentation host is `docs.kurigram.dev`, where the
MTProto-versus-Bot-API topic was read; the older `.icu` host named in the
package metadata did not answer. The capability conclusions are unchanged:
eligibility for a bot identity and Telegram's chat-level authorization are
separate checks, and MTProto does not supply an administrator right the bot was
not granted.

Re-checked on 2026-12-04 against the installed 2.2.28 source and the official
rich-message pages. Context7 again served v2.2.27 for `/kurigram-org/kurigram`
because 2.2.28 is not indexed; the installed source remains the deciding
evidence. The official `core.telegram.org/bots/api/rich-messages` page confirms
the HTML attribute spellings this project emits, including `forward-text`,
`request-write-access`, `allow-*-chats`, table `colspan`/`rowspan`/`align`/
`valign`, and the 20-column, 500-block, 32,768-character limits. `sendRichMessage`
and `editMessageText` remain the rich-message entry points used by the installed
wrapper.

Re-checked on 2026-12-05 against the installed 2.2.28 source. Context7 resolved
`/kurigram-org/kurigram`, but a version-pinned 2.2.28 query returned no matching
documentation; the installed source and the official `channels.editBanned`,
`api/bots`, and `chatBannedRights` pages were used instead. The stored
session is accepted by `Client.connect` on any stored `user_id` without using
the bot token, so the application now verifies `me.is_bot` and the token's
numeric bot id before the heartbeat starts. `AUTH_KEY_UNREGISTERED` is a
recoverable dead session like `AUTH_KEY_NOT_FOUND`, and a failed start stops
the client before releasing the lease. `channels.editBanned` replaces the full
`ChatBannedRights` object, so a mute or unmute can clear a ban; the application
now refuses those transitions while a ban is active and treats a mute revoke
under an active ban as a terminal expected cancellation. `MESSAGE_EDIT_TIME_EXPIRED`,
`BUTTON_USER_PRIVACY_RESTRICTED`, `USER_ADMIN_INVALID`, `CHANNEL_PRIVATE`, and
`CHANNEL_INVALID` were added to the edit, mention, and permission classifiers.
No live Telegram RPC was sent for this re-check.

Re-checked on 2026-12-06 against the installed 2.2.28 source. Context7 still
has no indexed 2.2.28 release for `/kurigram-org/kurigram`; it served v2.2.27
with a version note. The `/websites/core_telegram_bots_api` query again returned
changelog fragments instead of the `banChatMember`, `restrictChatMember`, and
`getChatMember` pages, so the official method pages remain the source for
rights and errors. The installed `Client.get_chat(force_full=False)` resolves
the peer first, then calls `channels.GetChannels`, `users.GetUsers`, or
`messages.GetChats` instead of the full-channel/full-user query; `Chat._parse_chat`
maps a forum-enabled supergroup to `ChatType.FORUM`. The startup readiness
check uses that lightweight read with the wider budget, and the generated TL
layer is still 234 (`pyrogram/raw/all.py`). No live Telegram RPC was sent for
this re-check.

Re-checked on 2026-12-06 against the installed 2.2.28 source and the official
Telegram method pages. Context7 still has no indexed 2.2.28 release for
`/kurigram-org/kurigram`; it served v2.2.27 with a version note for the raw
invoke and moderation-method queries. The `/websites/core_telegram_bots_api`
query again returned changelog fragments, so the official method pages remain
the source for rights and errors. The installed `channels.EditBanned`
generated function (layer 234, `raw/functions/channels/edit_banned.py`) still
takes exactly one complete `ChatBannedRights` object, and the official
`channels.editBanned` page still marks the method as callable by both users
and bots while listing `CHAT_ADMIN_REQUIRED` and `USER_ADMIN_INVALID`: method
eligibility and chat-level authorization remain separate checks. No live
Telegram RPC was sent for this re-check.

No live Telegram RPC was sent while producing this record. Capability claims
come from installed source and official documentation, not from an observed
server response.
