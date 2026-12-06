# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Message helpers: safe edits, audit-log builders, links, and replies."""

from __future__ import annotations

from tcbot.modules.helper.logs.appeals import (
    appeal_approved_edit,
    appeal_received_log,
    appeal_rejected_edit,
    appeal_submitted_log,
    appeal_unban_log,
)
from tcbot.modules.helper.logs.bans import ban_log, ban_update_log, unban_log
from tcbot.modules.helper.logs.broadcast import broadcast_log
from tcbot.modules.helper.logs.groups import (
    group_bot_removed_log,
    group_connected_log,
    group_connection_rejected_log,
    group_disconnected_log,
)
from tcbot.modules.helper.logs.moderation import (
    kick_log,
    mute_log,
    resetwarns_log,
    unmute_log,
    unwarn_log,
    warn_log,
)
from tcbot.modules.helper.logs.promotions import (
    promote_approved_log,
    promote_rejected_log,
    promote_request_log,
)
from tcbot.modules.helper.logs.proof import proof_caption_new, proof_caption_update
from tcbot.modules.helper.logs.roles import demoted, ownership_transferred, promoted
from tcbot.modules.helper.messages.panels import (
    about_msg,
    about_section_labels,
    about_section_msg,
    render_groups,
)
from tcbot.modules.helper.rich.edit_msg import (
    ack_and_render,
    answer_ack,
    answer_alert,
    answer_and_edit,
    callback_args,
    callback_args_optional,
    callback_numbers,
    cb_error_edit,
    clear_markup_cb,
    safe_edit,
    safe_edit_cb,
    safe_edit_message,
    send_log,
)
from tcbot.modules.helper.rich.forward_msg import forward_rich
from tcbot.modules.helper.rich.link import (
    appeal_deep_link,
    chat_id_to_link_id,
    message_link,
)
from tcbot.modules.helper.rich.reply_msg import reply_rich, reply_rich_result
from tcbot.modules.helper.rich.send_msg import send_text

from . import replies

__all__ = [
    "about_msg",
    "about_section_labels",
    "about_section_msg",
    "ack_and_render",
    "answer_ack",
    "answer_alert",
    "answer_and_edit",
    "appeal_approved_edit",
    "appeal_deep_link",
    "appeal_received_log",
    "appeal_rejected_edit",
    "appeal_submitted_log",
    "appeal_unban_log",
    "ban_log",
    "ban_update_log",
    "broadcast_log",
    "callback_args",
    "callback_args_optional",
    "callback_numbers",
    "cb_error_edit",
    "chat_id_to_link_id",
    "clear_markup_cb",
    "demoted",
    "forward_rich",
    "group_bot_removed_log",
    "group_connected_log",
    "group_connection_rejected_log",
    "group_disconnected_log",
    "kick_log",
    "message_link",
    "mute_log",
    "ownership_transferred",
    "promote_approved_log",
    "promote_rejected_log",
    "promote_request_log",
    "promoted",
    "proof_caption_new",
    "proof_caption_update",
    "render_groups",
    "replies",
    "reply_rich",
    "reply_rich_result",
    "resetwarns_log",
    "safe_edit",
    "safe_edit_cb",
    "safe_edit_message",
    "send_log",
    "send_text",
    "unban_log",
    "unmute_log",
    "unwarn_log",
    "warn_log",
]
