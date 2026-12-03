# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Guard the rich-message transport: no parse modes, no direct rich HTML."""

from __future__ import annotations

import ast
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
# * Operator scripts send the CI notice too, so the guard covers every Python
# * file that can reach Telegram, not only the bot package.
_SOURCE_DIRS = (_ROOT / "tcbot", _ROOT / "scripts")


def _python_files():
    for directory in _SOURCE_DIRS:
        yield from directory.rglob("*.py")


# * A parse mode other than None reintroduces a transport the project removed.
_PARSE_MODE = re.compile(r"""parse_mode\s*=\s*["'](?:HTML|Markdown|MarkdownV2)["']""")


def test_no_parse_mode_outside_none() -> None:
    offenders: list[str] = []
    for path in sorted(_python_files()):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _PARSE_MODE.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not offenders, "forbidden parse_mode values: " + ", ".join(offenders)


# * Every message a user sees must travel through rich/send_msg.py,
# * rich/reply_msg.py, or rich/edit_msg.py. A module that reaches into a
# * low-level send silently abandons rich buttons and rich blocks.
_RAW_TRANSPORT = re.compile(
    r"\.(?P<method>send_message|send_rich_message|reply_text|reply_rich|edit_text|"
    r"edit_message_text|edit_message_reply_markup|edit_message_caption|"
    r"send_photo|send_video|send_document|send_animation|send_media_group|"
    r"send_voice|send_audio|send_sticker|send_web_page|send_checklist|"
    r"send_cached_media|send_live_photo|send_paid_media|send_video_note|"
    r"send_inline_bot_result|send_story|forward|forward_messages|"
    r"forward_media_group|copy_message|copy_media_group|copy_story)\s*\("
)
# * A rich owner may call only the rich method it owns. Keeping the allowlist
# * per file stops a future native send from hiding behind an owner filename.
_RICH_OWNER_METHODS: dict[str, frozenset[str]] = {
    "send_msg.py": frozenset({"send_rich_message"}),
    "reply_msg.py": frozenset({"reply_rich"}),
    "edit_msg.py": frozenset(
        {"edit_message_text", "edit_text", "edit_message_reply_markup"}
    ),
    "forward_msg.py": frozenset({"forward"}),
}


def test_no_raw_message_transport_calls_outside_rich_owners() -> None:
    offenders: list[str] = []
    for path in sorted(_python_files()):
        allowed = (
            _RICH_OWNER_METHODS.get(path.name) if path.parent.name == "rich" else None
        )
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            match = _RAW_TRANSPORT.search(line)
            if match and (allowed is None or match.group("method") not in allowed):
                offenders.append(f"{path}:{lineno}: {line.strip()}")
    assert not offenders, "raw message transports: " + ", ".join(offenders)


# * The string rule above misses aliased calls and canonical rich method names.
# * Resolve the callee of every call in the AST instead, including getattr with
# * a constant method name.
_DELIVERY_METHODS = frozenset(
    {
        "send_message",
        "send_rich_message",
        "reply_text",
        "reply_rich",
        "edit_text",
        "edit_message_text",
        "edit_message_reply_markup",
        "edit_message_caption",
        "edit_message_media",
        "edit_caption",
        "edit_media",
        "edit_reply_markup",
        "edit_checklist",
        "edit_live_location",
        "send_photo",
        "send_video",
        "send_document",
        "send_animation",
        "send_voice",
        "send_audio",
        "send_sticker",
        "send_poll",
        "send_location",
        "send_media_group",
        "send_web_page",
        "send_checklist",
        "send_cached_media",
        "send_live_photo",
        "send_paid_media",
        "send_video_note",
        "send_inline_bot_result",
        "send_story",
        "reply_photo",
        "reply_video",
        "reply_document",
        "reply_animation",
        "reply_media_group",
        "reply_audio",
        "reply_voice",
        "reply_video_note",
        "reply_sticker",
        "reply_poll",
        "reply_location",
        "reply_contact",
        "reply_venue",
        "reply_game",
        "reply_invoice",
        "reply_dice",
        "reply_cached_media",
        "reply_checklist",
        "reply_live_photo",
        "reply_paid_media",
        "reply_inline_bot_result",
        "answer_photo",
        "answer_audio",
        "answer_video",
        "answer_voice",
        "answer_document",
        "answer_sticker",
        "answer_animation",
        "answer_video_note",
        "answer_media_group",
        "answer_location",
        "answer_venue",
        "answer_contact",
        "answer_game",
        "answer_invoice",
        "answer_dice",
        "answer_cached_media",
        "answer_web_page",
        "answer_checklist",
        "send_dice",
        "send_contact",
        "send_venue",
        "send_game",
        "send_invoice",
        "copy_message",
        "copy_media_group",
        "copy_story",
        "forward",
        "forward_messages",
        "forward_media_group",
    }
)


