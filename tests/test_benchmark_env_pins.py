# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The benchmark workspace pins the same configuration surface as tests."""

from __future__ import annotations

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def _pinned_keys(path: Path) -> set[str]:
    """Return the env keys pinned by one dummy-env tuple literal in *path*."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    keys: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Tuple):
            continue
        if (
            all(
                isinstance(elt, ast.Tuple)
                and len(elt.elts) == 2
                and isinstance(elt.elts[0], ast.Constant)
                and isinstance(elt.elts[0].value, str)
                and isinstance(elt.elts[1], ast.Constant)
                and isinstance(elt.elts[1].value, str)
                for elt in node.elts
            )
            and node.elts
        ):
            keys.update(
                elt.elts[0].value for elt in node.elts if isinstance(elt, ast.Tuple)
            )
    return keys


def test_benchmark_pins_match_the_test_pins() -> None:
    """A key pinned by one surface and inherited by the other is drift."""
    conftest_keys = _pinned_keys(_ROOT / "tests" / "conftest.py")
    benchmark_keys = _pinned_keys(_ROOT / "benchmarks" / "__init__.py")

    assert conftest_keys
    assert benchmark_keys == conftest_keys
