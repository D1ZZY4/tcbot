# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Reason-step prompt and keyboard surfaces."""

from __future__ import annotations

from dataclasses import dataclass, field

from pyrogram.types import InlineKeyboardMarkup

from tcbot.modules.helper.buttons import reason_step_btn
from tcbot.modules.helper.rich.style import bold
from tcbot.utils.i18n import Safe, t


@dataclass(frozen=True)
class BuildReason:
    """Configurable reason-step keyboard and prompt builder."""

    action: str
    skip_allowed: bool = field(default=True, kw_only=True)

    def keyboard(self, locale: str | None = None) -> InlineKeyboardMarkup:
        """Return the reason-step keyboard (Skip only when allowed)."""
        return reason_step_btn(
            self.action, skip_allowed=self.skip_allowed, locale=locale
        )

    def prompt(
        self,
        target_mention: str,
        action_label: str,
        extra_info: str = "",
        locale: str | None = None,
    ) -> str:
        """Prompt asking the moderator to type a reason."""
        suffix = Safe(f" {extra_info}") if extra_info else Safe("")
        skip_hint = (
            Safe("")
            if not self.skip_allowed
            else Safe(
                t(
                    "reason.hint.skip",
                    locale,
                    label=Safe(bold(t("button.skip", locale, plain=True))),
                )
            )
        )
        return t(
            "reason.prompt.body",
            locale,
            verb=Safe(t(f"proof.action.{action_label}.verb", locale)),
            target=Safe(target_mention),
            suffix=suffix,
            skip_hint=skip_hint,
        )
