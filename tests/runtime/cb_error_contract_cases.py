# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Contract for the callback refusal notice helper.

``cb_error_edit`` is the single owner of the "a tap was refused" shape: it
drops the keyboard so the button cannot be pressed again and it never lets a
failed edit escape into the handler. All notices travel in a rich message
payload through the rich edit transport, which owns formatting; no helper
selects a parse mode. A refusal is terminal, so the keyboard on the edited
card is removed.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
from pathlib import Path

from tcbot.modules.helper.rich.edit_msg import cb_error_edit

_TCBOT_ROOT = Path(__file__).resolve().parents[2] / "tcbot"

# * The keywords the helper accepts. A call site that passes anything else
# * raises TypeError at runtime, which is how a helper signature change can
# * leave the tree green under pytest and still break every refusal.
_ACCEPTED_KEYWORDS = frozenset({"log_label", "log_level"})


def _call_name(node: ast.Call) -> str:
    """Return the bare name of the callee of ``node``."""
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _keyword(node: ast.Call, name: str) -> ast.expr | None:
    """Return the value passed for the keyword ``name``, or ``None``."""
    for kw in node.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _cb_error_calls() -> list[tuple[Path, ast.Call]]:
    """Return every ``cb_error_edit`` call site in the package."""
    found: list[tuple[Path, ast.Call]] = []
    for path in sorted(_TCBOT_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found.extend(
            (path, node)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and _call_name(node) == "cb_error_edit"
        )
    return found


def test_cb_error_edit_clears_the_keyboard_and_swallows_failures() -> None:
    """A refusal must drop the keyboard and never fail the handler."""
    calls: list[dict[str, object]] = []

    class _FakeQuery:
        async def edit_message_text(
            self, text: str | None = None, **kwargs: object
        ) -> None:
            payload = kwargs.get("rich_message")
            if payload is not None and text is None:
                text = getattr(payload, "html", str(payload))
            calls.append({"text": text, **kwargs})
            raise RuntimeError("telegram is unreachable")

    asyncio.run(cb_error_edit(_FakeQuery(), "nope", log_label="test"))  # type: ignore[arg-type]

    assert len(calls) == 1
    # * Refusals are terminal: the replacement rich content carries no
    # * button rows, and no native reply_markup is sent beside it (Telegram
    # * rejects an empty native markup on a rich edit).
    assert "reply_markup" not in calls[0]
    assert "parse_mode" not in calls[0]


def test_cb_error_edit_has_no_parse_mode() -> None:
    """The helper never selects a parse mode; rich messages own formatting."""
    signature = inspect.signature(cb_error_edit)
    assert "parse_mode" not in signature.parameters


def test_cb_error_edit_call_sites_only_pass_accepted_keywords() -> None:
    """No call site may pass a keyword the helper does not accept."""
    offenders = [
        f"{path.relative_to(_TCBOT_ROOT)}:{node.lineno} "
        f"passes {sorted({k.arg for k in node.keywords if k.arg} - _ACCEPTED_KEYWORDS)}"
        for path, node in _cb_error_calls()
        if {k.arg for k in node.keywords if k.arg} - _ACCEPTED_KEYWORDS
    ]
    assert not offenders, (
        "cb_error_edit call sites must match the helper:" + "\n  ".join(offenders)
    )


def test_cb_error_edit_call_sites_do_not_manage_the_keyboard() -> None:
    """The helper owns the keyboard, so no call site may pass one."""
    offenders = [
        f"{path.relative_to(_TCBOT_ROOT)}:{node.lineno}"
        for path, node in _cb_error_calls()
        if _keyword(node, "reply_markup") is not None
    ]
    assert not offenders, "cb_error_edit clears the keyboard itself:" + "\n  ".join(
        offenders
    )


def test_no_delivery_call_passes_a_parse_mode() -> None:
    """Rich messages own formatting; no call site may select a parse mode."""
    offenders: list[str] = []
    for path in sorted(_TCBOT_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(
            f"{path.relative_to(_TCBOT_ROOT)}:{node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            for keyword in node.keywords
            if keyword.arg == "parse_mode"
        )
    assert not offenders, "parse_mode is not part of the transport: " + ", ".join(
        offenders
    )
