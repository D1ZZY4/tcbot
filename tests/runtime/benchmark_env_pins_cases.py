# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The benchmark workspace pins the same configuration surface as tests."""

from __future__ import annotations

import ast
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]

# * Keys config.env.example carries that Configs.load never reads: the two
# * service-gated test URLs (read directly by the integration fixtures, so
# * the hermetic surfaces deliberately leave them unpinned) and the three
# * Compose-only PostgreSQL settings.
_UNPINNED_EXAMPLE_KEYS: frozenset[str] = frozenset(
    {
        "TCBOT_TEST_DATABASE_URL",
        "TCBOT_TEST_REDIS_URL",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
    }
)
_ENV_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]+\Z")
_EXAMPLE_KEY_RE = re.compile(r"^([A-Z][A-Z0-9_]*)\s*=", re.MULTILINE)


def _pinned_pairs(path: Path) -> dict[str, str]:
    """Return the (key, value) dummy-env pairs one tuple literal in *path* pins."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    pairs: dict[str, str] = {}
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
            for elt in node.elts:
                assert isinstance(elt, ast.Tuple)
                key = elt.elts[0].value
                value = elt.elts[1].value
                # * A duplicate key with a second value must surface instead
                # * of silently overwriting the first pin.
                assert pairs.get(key, value) == value, (
                    f"{path}: conflicting duplicate pin for {key}"
                )
                pairs[key] = value
    return pairs


def _pinned_keys(path: Path) -> set[str]:
    """Return the env keys pinned by one dummy-env tuple literal in *path*."""
    return set(_pinned_pairs(path))


def _config_surface_keys() -> set[str]:
    """Return the env keys ``Configs.load`` reads in ``tcbot/__init__.py``.

    Every environment read names its key as the first positional argument
    of a call (``os.getenv``, ``_required_env``, ``_int_from_env`` and the
    other readers), so the surface is the set of env-shaped string
    constants in call-first-argument position.
    """
    tree = ast.parse((_ROOT / "tcbot" / "__init__.py").read_text(encoding="utf-8"))
    keys: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        first = node.args[0]
        if (
            isinstance(first, ast.Constant)
            and isinstance(first.value, str)
            and _ENV_KEY_RE.fullmatch(first.value)
        ):
            keys.add(first.value)
    return keys


def _example_keys() -> set[str]:
    """Return the runtime keys ``config.env.example`` documents."""
    text = (_ROOT / "config.env.example").read_text(encoding="utf-8")
    return set(_EXAMPLE_KEY_RE.findall(text)) - set(_UNPINNED_EXAMPLE_KEYS)


def test_benchmark_pins_match_the_test_pins() -> None:
    """A key pinned by one surface and inherited by the other is drift."""
    conftest_pairs = _pinned_pairs(_ROOT / "tests" / "conftest.py")
    benchmark_pairs = _pinned_pairs(_ROOT / "benchmarks" / "__init__.py")

    assert conftest_pairs
    assert set(benchmark_pairs) == set(conftest_pairs)
    divergent = sorted(
        key
        for key in conftest_pairs.keys() & benchmark_pairs.keys()
        if benchmark_pairs[key] != conftest_pairs[key]
    )
    assert not divergent, f"pin values diverge for: {', '.join(divergent)}"


def test_both_pin_surfaces_cover_the_config_surface() -> None:
    """An unpinned Configs key would silently adopt deployment values.

    ``Configs.load`` reads ``config.env`` without override, so a key the
    pinned surfaces miss inherits the deployment value on a developer
    machine while CI sees the parser default. Both pin lists must cover
    exactly the keys the loader reads, which the example template lists.
    """
    surface = _config_surface_keys()
    assert surface == _example_keys()
    assert _pinned_keys(_ROOT / "tests" / "conftest.py") == surface
    assert _pinned_keys(_ROOT / "benchmarks" / "__init__.py") == surface
