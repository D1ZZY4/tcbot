#!/usr/bin/env python3
# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Fail when a runtime module exceeds the 1000-line file budget.

Shared by CI (lint-ruff) and local validation so both run the identical
check. Reads only, no arguments, no database access.
"""

from __future__ import annotations

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_BUDGET_LINES: int = 1000


def main() -> int:
    """Print every over-budget module and return 1 when any exist."""
    tcbot_root = _ROOT / "tcbot"
    over = [
        (len(path.read_text(encoding="utf-8").splitlines()), path)
        for path in sorted(tcbot_root.rglob("*.py"))
        if "__pycache__" not in path.parts
        and len(path.read_text(encoding="utf-8").splitlines()) > _BUDGET_LINES
    ]
    if over:
        for lines, path in over:
            print(f"{lines} {path.relative_to(_ROOT)}")
        return 1
    print("file-size budget OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
