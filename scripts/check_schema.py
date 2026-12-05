#!/usr/bin/env python3
# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Check the invariants of the community schema against a real server.

The schema carries the invariants the application relies on: one active
role per user, at most one active owner, a ban without proof is
refused, a chat-scoped decision needs a connected group, an evidence
batch only completes with every item, only the banned user may appeal,
and the audit trail cannot be rewritten.

The check builds the schema in a disposable scratch schema of a server, runs
the statements that have to fail and the statements that have to
succeed, and reports every invariant that did not hold.

Usage:

    uv run python scripts/check_schema.py

The script reads ``DATABASE_URL`` from the environment or from ``config.env``.
The URL is never accepted as a command-line argument, so credentials do not
leak into the process listing or shell history.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from dotenv import find_dotenv, load_dotenv
from psycopg.errors import IntegrityError as PsycopgIntegrityError
from psycopg.errors import RaiseException
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DatabaseError

if TYPE_CHECKING:
    from collections.abc import Callable

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tcbot.database.base import metadata  # noqa: E402
from tcbot.database.connection_options import normalize_database_url  # noqa: E402
from tcbot.database.migrations import scoped_url  # noqa: E402
from tcbot.database.schema import apply_schema, drop_schema  # noqa: E402

# * A disposable scratch schema owned by this script. ``development`` is a
# * developer's working schema and must never be rebuilt by operator tooling.
CHECK_SCHEMA: str = "tcbot_schema_check"


def _database_url() -> str:
    """Return the database URL the check runs against."""
    load_dotenv(find_dotenv("config.env") or find_dotenv(".env"))
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise SystemExit(
            "DATABASE_URL is required; set it in the environment or config.env."
        )
    return url


def _is_guard_error(exc: DatabaseError) -> bool:
    """Return True for a schema guard refusal, explicit or constraint-based.

    Some invariants are enforced by a partial unique index or a CHECK
    constraint rather than a PL/pgSQL ``RAISE``. Both are legitimate
    refusals: the probe proves the invariant still holds. An undefined
    column or syntax error is still a broken probe.
    """
    orig = getattr(exc, "orig", None)
    if isinstance(orig, (RaiseException, PsycopgIntegrityError)):
        return True
    return "RaiseException" in str(exc) or isinstance(exc, PsycopgIntegrityError)


def _expect_failure(conn, failures: list[str], label: str, action: Callable) -> None:
    """Run *action* and record a failure unless the schema guard refused it."""
    try:
        with conn.begin_nested():
            action()
    except DatabaseError as exc:
        if _is_guard_error(exc):
            return
        # * An undefined column or syntax error in this probe is a broken
        # * check, not proof that the guard still holds.
        failures.append(f"{label} failed for an unrelated reason: {type(exc).__name__}")
        return
    failures.append(f"{label} was accepted")


