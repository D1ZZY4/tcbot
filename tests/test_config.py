# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Runtime configuration parsing and the primary-group contract."""

from __future__ import annotations

import dataclasses
import logging
import re
from pathlib import Path

import pytest

from tcbot import (
    DB_SCHEMAS,
    Configs,
    _db_schema_from_env,
    _int_from_env,
    _parse_decimal,
    _parse_log_level,
    cfg,
    parse_chat_id,
    parse_list,
    parse_port,
)


def _load(monkeypatch: pytest.MonkeyPatch, **env: str) -> Configs:
    """Load a fresh Configs with *env* applied over the required defaults."""
    base: dict[str, str] = {
        "BOT_TOKEN": "000000:dummy-token-for-lint000000000000000",
        "DATABASE_URL": "postgresql://localhost:5432/tcbot",
        "OWNER_ID": "1",
        "PROOFS": "-1000000000001",
    }
    base.update(env)
    for key in (
        "MAIN_GROUP",
        "MAIN_CHANNEL",
        "LOGS",
        "LOGS_ERRORS",
        "APPEALS",
        "PORT",
        "BIND_HOST",
        "PG_CRON_ENABLED",
        "PREFIXES",
        "REDIS_URL",
        "COMMUNITY_NAME",
        "MTPROTO_SESSION",
        "SENTRY_DSN",
        "API_ID",
        "API_HASH",
        "LOG_LEVEL",
        "KURIGRAM_WORKERS",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in base.items():
        monkeypatch.setenv(key, value)
    return Configs.load(env_file="does-not-exist.env")


@pytest.mark.parametrize("schema", sorted(DB_SCHEMAS))
def test_owned_schemas_are_accepted(
    monkeypatch: pytest.MonkeyPatch, schema: str
) -> None:
    monkeypatch.setenv("DB_SCHEMA", schema)
    assert _db_schema_from_env() == schema


def test_an_unknown_schema_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A misspelled schema must never silently select the deployment schema."""
    monkeypatch.setenv("DB_SCHEMA", "publik")
    with pytest.raises(ValueError, match="Invalid DB_SCHEMA"):
        _db_schema_from_env()


def test_is_primary_group_matches_negative_group_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telegram group ids are negative; the primary group must still match."""
    loaded = _load(monkeypatch, MAIN_GROUP="-1003872207988")
    assert loaded.main_group == -1003872207988
    assert loaded.is_primary_group(-1003872207988) is True
    assert loaded.is_primary_group(-1009999999999) is False


def test_is_primary_group_rejects_unset_sentinel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``0`` means unconfigured; it must never match a real chat."""
    loaded = _load(monkeypatch)
    assert loaded.main_group == 0
    assert loaded.is_primary_group(0) is False
    assert loaded.is_primary_group(-1001234567890) is False
    assert loaded.is_primary_group(None) is False


def test_is_primary_group_requires_configured_main_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured chat never matches when MAIN_GROUP is unset."""
    loaded = _load(monkeypatch)
    assert loaded.is_primary_group(-1001234567890) is False


def test_positive_main_group_is_treated_as_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user id is not a group: a positive MAIN_GROUP must never match."""
    loaded = _load(monkeypatch, MAIN_GROUP="123456789")
    assert loaded.main_group == 0
    assert loaded.is_primary_group(123456789) is False


def test_chat_destinations_parse_into_chat_thread_pairs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Log, proof, error, and appeal destinations resolve to (chat, thread)."""
    loaded = _load(
        monkeypatch,
        LOGS="-1001111111111/7",
        LOGS_ERRORS="-1002222222222",
        APPEALS="-1003333333333/9",
        PROOFS="-1004444444444",
    )
    assert loaded.logs == (-1001111111111, 7)
    assert loaded.logs_errors == (-1002222222222, None)
    assert loaded.appeals == (-1003333333333, 9)
    assert loaded.proofs == (-1004444444444, None)


def test_proofs_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ban needs an evidence destination, so boot refuses an empty value."""
    with pytest.raises(RuntimeError, match="PROOFS is required"):
        _load(monkeypatch, PROOFS="  ")
    with pytest.raises(RuntimeError, match="PROOFS is required"):
        _load(monkeypatch, PROOFS="not-a-chat")
    # * A positive id names a user, not a chat that can hold evidence.
    with pytest.raises(RuntimeError, match="PROOFS is required"):
        _load(monkeypatch, PROOFS="123456789")


def test_invalid_chat_id_falls_back_to_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A malformed destination resolves to the unset sentinel, not a crash."""
    loaded = _load(monkeypatch, LOGS="not-a-chat")
    assert loaded.logs == (0, None)


def test_a_positive_log_or_appeal_destination_is_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user DM cannot hold the federation audit or appeal record."""
    loaded = _load(monkeypatch, LOGS="123456789", APPEALS="987654321")
    assert loaded.logs == (0, None)
    assert loaded.appeals == (0, None)


def test_an_error_dm_drops_a_forum_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user DM has no forum topic; the thread must not reach Telegram."""
    loaded = _load(monkeypatch, LOGS_ERRORS="123456789/7")
    assert loaded.logs_errors == (123456789, None)


def test_non_positive_thread_id_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telegram rejects thread id 0, so the destination keeps its chat only."""
    loaded = _load(monkeypatch, LOGS="-1001111111111/0")
    assert loaded.logs == (-1001111111111, None)


@pytest.mark.parametrize("raw", ["-1001111111111/abc", "-1001111111111/42/99"])
def test_malformed_thread_keeps_the_chat(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """A bad thread segment must not disable an otherwise valid chat ID."""
    loaded = _load(monkeypatch, LOGS=raw)
    assert loaded.logs == (-1001111111111, None)


def test_port_falls_back_to_default_for_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unusable PORT never reaches the keep-alive server."""
    # * "auto" is not a setting: Compose maps the raw value into its port
    # * mapping, so it must fall back here instead of being documented as valid.
    assert _load(monkeypatch, PORT="auto").port == 5000
    assert _load(monkeypatch, PORT="70000").port == 5000
    assert _load(monkeypatch, PORT="not-a-port").port == 5000
    assert _load(monkeypatch, PORT="8080").port == 8080


def test_python_only_numeric_spellings_are_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operator values are plain decimals, not Python numeric literals.

    int() would silently accept an underscore or a leading plus, so a typo
    could become the federation Owner or disagree with Compose's raw PORT.
    """
    # * Use values that differ from the fallback: 5000 would pass even when
    # * the spelling was accepted, because 5000 is also the invalid default.
    assert parse_port("8_080") == 5000
    assert parse_port("+8080") == 5000
    assert parse_chat_id("1_000") == (0, None)
    assert _load(monkeypatch, KURIGRAM_WORKERS="1_6").kurigram_workers == 0
    with pytest.raises(RuntimeError, match="OWNER_ID is required"):
        _load(monkeypatch, OWNER_ID="1_000")


def test_expiry_day_values_are_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unrepresentable deadline must fall back instead of breaking a warn."""
    assert _load(monkeypatch, WARN_EXPIRY_DAYS="3000000").warn_expiry_days == 0
    assert (
        _load(
            monkeypatch, PROMOTION_REQUEST_TTL_DAYS="3000000"
        ).promotion_request_ttl_days
        == 7
    )
    assert _load(monkeypatch, WARN_EXPIRY_DAYS="365000").warn_expiry_days == 365000


def test_overlong_decimal_falls_back_instead_of_crashing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A value past Python's integer digit limit is invalid, not fatal."""
    assert _parse_decimal("9" * 5000) is None
    with pytest.raises(RuntimeError, match="OWNER_ID is required"):
        _load(monkeypatch, OWNER_ID="9" * 5000)


def test_a_malformed_bracket_entry_is_not_silently_trimmed() -> None:
    """Only matching outer delimiters may be removed from a CSV fallback."""
    assert parse_list("a]") == ["a]"]
    assert parse_list("[a") == ["[a"]
    # * A mismatched pair must not be normalised into a usable entry: an
    # * INFRA_CHAT_IDS typo must never silently become a negative chat id.
    assert parse_list("[-1001)") == ["[-1001)"]
    assert parse_list("(-1001]") == ["(-1001]"]
    assert parse_list("{-1001)") == ["{-1001)"]


def test_prefixes_are_immutable_and_defaulted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prefix lists are tuples, so no caller can mutate the shared config."""
    loaded = _load(monkeypatch)
    assert loaded.prefixes == ("/", "!", ".")
    assert _load(monkeypatch, PREFIXES="['!', '?']").prefixes == ("!", "?")


def test_kurigram_worker_override_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit worker count cannot exceed the application's own cap."""
    assert _load(monkeypatch, KURIGRAM_WORKERS="16").kurigram_workers == 16
    assert _load(monkeypatch, KURIGRAM_WORKERS="999").kurigram_workers == 64
    assert _load(monkeypatch, KURIGRAM_WORKERS="bad").kurigram_workers == 0
    assert _load(monkeypatch).kurigram_workers == 0


def test_explicit_zero_workers_is_automatic_without_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The template's documented automatic value is valid, not a mistake."""
    with caplog.at_level(logging.WARNING):
        loaded = _load(monkeypatch, KURIGRAM_WORKERS="0")
    assert loaded.kurigram_workers == 0
    assert "KURIGRAM_WORKERS" not in caplog.text


def test_config_is_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runtime config cannot be mutated after load."""
    loaded = _load(monkeypatch)
    with pytest.raises(dataclasses.FrozenInstanceError):
        loaded.port = 1234  # type: ignore[misc]


def test_dataclasses_replace_keeps_a_usable_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tests rebuild a config through dataclasses.replace without losing fields."""
    loaded = _load(monkeypatch, MAIN_GROUP="-1001234567890")
    patched = dataclasses.replace(loaded, main_group=-1009999999999)
    assert patched.main_group == -1009999999999
    assert patched.bot_token == loaded.bot_token
    assert patched.is_primary_group(-1009999999999) is True


def test_module_level_cfg_exposes_the_parsed_config() -> None:
    """The shared singleton is the parsed Configs instance."""
    assert isinstance(cfg, Configs)
    assert cfg.bot_token
    assert cfg.initial_owner_id > 0
    assert cfg.mtproto_enabled == (cfg.api_id > 0 and bool(cfg.api_hash))


def test_an_empty_optional_setting_uses_its_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exported-but-empty optional variable means unset, not invalid."""
    monkeypatch.setenv("ZZ_EMPTY_INT", "")
    assert _int_from_env("ZZ_EMPTY_INT", 5) == 5
    assert _parse_log_level("") == 20


def test_parse_helpers_keep_their_contract() -> None:
    """The exported parsing helpers keep their documented behaviour."""
    assert parse_list("") == []
    assert parse_list("['a', 'b']") == ["a", "b"]
    assert parse_list("a, b") == ["a", "b"]
    assert parse_port("") == 5000
    assert parse_chat_id("") == (0, None)
    # * A thread cannot be paired with an unset chat.
    assert parse_chat_id("0/5") == (0, None)
    assert parse_chat_id("-100123/5") == (-100123, 5)


def test_parse_list_drops_blank_entries_in_both_forms() -> None:
    """A literal list and CSV form of the same list produce equal output.

    MODULES_LOAD treats an empty string as an invalid module name, so blank
    entries must be discarded however the operator wrote the variable.
    """
    assert parse_list("['bans', '', '  ']") == ["bans"]
    assert parse_list("bans,,") == ["bans"]
    assert parse_list("[1, None, 'bans']") == ["1", "None", "bans"]
    # * Quoted blanks are emptied by the quote strip, so they must be
    # * discarded after it rather than before.
    assert parse_list("'/', ''") == ["/"]
    assert parse_list("['/', '']") == ["/"]


def test_parse_list_accepts_a_tuple_literal() -> None:
    """A tuple keeps its entries so an infrastructure guard stays intact."""
    assert parse_list("('-1001234567890', '-1009876543210')") == [
        "-1001234567890",
        "-1009876543210",
    ]


def test_a_single_parenthesized_scalar_keeps_its_entry() -> None:
    """A lone parenthesized value must not be discarded by the fallback."""
    assert parse_list("('-1001234567890')") == ["-1001234567890"]


def test_parse_list_warns_on_a_scalar_literal(caplog: pytest.LogCaptureFixture) -> None:
    """A scalar cannot name several entries, so its fallback stays visible."""
    assert parse_list("42") == ["42"]
    assert "expected a list literal, got int" in caplog.text


def test_env_fallbacks_use_documented_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blank optional variables fall back to their documented defaults."""
    loaded = _load(monkeypatch, COMMUNITY_NAME="  ")
    assert loaded.community_name == "Bot"
    assert loaded.main_channel == 0


def test_main_channel_accepts_a_channel_and_rejects_a_user_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A negative id is a channel; a positive id names a user and is unset."""
    assert (
        _load(monkeypatch, MAIN_CHANNEL="-1001234567890").main_channel == -1001234567890
    )
    assert _load(monkeypatch, MAIN_CHANNEL="123456789").main_channel == 0


def test_infrastructure_chats_are_recognised_without_forum_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every deployment destination is infrastructure, including thread forms."""
    loaded = _load(
        monkeypatch,
        MAIN_CHANNEL="-1001",
        MAIN_GROUP="-1002",
        PROOFS="-1003",
        LOGS="-1004/7",
        LOGS_ERRORS="-1005",
        APPEALS="-1006",
    )
    for chat_id in (-1001, -1002, -1003, -1004, -1005, -1006):
        assert loaded.is_infrastructure_chat(chat_id) is True
    assert loaded.is_infrastructure_chat(-9999) is False
    assert loaded.is_infrastructure_chat(None) is False


def test_optional_secrets_stay_empty_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unset optional credentials stay empty instead of becoming truthy."""
    loaded = _load(monkeypatch)
    assert loaded.redis_url is None
    assert loaded.sentry_dsn == ""
    assert loaded.api_hash == ""
    assert loaded.bind_host == "0.0.0.0"
    assert loaded.pg_cron_enabled is False


def test_bind_host_and_pg_cron_are_configurable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listener host and the optional database scheduler are settings."""
    loaded = _load(
        monkeypatch,
        BIND_HOST="127.0.0.1",
        PG_CRON_ENABLED="true",
    )
    assert loaded.bind_host == "127.0.0.1"
    assert loaded.pg_cron_enabled is True
    invalid = _load(monkeypatch, PG_CRON_ENABLED="maybe")
    assert invalid.pg_cron_enabled is False


def test_mtproto_session_defaults_when_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blank MTPROTO_SESSION falls back to the shared namespace."""
    assert _load(monkeypatch, MTPROTO_SESSION="  ").mtproto_session == "tcbot_mtproto"


def test_transport_env_does_not_change_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Polling is the only transport; legacy webhook variables are ignored."""
    monkeypatch.setenv("WEBHOOK_URL", "https://bot.example.com/")
    monkeypatch.setenv("WEBHOOK_SECRET", "secret-value")
    monkeypatch.setenv("REPLIT_DEV_DOMAIN", "dev.replit.dev")
    loaded = _load(monkeypatch)
    assert not hasattr(loaded, "webhook_url")
    assert not hasattr(loaded, "webhook_secret")


def _assigned_env_names(path: Path) -> set[str]:
    """Return only the assignment names in a dotenv file, never the values."""
    return {
        match.group(1)
        for line in path.read_text(encoding="utf-8").splitlines()
        if (match := re.match(r"^([A-Z][A-Z0-9_]*)\s*=", line))
    }


def test_local_config_defines_no_removed_variables() -> None:
    """A local config must not keep settings the loader has retired.

    The example template is the documented variable set. A stale key there or
    in a developer's local file silently stops having any effect after a
    transport or configuration removal, which is how the webhook settings
    survived their own removal. Values are deliberately never read.
    """
    root = Path(__file__).resolve().parent.parent
    example = _assigned_env_names(root / "config.env.example")
    assert example, "the example template must define the configuration keys"
    local = root / "config.env"
    # * config.env is gitignored, so a fresh checkout has no local file to
    # * compare. The template itself is still checked above.
    if local.is_file():
        assert _assigned_env_names(local) <= example
