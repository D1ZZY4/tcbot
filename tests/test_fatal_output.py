# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Fatal startup banner: fully colored stderr output with stage and traceback."""

from __future__ import annotations

from typing import Any

import pytest

from tcbot import __main__ as main_mod
from tcbot.__main__ import _print_fatal


def test_fatal_banner_colored(capsys: Any) -> None:
    try:
        raise RuntimeError("boom")
    except RuntimeError as exc:
        _print_fatal("unit-test", exc)
    err = capsys.readouterr().err
    assert "\033[" in err
    assert "FATAL STARTUP ERROR" in err
    assert "unit-test" in err
    assert "RuntimeError" in err
    assert "Traceback" in err


class _BrokenConfig:
    """A config whose first read fails, as it does for a missing secret."""

    @property
    def log_level(self) -> int:
        raise RuntimeError("PROOFS is required but not set.")


def test_config_failure_names_the_configuration_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing setting must not be reported as a logging failure."""
    recorded: dict[str, object] = {}

    def capture(stage: str, exc: BaseException) -> None:
        recorded["stage"] = stage
        recorded["exc"] = exc

    monkeypatch.setattr(main_mod, "cfg", _BrokenConfig())
    monkeypatch.setattr(main_mod, "_print_fatal", capture)
    with pytest.raises(SystemExit):
        main_mod.main()
    assert recorded["stage"] == "configuration"
    assert isinstance(recorded["exc"], RuntimeError)