def _check(engine: object) -> list[str]:
    """Build the schema and return the invariants that did not hold."""
    failures: list[str] = []
    with engine.begin() as conn:  # type: ignore[attr-defined]
        drop_schema(conn)
        metadata.drop_all(conn, checkfirst=True)
        metadata.create_all(conn, checkfirst=True)
        apply_schema(conn)

        conn.execute(
            text(
                "INSERT INTO telegram_users (user_id, username, first_name) "
                "VALUES (1, 'owner', 'Owner'), (2, 'mod', 'Mod'), (3, 'target', 'T')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO telegram_chats (chat_id, chat_type, title) "
                "VALUES (-100, 'supergroup', 'Group')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO connected_chats (chat_id, added_by_user_id) VALUES (-100, 1)"
            )
        )
        settings = conn.execute(
            text("SELECT count(*) FROM chat_settings WHERE chat_id = -100")
        ).scalar()
        if settings != 1:
            failures.append("chat_settings row was not created")

        conn.execute(
            text(
                "INSERT INTO role_assignments (user_id, role_key, assigned_by_user_id) "
                "VALUES (1, 'owner', 1)"
            )
        )
        has_perm = conn.execute(
            text("SELECT actor_has_permission(1, 'roles.transfer_ownership')")
        ).scalar()
        if has_perm is not True:
            failures.append("the owner is missing a permission")

        _expect_failure(
            conn,
            failures,
            "a second active role",
            lambda: conn.execute(
                text(
                    "INSERT INTO role_assignments "
                    "(user_id, role_key, assigned_by_user_id) VALUES (1, 'admin', 1)"
                )
            ),
        )
        _expect_failure(
            conn,
            failures,
            "a second active owner",
            lambda: conn.execute(
                text(
                    "INSERT INTO role_assignments "
                    "(user_id, role_key, assigned_by_user_id) VALUES (2, 'owner', 1)"
                )
            ),
        )

        conn.execute(
            text(
                "INSERT INTO moderation_cases "
                "(subject_user_id, title, opened_by_user_id) VALUES (3, 'spam', 1)"
            )
        )
        case_id = conn.execute(
            text("SELECT id FROM moderation_cases WHERE subject_user_id = 3")
        ).scalar()

        _expect_failure(
            conn,
            failures,
            "a ban without proof",
            lambda: conn.execute(
                text(
                    "INSERT INTO moderation_actions "
                    "(action_type, target_user_id, actor_user_id, reason, "
                    " case_id, status, scope_type, action_origin) "
                    "VALUES ('ban', 3, 1, 'spam', :case, 'active', 'community', "
                    "'manual')"
                ),
                {"case": case_id},
            ),
        )
        _expect_failure(
            conn,
            failures,
            "a chat scoped ban",
            lambda: conn.execute(
                text(
                    "INSERT INTO moderation_actions "
                    "(action_type, target_user_id, actor_user_id, reason, "
                    " case_id, status, scope_type, chat_id, action_origin) "
                    "VALUES ('ban', 3, 1, 'spam', :case, 'active', 'chat', -100, "
                    "'manual')"
                ),
                {"case": case_id},
            ),
        )
        _expect_failure(
            conn,
            failures,
            "a warn in an unknown group",
            lambda: conn.execute(
                text(
                    "INSERT INTO moderation_actions "
                    "(action_type, target_user_id, actor_user_id, reason, "
                    " case_id, status, scope_type, chat_id, action_origin) "
                    "VALUES ('warn', 3, 1, 'spam', :case, 'completed', 'chat', -999, "
                    "'manual')"
                ),
                {"case": case_id},
            ),
        )

        conn.execute(
            text(
                "INSERT INTO moderation_evidence_uploads "
                "(case_id, destination_chat_id, expected_item_count, is_required, "
                " status, uploaded_by_user_id) "
                "VALUES (:case, -100, 2, true, 'queued', 1)"
            ),
            {"case": case_id},
        )
        upload_id = conn.execute(
            text("SELECT id FROM moderation_evidence_uploads")
        ).scalar()
        # * A batch starts queued and moves to uploading when the worker
        # * claims it.
        conn.execute(
            text(
                "UPDATE moderation_evidence_uploads SET status = 'uploading', "
                "started_at = now() WHERE id = :upload"
            ),
            {"upload": upload_id},
        )
        conn.execute(
            text(
                "INSERT INTO moderation_evidence_items "
                "(upload_id, destination_chat_id, archive_message_id, media_type, "
                " item_order) VALUES (:upload, -100, 55, 'photo', 0)"
            ),
            {"upload": upload_id},
        )
        _expect_failure(
            conn,
            failures,
            "a completed batch with a missing item",
            lambda: conn.execute(
                text(
                    "UPDATE moderation_evidence_uploads SET status = 'completed' "
                    "WHERE id = :upload"
                ),
                {"upload": upload_id},
            ),
        )
        conn.execute(
            text(
                "INSERT INTO moderation_evidence_items "
                "(upload_id, destination_chat_id, archive_message_id, media_type, "
                " item_order) VALUES (:upload, -100, 56, 'photo', 1)"
            ),
            {"upload": upload_id},
        )
        conn.execute(
            text(
                "UPDATE moderation_evidence_uploads SET status = 'completed', "
                "primary_message_id = 55 WHERE id = :upload"
            ),
            {"upload": upload_id},
        )
        completed = conn.execute(
            text("SELECT status FROM moderation_evidence_uploads WHERE id = :upload"),
            {"upload": upload_id},
        ).scalar()
        if completed != "completed":
            failures.append("the completed evidence batch was not accepted")

        conn.execute(
            text(
                "INSERT INTO moderation_actions "
                "(action_type, target_user_id, actor_user_id, reason, case_id, "
                " status, scope_type, action_origin, evidence_upload_id) "
                "VALUES ('ban', 3, 1, 'spam', :case, 'active', 'community', 'manual', "
                ":upload)"
            ),
            {"case": case_id, "upload": upload_id},
        )
        action_id = conn.execute(text("SELECT id FROM moderation_actions")).scalar()
        ref = conn.execute(text("SELECT external_ref FROM moderation_actions")).scalar()
        if not ref or not (10 <= len(ref) <= 32):
            failures.append(f"the external reference is malformed: {ref!r}")

        conn.execute(
            text(
                "INSERT INTO moderation_appeals "
                "(action_id, appellant_user_id, appeal_text) "
                "VALUES (:action, 3, 'please reconsider')"
            ),
            {"action": action_id},
        )
        _expect_failure(
            conn,
            failures,
            "an appeal by another user",
            lambda: conn.execute(
                text(
                    "INSERT INTO moderation_appeals "
                    "(action_id, appellant_user_id, appeal_text) "
                    "VALUES (:action, 2, 'wrong subject')"
                ),
                {"action": action_id},
            ),
        )

        conn.execute(
            text(
                "INSERT INTO audit_events (event_key, entity_type, actor_user_id) "
                "VALUES ('moderation.ban.created', 'moderation_action', 1)"
            )
        )
        _expect_failure(
            conn,
            failures,
            "an update of the audit trail",
            lambda: conn.execute(text("UPDATE audit_events SET event_key = 'changed'")),
        )

        counts = conn.execute(
            text(
                "SELECT (SELECT count(*) FROM active_bans), "
                "(SELECT count(*) FROM active_mutes), "
                "(SELECT count(*) FROM warn_counts), "
                "(SELECT count(*) FROM community_members), "
                "(SELECT count(*) FROM community_member_stats), "
                "(SELECT count(*) FROM role_permission_matrix), "
                "(SELECT count(*) FROM moderation_timeline), "
                "(SELECT count(*) FROM effective_chat_settings)"
            )
        ).one()
        if tuple(counts) != (1, 0, 0, 0, 1, 4, 6, 1):
            failures.append(f"the views returned unexpected counts: {tuple(counts)}")
    return failures


def main() -> int:
    """Run the invariant checks and report the result."""
    url = _database_url()
    scoped = scoped_url(url, CHECK_SCHEMA)
    # * The schema is created before anything connects to it: a search
    # * path that names a schema nobody created falls back to the next
    # * schema of the path, and the check would then rebuild the schema
    # * of the deployment.
    admin = create_engine(normalize_database_url(url), pool_pre_ping=True)
    with admin.begin() as conn:
        conn.execute(text(f'DROP SCHEMA IF EXISTS "{CHECK_SCHEMA}" CASCADE'))
        conn.execute(text(f'CREATE SCHEMA "{CHECK_SCHEMA}"'))
    admin.dispose()

    engine = create_engine(normalize_database_url(scoped), pool_pre_ping=True)
    try:
        failures = _check(engine)
    finally:
        engine.dispose()
        cleanup = create_engine(normalize_database_url(url), pool_pre_ping=True)
        try:
            with cleanup.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{CHECK_SCHEMA}" CASCADE'))
        finally:
            cleanup.dispose()

    if failures:
        for failure in failures:
            print(f"FAIL {failure}")
        return 1
    print("all invariants hold")
    return 0


if __name__ == "__main__":
    sys.exit(main())
