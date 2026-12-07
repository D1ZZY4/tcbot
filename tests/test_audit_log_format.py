# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Audit logs render their fields as headerless label/value rich tables."""

from __future__ import annotations

from datetime import UTC, datetime

from tcbot.modules.helper.identity import Person
from tcbot.modules.helper.logs import appeals as appeal_logs
from tcbot.modules.helper.logs import bans as ban_logs
from tcbot.modules.helper.logs import proof as proof_logs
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
from tcbot.modules.helper.logs.roles import (
    demoted,
    ownership_transferred,
    promoted,
)
from tcbot.modules.helper.menus import replies
from tcbot.utils.time_and_date import utc_now


def _samples() -> dict[str, str]:
    """Build one message from every audit-log builder that posts to the log channel."""
    ts = utc_now()
    return {
        "ban": ban_logs.ban_log(1, "Ann", 2, "Bob", "spam", "ban-1", ts),
        "ban_update": ban_logs.ban_update_log(
            1, "Ann", 2, "Bob", 3, "Cid", "spam", "ban-1", ts
        ),
        "mute": mute_log(1, "Ann", 2, "Bob", "spam", "1h"),
        "unmute": unmute_log(1, "Ann", 2, "Bob"),
        "kick": kick_log(1, "Ann", 2, "Bob", "spam", -100, "Group"),
        "resetwarns": resetwarns_log(1, "Ann", 2, "Bob", 3, -100, "Group"),
        "warn": warn_log(1, "Ann", 2, "Bob", "spam", 2, 3, -100, "Group"),
        "unwarn": unwarn_log(1, "Ann", 2, "Bob", 1, 3, -100, "Group"),
        "unban": ban_logs.unban_log(1, "Ann", 2, "Bob", "ban-1", "appeal"),
        "appeal_received": appeal_logs.appeal_received_log(
            1, "Ann", "ban-1", "https://t.me/c/1/2"
        ),
        "appeal_submitted": appeal_logs.appeal_submitted_log(
            1, "Ann", "ban-1", "https://t.me/c/1/2"
        ),
        "appeal_approved": appeal_logs.appeal_approved_edit(
            1, "Ann", 2, "Bob", "ban-1", "", ts
        ),
        "appeal_rejected": appeal_logs.appeal_rejected_edit(
            1, "Ann", 2, "Bob", "ban-1", "", ts
        ),
        "appeal_unban": appeal_logs.appeal_unban_log(1, "Ann", 2, "Bob", "ban-1"),
        "promoted": promoted(1, "Ann", "moderator", 2, "Bob"),
        "demoted": demoted(1, "Ann", "moderator", 2, "Bob"),
        "ownership": ownership_transferred(1, "Ann", 2, "Bob"),
        "promote_request": promote_request_log(1, "Ann", "ann", "req-1"),
        "promote_approved": promote_approved_log(1, "Ann", 2, "Bob", "req-1"),
        "promote_rejected": promote_rejected_log(1, "Ann", 2, "Bob", "req-1"),
        "group_connected": group_connected_log(-100, "Group", 2, "Bob", "group"),
        "group_rejected": group_connection_rejected_log(-100, "Group", 2, "Bob"),
        "group_disconnected": group_disconnected_log(-100, "Group", 2, "Bob"),
        "group_bot_removed": group_bot_removed_log(-100, "Group"),
    }


def test_every_audit_log_groups_fields_into_one_headerless_table_per_section() -> None:
    """The bold label is the column heading; the header row is never repeated."""
    for name, text in _samples().items():
        assert "<table bordered striped compact>" in text, name
        assert "<th>" not in text, name
        assert "<ul>" not in text, name
        assert "\n<b>" not in text, name


def test_promoted_log_keeps_inline_markup_inside_the_table() -> None:
    """Mentions, code IDs, and the date stay usable inside table cells."""
    text = promoted(42, "tompearlgaming123", "moderator", 7, "Dizzy")

    assert (
        '<td><b>User</b></td><td><tg-button type="url" url="tg://user?id=42">' in text
    )
    assert "<td><b>User ID</b></td><td><code>42</code></td>" in text
    assert "<td><b>Role</b></td><td>Moderator</td>" in text
    assert "<td><b>Promoted by</b></td><td><tg-button" in text
    assert "<td><b>Promoted by ID</b></td><td><code>7</code></td>" in text
    assert "<td><b>Date</b></td><td>" in text
    assert "<hr/>" in text


