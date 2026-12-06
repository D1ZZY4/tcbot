# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Appeal instruction panel: how to write a structured appeal."""

from __future__ import annotations

from tcbot.modules.helper.rich.formats import divider, page_title, pre
from tcbot.modules.helper.rich.link import message_link
from tcbot.modules.helper.rich.list import checklist
from tcbot.utils.i18n import t


def _example_log_link(log_channel: str, message_id: int = 1, chat_id: int = 0) -> str:
    """Build a usable message link from a log channel display value.

    The caller passes the ban's real log message id so the instruction shows
    the link the member must quote, not a placeholder that cannot pass the
    appeal check. An invite link cannot address a message, so it falls back
    to the numeric chat id when one is available.
    """
    raw = log_channel.strip()
    if raw.lstrip("-").isdigit():
        return message_link(int(raw), message_id)
    if raw.startswith("https://t.me/"):
        tail = raw[len("https://t.me/") :].rstrip("/")
        first = tail.split("/", 1)[0]
        if first.startswith("+"):
            return message_link(chat_id, message_id) if chat_id else raw
        if first != "c":
            return f"https://t.me/{first.lstrip('@')}/{message_id}"
        parts = tail.split("/")
        if len(parts) >= 2 and parts[1].isdigit():
            return message_link(int(parts[1]), message_id)
        return raw
    return f"https://t.me/{raw.lstrip('@')}/{message_id}"


def instruction_text(
    *,
    community_name: str,
    log_channel: str,
    locale: str | None,
    log_message_id: int = 1,
    log_chat_id: int = 0,
) -> str:
    """Render the multi-line rich instruction prompt."""
    example = pre(
        t(
            "appeals.instruction.example_body",
            locale,
            log_link=_example_log_link(log_channel, log_message_id, log_chat_id),
            plain=True,
        )
    )
    required = [
        t("appeals.instruction.log_item", locale),
        t("appeals.instruction.clarify_item", locale),
        t("appeals.instruction.agree_item", locale),
    ]
    return (
        f"{page_title(t('appeals.instruction.title', locale, community=community_name, plain=True))}\n"
        f"{divider()}\n"
        f"{t('appeals.instruction.intro', locale)}\n"
        f"{checklist([(item, False) for item in required])}\n\n"
        f"{t('appeals.instruction.example_label', locale)}\n"
        f"{example}\n\n"
        f"{t('appeals.instruction.channel', locale, handle=log_channel)}"
    )
