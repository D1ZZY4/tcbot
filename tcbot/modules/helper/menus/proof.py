# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Proof-step prompt surfaces: the prompt text and its keyboard."""

from __future__ import annotations

from dataclasses import dataclass, field

from pyrogram.types import InlineKeyboardMarkup

from tcbot.modules.helper import identity
from tcbot.modules.helper.buttons import proof_step_btn
from tcbot.modules.helper.rich.style import bold
from tcbot.utils.i18n import Safe, t


def _display_reason(reason: str) -> str:
    """Collapse newlines before an inline markup helper wraps the reason.

    A stored reason may contain newlines. Wrapping it in ``bold()`` before
    the block renderer would split the ``<b>`` across paragraphs.
    """
    return " ".join(reason.split())


def proof_prompt_content(
    target_id: int, target_fname: str, reason: str, locale: str | None = None
) -> tuple[str, InlineKeyboardMarkup]:
    """Build the proof-collection prompt text and keyboard."""
    # * The mention owner renders an unaddressable id as plain text. Callers
    # * must never turn a missing target into a convincing "Banning 0" prompt.
    if target_id <= 0:
        raise ValueError("proof prompt requires a positive target id")
    return (
        BuildProof("ban", skip_allowed=False).noted_prompt(
            "ban",
            reason,
            identity.display_ref(target_id, target_fname, locale=locale),
            locale=locale,
        ),
        BuildProof("ban", skip_allowed=False).keyboard(locale),
    )


@dataclass(frozen=True)
class BuildProof:
    """Configurable proof-step keyboard and prompt builder."""

    action: str
    skip_allowed: bool = field(default=True, kw_only=True)

    def keyboard(self, locale: str | None = None) -> InlineKeyboardMarkup:
        """Proof-step keyboard: optional Skip, Done flush, Cancel.

        Done executes with everything collected so far (albums in one
        send and sequential sends alike); without it the ban path
        auto-flushes after a silence window instead.
        """
        return proof_step_btn(
            self.action, skip_allowed=self.skip_allowed, locale=locale
        )

    def _skip_hint(self, locale: str | None) -> Safe:
        if not self.skip_allowed:
            return Safe("")
        return Safe(
            t(
                "proof.hint.skip",
                locale,
                label=Safe(bold(t("button.skip", locale, plain=True))),
            )
        )

    def step_prompt(
        self,
        target_mention: str,
        action_label: str,
        reason: str,
        extra_info: str = "",
        locale: str | None = None,
    ) -> str:
        """Proof-step prompt after reason was collected in-conversation."""
        # * target_mention/extra_info must already be rich-markup-safe
        # * (mention/code output from the single mute.py producer).
        suffix = Safe(f" {extra_info}") if extra_info else Safe("")
        return t(
            "proof.prompt.step",
            locale,
            gerund=Safe(t(f"proof.action.{action_label}.doing", locale)),
            target=Safe(target_mention),
            suffix=suffix,
            reason=Safe(bold(_display_reason(reason))),
            done=Safe(t("button.done", locale)),
            skip_hint=self._skip_hint(locale),
        )

    def noted_prompt(
        self,
        action_label: str,
        inline_reason: str,
        target_mention: str,
        extra_info: str = "",
        locale: str | None = None,
    ) -> str:
        """Proof-step prompt when an inline reason was already provided."""
        # * Same rich-markup-safe contract as step_prompt above.
        suffix = Safe(f" {extra_info}") if extra_info else Safe("")
        return t(
            "proof.prompt.noted",
            locale,
            Doing=Safe(t(f"proof.action.{action_label}.Doing", locale)),
            target=Safe(target_mention),
            suffix=suffix,
            reason=Safe(bold(_display_reason(inline_reason))),
            done=Safe(t("button.done", locale)),
            skip_hint=self._skip_hint(locale),
        )