def test_date_and_time_are_separate_fields_naming_their_event() -> None:
    """A log never joins the date and clock time, and the pair names its event."""
    text = ban_logs.ban_log(1, "Ann", 2, "Bob", "spam", "ban-1")
    assert "<td><b>Commit date</b></td><td>" in text
    assert "<td><b>Commit time</b></td><td>" in text
    assert "UTC" in text
    assert " | " not in text


def test_an_unknown_name_never_becomes_the_nickname() -> None:
    """The person row shows the fallback; the ID keeps its own row."""
    text = ban_logs.ban_log(8847027087, "8847027087", 2, "Bob", "spam", "ban-1")

    assert ">Unknown user</tg-button>" in text
    assert "<td><b>User ID</b></td><td><code>8847027087</code></td>" in text
    assert ">8847027087</tg-button>" not in text


def test_an_actor_row_keeps_the_numeric_identity() -> None:
    """A placeholder actor name must not lose the moderator's ID."""
    text = mute_log(1, "Ann", 77, "77", "spam", "1h")

    assert ">Unknown user</tg-button>" in text
    assert "<td><b>Admin ID</b></td><td><code>77</code></td>" in text


def test_proof_metadata_is_a_rich_table_below_the_slideshow() -> None:
    """Proof metadata is a label/value table with separate date and time rows."""
    ts = datetime(2026, 11, 22, 15, 27, tzinfo=UTC)
    caption = proof_logs.proof_caption_new(Person(1, "Ann"), Person(2, "Bob"), ts)
    assert caption.startswith("<table bordered striped compact>")
    assert "<td><b>User</b></td><td><tg-button" in caption
    assert "<td><b>User ID</b></td><td><code>1</code></td>" in caption
    assert "<td><b>Commit date</b></td><td>22-11-2026</td>" in caption
    assert "<td><b>Commit time</b></td><td>15:27 UTC</td>" in caption
    assert " | " not in caption
    assert "<figcaption>" not in caption


def test_proof_metadata_never_uses_a_numeric_admin_as_a_name() -> None:
    """The proof table has an ID row; the name row is not a second ID."""
    ts = datetime(2026, 11, 22, 15, 27, tzinfo=UTC)
    caption = proof_logs.proof_caption_new(Person(1), Person(2, "2"), ts)

    assert ">Unknown user</tg-button>" in caption
    assert "<td><b>Admin ID</b></td><td><code>2</code></td>" in caption


def test_untrusted_reason_stays_escaped_in_the_table() -> None:
    """A rich table does not weaken the escaping applied to user input."""
    text = ban_logs.ban_log(1, "Ann", 2, "Bob", "<script>x</script>", "ban-1")

    assert "&lt;script&gt;x&lt;/script&gt;" in text
    assert "<script>" not in text


def test_a_blank_reason_renders_the_fallback_instead_of_an_empty_cell() -> None:
    """A skipped reason is stored empty; readers supply the wording."""
    text = ban_logs.ban_log(1, "Ann", 2, "Bob", "", "ban-1")

    assert "<td><b>Reason</b></td><td>No reason provided</td>" in text


def test_display_reason_localizes_the_blank_fallback() -> None:
    """The stored blank renders per reader locale, never as persisted text."""
    assert replies.display_reason("", "en-US") == "No reason provided"
    assert replies.display_reason("   ", "id-ID") == "Tanpa alasan"
    assert replies.display_reason("spam", "id-ID") == "spam"


def test_pending_review_is_a_status_field_not_free_prose() -> None:
    """The review state belongs to the card's field grid, not a loose paragraph."""
    text = appeal_logs.appeal_received_log(1, "Ann", "ban-1", "")

    assert "<table bordered striped compact>" in text
    assert "<td><b>Status</b></td><td>Pending review</td>" in text
    assert "<p>This appeal is pending review.</p>" not in text
    assert "<ul>" not in text


def test_review_card_shows_the_appeal_text_when_the_forward_failed() -> None:
    """A failed forward must not leave reviewers with 'Appeal: N/A'."""
    text = appeal_logs.appeal_received_log(
        1, "Ann", "ban-1", "", appeal_excerpt="please reconsider"
    )

    assert "please reconsider" in text
    assert "<blockquote>please reconsider</blockquote>" in text
    assert "N/A" not in text

    # * A working link does not hide the member's words from the reviewers.
    with_link = appeal_logs.appeal_received_log(
        1, "Ann", "ban-1", "https://t.me/c/1/2", appeal_excerpt="please reconsider"
    )
    assert "https://t.me/c/1/2" in with_link
    assert "please reconsider" in with_link

    escaped = appeal_logs.appeal_received_log(
        1, "Ann", "ban-1", "", appeal_excerpt="<script>x</script>"
    )
    assert "<script>" not in escaped
    assert "&lt;script&gt;" in escaped