def _called_method(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if (
        isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    ):
        return node.args[1].value
    return None


def test_only_rich_owner_modules_call_delivery_methods() -> None:
    offenders: list[str] = []
    for path in sorted(_python_files()):
        allowed = (
            _RICH_OWNER_METHODS.get(path.name) if path.parent.name == "rich" else None
        )
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            method = _called_method(node)
            if method in _DELIVERY_METHODS and (
                allowed is None or method not in allowed
            ):
                offenders.append(f"{path}:{node.lineno}: {method}")
    assert not offenders, "delivery calls outside rich owners: " + ", ".join(offenders)


def test_no_parse_mode_keyword_reaches_the_transport() -> None:
    """The rich payload owns formatting; a parse mode is not accepted at all."""
    offenders: list[str] = []
    for path in sorted(_python_files()):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        offenders.extend(
            f"{path}:{node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            for keyword in node.keywords
            if keyword.arg == "parse_mode"
        )
    assert not offenders, "parse_mode is not part of the transport: " + ", ".join(
        offenders
    )


def test_no_local_rich_payload_assembly_outside_block_owner() -> None:
    """Only rich/block.py may assemble a payload or build InputRichMessage."""
    offenders: list[str] = []
    for path in sorted(_python_files()):
        if path.parent.name == "rich" and path.name == "block.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                offenders.extend(
                    f"{path}:{node.lineno}: payload dict"
                    for key in node.keys
                    if isinstance(key, ast.Constant)
                    and key.value in ("html", "markdown", "blocks")
                )
            if isinstance(node, ast.Call):
                name = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else node.func.attr
                    if isinstance(node.func, ast.Attribute)
                    else ""
                )
                if name == "InputRichMessage":
                    offenders.append(f"{path}:{node.lineno}: InputRichMessage")
    assert not offenders, "payload assembly outside block.py: " + ", ".join(offenders)


# * Only the button builders may create a keyboard with content. The one
# * allowed rich-owner exception is the empty keyboard used to clear buttons;
# * it carries no message content.
_KEYBOARD_CLASSES = frozenset({"InlineKeyboardButton", "InlineKeyboardMarkup"})
_KEYBOARD_OWNERS = frozenset({"buttons", "rich"})


def test_keyboards_are_constructed_only_in_owned_packages() -> None:
    offenders: list[str] = []
    for path in sorted(_python_files()):
        if any(part in _KEYBOARD_OWNERS for part in path.parts):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else ""
            )
            if name in _KEYBOARD_CLASSES:
                offenders.append(f"{path}:{node.lineno}: {name}")
    assert not offenders, "keyboard construction outside owners: " + ", ".join(
        offenders
    )


def test_rich_payloads_are_not_built_with_fstrings() -> None:
    """Dynamic markup must go through escaping builders, not string assembly."""
    builders = frozenset({"html_message", "blocks", "blocks_message", "text_message"})
    offenders: list[str] = []
    for path in sorted(_python_files()):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else ""
            )
            if name not in builders:
                continue
            offenders.extend(
                f"{path}:{node.lineno}: {name} with assembled text"
                for arg in node.args
                if isinstance(arg, ast.JoinedStr)
                or (isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.Add))
            )
    assert not offenders, "assembled rich payloads: " + ", ".join(offenders)
