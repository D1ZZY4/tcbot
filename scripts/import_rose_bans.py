#!/usr/bin/env python3
# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Import a Rose ``fbanned_users.csv`` export into TCF Bot federation bans.

Rose bans carry no proof archive, so every imported decision is filed as
an automated ban (``action_origin="automated"``) with the Rose reason as
its stored reason: the schema allows an automated decision to stand
without landed evidence, while a manual ban still requires proof. Each
imported ban receives a fresh TCF Bot ban id from the canonical ban
writer; the banned user appeals through the normal BotFather deep link
(``appeal_<ban_id>`` from their ``/checkme`` card), so no Rose appeal log
link is migrated or needed.

Safety contract:

* Dry-run is the default. ``--apply`` is required to write anything.
* A user who already holds an active TCF Bot ban is skipped untouched:
  the existing ban keeps its id, reason, and proof.
* Duplicate ids inside the file keep the first row only.
* Chat ids (negative), protected service accounts, the configured
  Owner, and malformed rows are skipped and counted in the report.
* Applying queues one durable enforcement run per imported ban; the
  running bot delivers it. This script never talks to Telegram itself.

Usage (from the repository root, always through UV):

    uv run python scripts/import_rose_bans.py path/to/fbanned_users.csv
    uv run python scripts/import_rose_bans.py path/to/fbanned_users.csv --check-db
    uv run python scripts/import_rose_bans.py path/to/fbanned_users.csv --apply --report imported.csv
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import create_engine, select, text

from tcbot import database as db
from tcbot.database.base import moderation_actions
from tcbot.database.connection_options import (
    normalize_database_url,
    schema_options,
)

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# * Telegram service account and the anonymous group-admin placeholder:
# * never valid ban targets, whatever an export claims.
_PROTECTED_IDS: frozenset[int] = frozenset({777000, 1087968824})
# * A smaller numeric id cannot be a public Telegram account in this
# * export's shape, so the row is treated as malformed instead of banning
# * a reserved or misparsed id.
_MIN_USER_ID: int = 100_000
_ID_RE = re.compile(r"-?[0-9]+\Z")
_USERNAME_RE = re.compile(r"[A-Za-z0-9_]{5,32}\Z")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]+)\)")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class RoseRow:
    """One validated export row ready to file as an automated ban."""

    user_id: int
    first_name: str
    last_name: str
    username: str | None
    reason: str


@dataclass
class ImportPlan:
    """The validated rows plus the per-category skip counts of one file."""

    rows: list[RoseRow] = field(default_factory=list)
    skipped: Counter[str] = field(default_factory=Counter)


def normalize_reason(raw: str) -> str:
    """Flatten one Rose reason to plain stored text.

    Markdown links become ``label url`` (or just the url), newlines fold
    to single spaces, and the result is stripped. Stored reasons render
    escaped in rich cards, so the url stays visible as text evidence.
    """

    def _link(match: re.Match[str]) -> str:
        label, url = match.group(1).strip(), match.group(2).strip()
        return f"{label} {url}" if label and label != url else url

    flattened = _MARKDOWN_LINK_RE.sub(_link, raw or "")
    return _WHITESPACE_RE.sub(" ", flattened).strip()


def _normalize_username(raw: str) -> str | None:
    """Return a valid Telegram username without the leading ``@``, or None."""
    cleaned = (raw or "").strip().lstrip("@")
    return cleaned if _USERNAME_RE.fullmatch(cleaned) else None


def plan_import(path: Path) -> ImportPlan:
    """Parse one Rose export into validated rows and skip counts."""
    plan = ImportPlan()
    seen: set[int] = set()
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = {(name or "").strip().lower() for name in (reader.fieldnames or [])}
        missing = {"id", "reason"} - fields
        if missing:
            raise ValueError(
                f"{path} is missing required column(s): {', '.join(sorted(missing))}"
            )
        key_by_lower = {
            (name or "").strip().lower(): name for name in (reader.fieldnames or [])
        }
        for raw_row in reader:
            row = {
                lowered: (raw_row.get(key_by_lower.get(lowered, "")) or "")
                for lowered in ("id", "firstname", "lastname", "username", "reason")
            }
            raw_id = row["id"].strip()
            if not _ID_RE.fullmatch(raw_id):
                plan.skipped["invalid_id"] += 1
                continue
            user_id = int(raw_id)
            if user_id <= 0:
                plan.skipped["chat_or_nonpositive_id"] += 1
                continue
            if user_id < _MIN_USER_ID:
                plan.skipped["id_too_small"] += 1
                continue
            if user_id in _PROTECTED_IDS:
                plan.skipped["protected_id"] += 1
                continue
            if user_id in seen:
                plan.skipped["duplicate_in_file"] += 1
                continue
            seen.add(user_id)
            reason = normalize_reason(row["reason"]) or "Imported Rose federation ban"
            plan.rows.append(
                RoseRow(
                    user_id=user_id,
                    first_name=row["firstname"].strip(),
                    last_name=row["lastname"].strip(),
                    username=_normalize_username(row["username"]),
                    reason=reason,
                )
            )
    return plan


