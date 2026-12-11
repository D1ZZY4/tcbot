# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Run report projections: counters and delivery outcomes for operators."""

from __future__ import annotations

from dataclasses import dataclass

from tcbot.database.types import as_int


@dataclass(frozen=True)
class DeliveryOutcome:
    """The per-group delivery counts of one enforcement run."""

    total: int
    applied: int
    failed: int
    pending: int


def report_count(report: dict[str, object] | None, key: str, default: int = 0) -> int:
    """Read one integer counter from a run report."""
    return as_int((report or {}).get(key), default)


def report_targets(report: dict[str, object] | None) -> list[dict[str, object]]:
    """Return the target rows of a run report."""
    raw = (report or {}).get("targets")
    if not isinstance(raw, list):
        return []
    return [row for row in raw if isinstance(row, dict)]


def failed_report_targets(
    report: dict[str, object] | None,
) -> list[dict[str, object]]:
    """Return the targets whose delivery ended in failure."""
    return [
        target
        for target in report_targets(report)
        if str(target.get("status")) == "failed"
    ]


def landed_report_chat_ids(report: dict[str, object] | None) -> list[int]:
    """Return the chats where the run did not fail."""
    landed: list[int] = []
    for target in report_targets(report):
        if str(target.get("status")) not in ("succeeded", "skipped"):
            continue
        chat_id = target.get("chat_id")
        if isinstance(chat_id, int):
            landed.append(chat_id)
    return landed


def report_landed_count(report: dict[str, object] | None) -> int:
    """Return the targets Telegram accepted or had nothing to do for."""
    return report_count(report, "succeeded_count") + report_count(
        report, "skipped_count"
    )


def delivery_outcome(
    report: dict[str, object] | None, fallback_total: int = 0
) -> DeliveryOutcome:
    """Summarise from target rows, falling back to run counters.

    *fallback_total* is the requested scope: a group disconnected during the
    proof window has no target row and counts as pending. Run counters are
    used only when the report could not be read at all.
    """
    targets = report_targets(report)
    if targets:
        statuses = [str(target.get("status") or "") for target in targets]
        total = max(len(statuses), fallback_total)
        applied = sum(status in ("succeeded", "skipped") for status in statuses)
        failed = sum(status == "failed" for status in statuses)
    else:
        total = report_count(report, "target_count") or fallback_total
        applied = report_landed_count(report)
        failed = report_count(report, "failed_count")
    return DeliveryOutcome(
        total=total,
        applied=applied,
        failed=failed,
        pending=max(0, total - applied - failed),
    )


def report_settled(report: dict[str, object] | None) -> bool:
    """Return True when a run reached a terminal delivery status.

    ``failed`` and ``partial`` are terminal for the current attempt: a
    target that still has a retry deadline reopens the run as ``queued``
    through the requeue pass, so those two states only describe a run with
    no in-flight target. A report without a run status is settled only when
    every target row it carries is terminal.
    """
    if report is None:
        return False
    if str(report.get("status") or "") in (
        "completed",
        "partial",
        "failed",
        "cancelled",
    ):
        return True
    targets = report_targets(report)
    return bool(targets) and all(
        str(target.get("status") or "") in ("succeeded", "skipped", "failed")
        for target in targets
    )


__all__ = [
    "DeliveryOutcome",
    "delivery_outcome",
    "failed_report_targets",
    "landed_report_chat_ids",
    "report_count",
    "report_landed_count",
    "report_settled",
    "report_targets",
]
