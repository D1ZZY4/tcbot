# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The runner log scrubber masks secrets and deployment identifiers."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scrub_log.py"


def _load_scrubber() -> ModuleType:
    spec = importlib.util.spec_from_file_location("tcbot_scrub_log", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def scrub(monkeypatch: pytest.MonkeyPatch):
    """Load the scrubber with fake deployment values in the environment."""
    monkeypatch.setenv("BOT_TOKEN", "1234567890:faketokenvalue-for-test")
    monkeypatch.setenv("OWNER_ID", "123456789")
    monkeypatch.setenv("MAIN_GROUP", "-1001234567890")
    monkeypatch.setenv("LOGS", "-1001234567890/77")
    monkeypatch.setenv("PROOFS", "-1009876543210")
    return _load_scrubber().scrub


def test_scrub_masks_exact_secret_values(scrub) -> None:
    text = "token 1234567890:faketokenvalue-for-test end"
    assert scrub(text) == "token [REDACTED] end"


def test_scrub_masks_owner_and_chat_identifiers(scrub) -> None:
    text = "owner 123456789 group -1001234567890 proofs -1009876543210"
    result = scrub(text)
    assert "123456789" not in result
    assert "-1001234567890" not in result
    assert "-1009876543210" not in result
    assert result.count("[REDACTED]") == 3


def test_scrub_masks_chat_id_inside_thread_composite(scrub) -> None:
    # * The configured composite value is replaced whole, destination and
    # * thread together.
    result = scrub("dest -1001234567890/77 set")
    assert result == "dest [REDACTED] set"


def test_scrub_leaves_short_values_alone(scrub) -> None:
    result = scrub("ordinary 12345 text")
    assert result == "ordinary 12345 text"


def test_scrub_masks_a_six_digit_owner_id(scrub, monkeypatch) -> None:
    """A short real account id still must not ship in the public artifact."""
    monkeypatch.setenv("OWNER_ID", "123456")
    assert scrub("owner 123456 escalated") == "owner [REDACTED] escalated"
    # * The thread segment of a destination stays readable: two digits
    # * cannot be scrubbed without mangling every ordinary number.
    assert scrub("thread 77 here") == "thread 77 here"
