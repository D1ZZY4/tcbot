# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Layering contract: the shared layers stay below the domain layers.

The repository is a modular monolith with three layers under the command
handlers:

    tcbot/modules/*.py        command handlers
    tcbot/modules/helper/     domain: roles, targets, buttons, flows
    tcbot/workers/            background delivery and recovery
    tcbot/database/           storage
    tcbot/utils/              shared foundation used by both of the above

The dependency direction is what keeps the tree navigable. It is easy to
break by accident, so the direction is pinned here instead of being left
to tribal knowledge.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot import modules as modules_mod
from tcbot.modules import stats as stats_mod
from tcbot.modules.helper.pipelines.errors import report as error_reporter
from tcbot.utils import logger as logger_mod

_TCBOT_ROOT = Path(__file__).resolve().parent.parent / "tcbot"

# * The utils package is the shared foundation. The database layer and the
# * helper layer both build on it, so it must not depend on either.
_FORBIDDEN_IN_UTILS = (
    "tcbot.modules",
    "tcbot.database",
    "tcbot.modules.helper.pipelines.errors",
)

# * The storage layer is below the runtime workers and the transport shell.
# * The scheduler receives the worker entry points from startup instead of
# * importing them, so a schema tool or a health-only host does not load the
# * Telegram delivery stack through the database package.
_FORBIDDEN_IN_DATABASE = (
    "tcbot.modules",
    "tcbot.workers",
    "tcbot.alive",
    "tcbot.modules.helper.pipelines.errors",
)

# * Hard per-module line budget from the project rules. A module that
# * reaches it is split into a same-named package with focused submodules.
_FILE_BUDGET_LINES = 1000


def _command_modules(root: Path = _TCBOT_ROOT) -> set[str]:
    """Return the import paths of the command modules under ``tcbot/modules``.

    The helper package lives under the same parent but is shared code, so
    it is excluded: only the command handlers count as the layer above.
    """
    modules_dir = root / "modules"
    names: set[str] = set()
    for path in modules_dir.glob("*.py"):
        if path.name != "__init__.py":
            names.add(f"tcbot.modules.{path.stem}")
    for path in modules_dir.iterdir():
        if path.is_dir() and path.name != "helper" and (path / "__init__.py").is_file():
            names.add(f"tcbot.modules.{path.name}")
    return names


def _imported_names(path: Path, root: Path = _TCBOT_ROOT) -> set[str]:
    """Return every absolute module name imported by *path*.

    Relative imports are resolved against the package that holds the file
    and rendered as dotted names, so a sibling import inside
    ``tcbot/utils`` is reported as ``tcbot.utils.<name>`` and a relative
    import that reaches across a layer boundary is reported the same way
    an absolute one is.

    *root* is the package directory the dotted names are relative to; the
    tests point it at a temporary tree so they never write into the
    source tree.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    package = root
    for part in path.relative_to(root).parts[:-1]:
        package = package / part
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package
                for _ in range(node.level - 1):
                    base = base.parent
                # * ``base`` is a path; the dotted name is what the layer
                # * rules compare against.
                target = ".".join(base.relative_to(root.parent).parts)
                if node.module:
                    target = f"{target}.{node.module}"
                names.add(target)
                names.update(f"{target}.{alias.name}" for alias in node.names)
                continue
            if node.module:
                names.add(node.module)
                names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


# * The i18n engine renders rich HTML with the leaf formatting modules. Those
# * imports are lazy (inside helper functions) to avoid a cycle, and the rich
# * modules are the single source of truth for the HTML shapes, including the
# * divider and the bulleted-list tags.
_I18N_RICH_LEAVES = (
    "tcbot.modules.helper.rich.button",
    "tcbot.modules.helper.rich.style",
    "tcbot.modules.helper.rich.formats",
    "tcbot.modules.helper.rich.link",
    "tcbot.modules.helper.rich.list",
)


# * The error-type registry is a dependency leaf: it imports only Kurigram
# * error classes and defines no runtime behavior. Lower layers may import it
# * without loading the Telegram delivery stack the layer rule guards against.
_ERROR_TYPES_LEAF = ("tcbot.modules.helper.pipelines.errors.exceptions",)


def _offenders(root: Path, forbidden: tuple[str, ...]) -> list[str]:
    """Return one report line per import that breaks the layer boundary."""
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        allowed = _I18N_RICH_LEAVES if path.name == "i18n.py" else ()
        allowed = (*allowed, *_ERROR_TYPES_LEAF)
        found.extend(
            f"{path.relative_to(_TCBOT_ROOT)} imports {name}"
            for name in _imported_names(path)
            if name.startswith(forbidden) and not name.startswith(allowed)
        )
    return found


def _command_import_offenders(root: Path) -> list[str]:
    """Return the imports that reach from *root* into a command module."""
    commands = _command_modules()
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        found.extend(
            f"{path.relative_to(_TCBOT_ROOT)} imports {name}"
            for name in _imported_names(path)
            if name in commands or any(name.startswith(f"{cmd}.") for cmd in commands)
        )
    return found


def _report(offenders: list[str]) -> str:
    """Render the offender list, capped so the failure stays readable."""
    shown = "\n  ".join(offenders[:10])
    extra = len(offenders) - 10
    tail = f"\n  ... and {extra} more" if extra > 0 else ""
    return f"\n  {shown}{tail}"


def _probe_tree(tmp_path: Path, source: str) -> Path:
    """Return a temporary package root holding *source* as a helper module.

    The probe lives in a temporary tree, never in the source tree, so the
    test cannot race with a parallel run that walks the real files.
    """
    root = tmp_path / "tcbot"
    helper = root / "modules" / "helper"
    helper.mkdir(parents=True)
    (root / "modules" / "bans.py").write_text("", encoding="utf-8")
    probe = helper / "probe.py"
    probe.write_text(source, encoding="utf-8")
    return root


def test_relative_imports_resolve_to_dotted_names(tmp_path: Path) -> None:
    """A relative import must be reported as a dotted module name.

    The layer rules compare dotted names. Resolving a relative import to a
    filesystem path made every relative import look like an unrelated
    absolute one, so a helper could reach into a command module with
    ``from ..bans import ...`` without the rule noticing.
    """
    root = _probe_tree(tmp_path, "from ..bans import cmd_ban\n")
    names = _imported_names(root / "modules" / "helper" / "probe.py", root)
    assert "tcbot.modules.bans" in names
    assert "tcbot.modules.bans.cmd_ban" in names


def test_a_helper_cannot_reach_a_command_module_through_a_relative_import(
    tmp_path: Path,
) -> None:
    """The helper rule must catch the relative form of the same import."""
    root = _probe_tree(tmp_path, "from ..bans import cmd_ban\n")
    probe = root / "modules" / "helper" / "probe.py"
    commands = _command_modules(root)
    offenders = [
        name
        for name in _imported_names(probe, root)
        if name in commands or any(name.startswith(f"{cmd}.") for cmd in commands)
    ]
    assert any("tcbot.modules.bans" in name for name in offenders)


def test_utils_stays_below_the_database_and_helper_layers() -> None:
    """The shared foundation must not depend on the layers built on it.

    A ``utils`` module that imported a database helper or a command module
    would turn the foundation into a peer of its own consumers, and the
    import cycle would only show up at runtime. The error reporter lives
    above the utils layer too, so it may not be imported from there
    either; it registers a sink with the logger instead.
    """
    offenders = _offenders(_TCBOT_ROOT / "utils", _FORBIDDEN_IN_UTILS)
    assert not offenders, "utils must not import the domain layers:" + _report(
        offenders
    )


def test_the_error_reporter_registers_its_sink_with_the_logger() -> None:
    """The reporter must reach the logger through the sink, not an import.

    The logger lives in the utils layer, so it cannot import the reporter
    back. The reporter registers a shipping coroutine instead, and that
    registration is what connects an error record to the error channel.
    """

    class _FakeBot:
        async def send_message(self, *a: Any, **k: Any) -> Any:
            return type("M", (), {"message_id": 1})()

    error_reporter.attach(_FakeBot(), -100123, 7)  # type: ignore[arg-type]
    try:
        assert logger_mod._record_sink is not None
    finally:
        logger_mod.set_record_sink(None)


def test_helper_stays_below_the_command_modules() -> None:
    """The shared helper layer must not import a command module back.

    A helper that reached into ``tcbot.modules.bans`` would close a cycle
    between the handler and the code it delegates to.
    """
    offenders = _command_import_offenders(_TCBOT_ROOT / "modules" / "helper")
    assert not offenders, "helper must not import a command module:" + _report(
        offenders
    )


def test_database_stays_below_the_command_modules() -> None:
    """The storage layer must not import a command module back.

    The scheduler injects its enforcement runner from startup for exactly
    this reason: the database package never reaches into a handler.
    """
    offenders = _command_import_offenders(_TCBOT_ROOT / "database")
    assert not offenders, "database must not import a command module:" + _report(
        offenders
    )


def test_database_stays_below_the_runtime_workers() -> None:
    """The storage layer must not import the workers or the transport shell.

    The scheduler takes the enforcement and notification entry points as
    arguments, so importing the database package for a schema tool or the
    health endpoint does not pull in Telegram delivery code.
    """
    offenders = _offenders(_TCBOT_ROOT / "database", _FORBIDDEN_IN_DATABASE)
    assert not offenders, "database must not import runtime workers:" + _report(
        offenders
    )


def test_workers_do_not_import_command_modules() -> None:
    """A worker owns background delivery, not a command handler."""
    offenders = _command_import_offenders(_TCBOT_ROOT / "workers")
    assert not offenders, "workers must not import a command module:" + _report(
        offenders
    )


def test_workers_do_not_import_conversation_flows() -> None:
    """A worker must not enter a conversation state machine or executor.

    Workers may import shared action helpers such as ``demote_actions`` and the
    error exception leaf, but not the conversation, executor, step, or panel
    modules that own a user-facing flow. The previous layering test claimed
    this guarantee while checking only command modules.
    """
    pipelines = _TCBOT_ROOT / "modules" / "helper" / "pipelines"
    flows = {
        f"tcbot.modules.helper.pipelines.{path.stem}"
        for path in pipelines.rglob("*.py")
        if path.stem.endswith(("_conversation", "_executor", "_steps", "_panels"))
    }
    offenders: list[str] = []
    for path in sorted((_TCBOT_ROOT / "workers").rglob("*.py")):
        offenders.extend(
            f"{path.relative_to(_TCBOT_ROOT)} imports {name}"
            for name in _imported_names(path)
            if name in flows or any(name.startswith(f"{flow}.") for flow in flows)
        )
    assert not offenders, "workers must not import a conversation flow:" + _report(
        offenders
    )


def test_telegram_primitives_do_not_import_worker_orchestration() -> None:
    """The shared member primitives stay below the worker that orchestrates them."""
    names = _imported_names(_TCBOT_ROOT / "telegram_actions.py")
    assert not any(name.startswith("tcbot.workers") for name in names)


def test_a_command_module_does_not_import_another() -> None:
    """Command modules must not reach into each other.

    Two command modules importing each other is a cycle in the making:
    the shared code they both need belongs in the helper layer, where
    both can reach it without depending on each other. It also breaks
    ``MODULES_NO_LOAD``: the filter stops a module from registering its
    handlers, but the import still pulls it in.
    """
    modules_dir = _TCBOT_ROOT / "modules"
    commands = _command_modules()
    offenders: list[str] = []
    for path in sorted(modules_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        self_name = f"tcbot.modules.{path.stem}"
        for name in _imported_names(path):
            if name == self_name:
                continue
            # * A command module imported by name, or one of its members.
            if name in commands or any(name.startswith(f"{cmd}.") for cmd in commands):
                offenders.append(f"{path.name} imports {name}")
    assert not offenders, "command modules must not import each other:" + _report(
        offenders
    )


def test_no_module_exceeds_the_file_budget() -> None:
    """Every module stays inside the documented 1000-line budget.

    The budget is a hard limit in the project rules. Leaving it to
    discipline let two modules reach 90 percent of it, so it is checked
    here instead. A module that grows past the budget is split into a
    same-named package with focused submodules.
    """
    oversized: list[str] = []
    for path in sorted(_TCBOT_ROOT.rglob("*.py")):
        line_count = len(path.read_text(encoding="utf-8").splitlines())
        if line_count > _FILE_BUDGET_LINES:
            oversized.append(
                f"{path.relative_to(_TCBOT_ROOT.parent)}: {line_count} lines"
            )
    assert not oversized, "modules over the file budget:" + _report(oversized)


def test_every_python_file_starts_with_the_project_header() -> None:
    """Every Python file carries the copyright header before its docstring.

    The rule is repository-wide: the runtime package, the operator
    scripts, the tests, and the Alembic environment all start with the
    same three lines. A file without them appeared only because nothing
    checked it.
    """
    project_root = _TCBOT_ROOT.parent
    roots = (
        _TCBOT_ROOT,
        project_root / "scripts",
        project_root / "tests",
        project_root / "alembic",
    )
    missing: list[str] = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            head = path.read_text(encoding="utf-8").splitlines()[:4]
            if not any(line.startswith("# © Copyright") for line in head):
                missing.append(str(path.relative_to(project_root)))
    assert not missing, "files without the project header:" + _report(missing)


def test_no_command_module_uses_the_builtin_command_handler() -> None:
    """A framework default command filter would drop '!' and '.' commands."""
    offenders: list[str] = []
    for path in sorted((_TCBOT_ROOT / "modules").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        uses_handler = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "CommandHandler"
            for node in ast.walk(tree)
        )
        if uses_handler:
            offenders.append(path.name)
    assert not offenders, "built-in CommandHandler in:" + _report(offenders)


def test_an_unknown_no_load_name_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A typo must not leave a module enabled while looking disabled."""
    monkeypatch.setattr(
        modules_mod,
        "cfg",
        SimpleNamespace(modules_load=(), modules_no_load=("netspeeed",)),
    )
    with pytest.raises(SystemExit):
        modules_mod._filter_modules(["netspeed"])


def test_no_load_name_outside_an_allowlist_is_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real module excluded by MODULES_LOAD is not a MODULES_NO_LOAD typo.

    The denylist has no effect when an allowlist is active, so a valid name
    outside that allowlist must not fail boot. Validating against the
    allowlist-filtered set would reject it as unknown.
    """
    monkeypatch.setattr(
        modules_mod,
        "cfg",
        SimpleNamespace(modules_load=("netspeed",), modules_no_load=("bans",)),
    )
    assert modules_mod._filter_modules(["bans", "netspeed"]) == ["netspeed"]


def test_no_load_typo_is_refused_with_an_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The typo guard still applies when MODULES_LOAD is active."""
    monkeypatch.setattr(
        modules_mod,
        "cfg",
        SimpleNamespace(modules_load=("netspeed",), modules_no_load=("netspeeed",)),
    )
    with pytest.raises(SystemExit):
        modules_mod._filter_modules(["bans", "netspeed"])


def test_stats_search_handler_runs_after_group_zero_conversations() -> None:
    """The free-text search handler must not swallow a /tcwarn reason."""
    assert modules_mod.handler_group(stats_mod._search_input_handler) == 5
    assert all(
        modules_mod.handler_group(h) == 0
        for h in modules_mod.get_handlers()
        if h is not stats_mod._search_input_handler
    )


def test_allowlist_duplicates_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A repeated allowlist name must not register the same handlers twice."""
    monkeypatch.setattr(
        modules_mod,
        "cfg",
        SimpleNamespace(modules_load=("bans", "bans", "netspeed"), modules_no_load=()),
    )
    assert modules_mod._filter_modules(["bans", "netspeed"]) == ["bans", "netspeed"]
