# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Shared definitions of the community ban helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import bindparam, case, cast, func
from sqlalchemy.dialects.postgresql import JSONB

from tcbot.database.base import moderation_actions

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement


def _in_force() -> ColumnElement[bool]:
    """Return the condition an active ban has to meet to still be in force.

    A timed ban stops being active at its deadline, even before the daily
    sweep moves the row to ``expired``. Every active read applies the same
    condition as the ``active_bans`` view, so a count, a list, an appeal,
    and a decision cannot disagree about a ban whose deadline passed.
    The view, the expiry sweep and the insert trigger all use the server
    clock; reading with the application clock could select a row those
    statements already consider expired.
    """
    return (moderation_actions.c.expires_at.is_(None)) | (
        moderation_actions.c.expires_at > func.now()
    )


# * The surrogate primary key stays out of the returned documents: the
# * helpers expose the community fields, not the storage identity.
ACTION_COLUMNS = (
    moderation_actions.c.id,
    moderation_actions.c.external_ref,
    moderation_actions.c.target_user_id,
    moderation_actions.c.actor_user_id,
    moderation_actions.c.reason,
    moderation_actions.c.duration_seconds,
    moderation_actions.c.created_at,
    moderation_actions.c.expires_at,
    moderation_actions.c.status,
    moderation_actions.c.revoked_at,
    moderation_actions.c.revoked_by_user_id,
    moderation_actions.c.case_id,
    moderation_actions.c.evidence_upload_id,
    moderation_actions.c.supersedes_action_id,
    moderation_actions.c.action_origin,
    moderation_actions.c.scope_type,
    moderation_actions.c.chat_id,
    moderation_actions.c.origin_chat_id,
    moderation_actions.c.metadata,
    # * The document's in-force flag is decided by the server clock in the
    # * same statement that reads the row. A separate Python comparison would
    # * disagree with the views, the sweep and the trigger on clock skew.
    case(
        (
            (moderation_actions.c.status == "active") & _in_force(),
            True,
        ),
        else_=False,
    ).label("is_active"),
)

# * Names of the two unique constraints that can reject an insert.
CONSTRAINT_EXTERNAL_REF: str = "uq_moderation_actions_external_ref"
CONSTRAINT_ACTIVE_USER: str = "uq_moderation_actions_active_ban"

# * The metadata keys the helpers read back from the decision.
META_DURATION = "duration_str"
META_UPDATE_COUNT = "update_count"
META_REVIEW_MESSAGE = "review_message_id"
META_REVIEW_TIMESTAMP = "review_timestamp"
META_PREVIOUS_PROOF = "previous_proof_message_id"
META_PREVIOUS_LOG = "previous_log_message_id"
META_APPEAL_LINK = "appeal_link"

# * The metadata is a JSONB object. The review slot is one key of it, so
# * a write has to merge into the existing object instead of replacing
# * it: replacing drops the keys another writer added in the meantime.
_METADATA = moderation_actions.c.metadata

# * Name of the bound parameter that carries the JSONB patch.
_PATCH_BIND = "review_patch"


def _slot_is_free() -> ColumnElement[bool]:
    """Return the condition that the review slot of the row is free.

    A missing key and a key holding null both read as free, so the
    condition is expressed on the extracted value rather than on the
    presence of the key.
    """
    return _METADATA[META_REVIEW_MESSAGE].astext.is_(None)


def _slot_holds(msg_id: int) -> ColumnElement[bool]:
    """Return the condition that the review slot holds *msg_id*."""
    return _METADATA[META_REVIEW_MESSAGE].astext == str(msg_id)


def _merge_metadata(patch: str) -> ColumnElement[Any]:
    """Return the expression that merges the JSONB *patch* into the metadata.

    The merge happens in the database, so a concurrent write to another
    key survives the update.
    """
    return _METADATA.op("||")(cast(bindparam(_PATCH_BIND, patch), JSONB))


def _drop_review_keys() -> ColumnElement[Any]:
    """Return the expression that removes the review keys from the metadata."""
    return _METADATA.op("-")(META_REVIEW_MESSAGE).op("-")(META_REVIEW_TIMESTAMP)