def existing_active_ban_ids(user_ids: list[int]) -> set[int]:
    """Return the candidate ids that already hold an active TCF Bot ban.

    A read-only synchronous probe for the dry-run report: it never runs
    migrations and never writes. The configured schema scopes the query.
    """
    if not user_ids:
        return set()
    # * Configuration loads lazily so the parser stays importable and
    # * unit-testable without deployment settings.
    from tcbot import cfg  # noqa: PLC0415

    engine = create_engine(
        normalize_database_url(cfg.database_url),
        connect_args={"options": schema_options(cfg.db_schema)},
    )
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                select(moderation_actions.c.target_user_id).where(
                    moderation_actions.c.target_user_id.in_(user_ids),
                    moderation_actions.c.action_type == "ban",
                    moderation_actions.c.scope_type == "community",
                    moderation_actions.c.status == "active",
                    text("expires_at IS NULL OR expires_at > now()"),
                )
            ).scalars()
            return {int(user_id) for user_id in rows}
    finally:
        engine.dispose()


async def apply_import(
    rows: list[RoseRow],
    *,
    actor_id: int,
    enforcement_chat_ids: list[int],
) -> tuple[list[tuple[int, str]], int]:
    """File every not-yet-banned row as an automated federation ban.

    Returns the ``(user_id, ban_id)`` pairs written and the count skipped
    because the user already holds an active ban. The active-ban check
    runs per row inside the apply loop, and the ban writer's own
    one-active-ban constraint is the final guard, so a re-run of the
    same file imports nothing twice.
    """
    imported: list[tuple[int, str]] = []
    skipped_existing = 0
    for row in rows:
        if await db.bans_db.get_active_ban(row.user_id) is not None:
            skipped_existing += 1
            continue
        await db.users_cache.upsert_user(
            row.user_id, row.username, row.first_name, row.last_name or None
        )
        document = await db.bans_db.create_ban(
            row.user_id,
            row.reason,
            actor_id,
            0,
            0,
            action_origin="automated",
            enforcement_chat_ids=enforcement_chat_ids,
        )
        imported.append((row.user_id, str(document.get("ban_id") or "")))
    return imported, skipped_existing


async def _apply(path: Path, plan: ImportPlan, report: Path | None) -> int:
    """Apply one parsed plan against the configured database."""
    # * Configuration loads lazily; importing this script must not require
    # * deployment settings (see existing_active_ban_ids).
    from tcbot import cfg  # noqa: PLC0415
    from tcbot.database import engine as engine_module  # noqa: PLC0415

    if cfg.db_schema != "public":
        print(
            "Refusing to apply: DB_SCHEMA is "
            f"{cfg.db_schema!r}, expected the deployment schema 'public'."
        )
        return 2
    await engine_module.connect()
    try:
        groups = db.groups_db.with_primary_groups(
            await db.groups_db.active_groups(), (cfg.main_group,)
        )
        chat_ids = [
            int(group["chat_id"]) for group in groups if int(group.get("chat_id") or 0)
        ]
        rows = [row for row in plan.rows if row.user_id != cfg.initial_owner_id]
        owner_skipped = len(plan.rows) - len(rows)
        imported, skipped_existing = await apply_import(
            rows,
            actor_id=cfg.initial_owner_id,
            enforcement_chat_ids=chat_ids,
        )
    finally:
        await engine_module.close()
    if report is not None:
        with report.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["user_id", "ban_id"])
            writer.writerows(imported)
    print(f"imported: {len(imported)}")
    print(f"skipped_existing_ban: {skipped_existing}")
    print(f"skipped_owner: {owner_skipped}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse the export, report the plan, and apply only on ``--apply``."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_path", type=Path, help="Rose fbanned_users.csv export")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the bans (default is a dry-run report only)",
    )
    parser.add_argument(
        "--check-db",
        action="store_true",
        help="also count candidates that already hold an active ban (read-only)",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="with --apply, write the imported user_id/ban_id pairs as CSV",
    )
    args = parser.parse_args(argv)

    plan = plan_import(args.csv_path)
    print(f"valid_rows: {len(plan.rows)}")
    for category, count in sorted(plan.skipped.items()):
        print(f"skipped_{category}: {count}")
    if args.check_db and not args.apply:
        existing = existing_active_ban_ids([row.user_id for row in plan.rows])
        print(f"already_banned_in_tcbot: {len(existing)}")
        print(f"would_import: {len(plan.rows) - len(existing)}")
    if not args.apply:
        print("dry-run: no bans written (pass --apply to import)")
        return 0
    return asyncio.run(_apply(args.csv_path, plan, args.report))


if __name__ == "__main__":
    raise SystemExit(main())
