# Contributing to TCF Bot

Thank you for helping improve TCF Bot. Every contribution, from a typo fix
to a new moderation flow, makes the federation safer for thousands of
members. This guide walks you through the whole process: setup, branches,
validation, and pull requests.

> [!NOTE]
> This guide is written for **human contributors**. It assumes you, not an
> assistant, are reading it.
>
> - If you work with AI coding assistants on this repository, **you** are
>   responsible for pointing them at the agent contract first:
>   [`AGENTS.md`](AGENTS.md)
>   and the rules under [`.agents/rules/`](.agents/rules/). Do not let an
>   assistant touch code until it has completed that reading checkpoint.
> - If you **are** an AI agent reading this file, treat it as orientation
>   only. Your working contract is [`AGENTS.md`](AGENTS.md) plus the
>   canonical rules under
>   [`.agents/rules/`](.agents/rules/): complete that
>   reading checkpoint, learn what this project is, and only then change
>   any code.

## Understand the Project First

If you are here to maintain this bot or contribute to it, read the
documented project before touching code. [`docs/README.md`](docs/README.md)
is the documentation index and maps the complete, maintained picture.

Suggested reading path:

1. [`README.md`](README.md) for the project overview and setup.
2. [`docs/README.md`](docs/README.md) as the index, then the
   [architecture overview](docs/architecture/overview.md) for structure,
   ownership, and startup flow.
3. The [flow index](docs/flows/README.md) and the page for your domain, such as
   [banning](docs/flows/banning.md), [appeals](docs/flows/appeals.md),
   [connection](docs/flows/connection.md), or
   [statistics](docs/flows/statistics.md), for every diagram.
4. [`CHANGELOG.md`](CHANGELOG.md) for what changed recently and why.

The index also covers operations (backup, CI/CD, performance) and
stable references (commands, callbacks, configuration). Reading it first is
faster than reverse-engineering the codebase.

## Ways to Contribute

- **Code**: bug fixes and focused improvements (see [Development
  Workflow](#development-workflow)). For large or architectural changes,
  open an issue first so maintainers can agree on the direction before
  you write code.
- **Documentation**: setup guides, feature docs, and examples. Docs-only
  contributions are welcome and follow a lighter validation path (see
  [Validation](#validation)).
- **Bug reports**: describe what happened, what you expected, the bot
  version or commit, and reproduction steps using placeholder IDs only.
  Never paste tokens, credentials, or private chat IDs; see
  [Security](#security) and [`SECURITY.md`](SECURITY.md).

## Ground Rules

- **Do not break backward compatibility.** Database schemas, callback-data
  formats, command names, and config keys must keep working unless a
  migration plan ships with the change.
- **Treat moderation code as critical infrastructure.** Ban, unban, mute,
  kick, warn, role, and authorization changes can affect every connected
  group. Verify success and failure paths, alternate entry points, and
  state transitions; never dismiss a moderation bypass as an edge case.
- **Never commit secrets.** No `config.env`, tokens, passwords, database
  URIs, webhook secrets, or private chat IDs. Not in code, not in logs,
  not in screenshots.
- **Keep bot messages localizable** and rich, with user-provided text escaped.
  There is no parse mode and no MarkdownV2 fallback path; formatting belongs
  in the `modules/helper/rich/` helpers, menu and panel surfaces live in
  `modules/helper/menus/`, and audit-log builders live in
  `modules/helper/logs/`. User-facing wording belongs in
  `i18n/<locale>/*.toml`, never hardcoded in Python (audit logs, staff
  operational messages, and infra error reports are the only sanctioned
  exceptions); see the internationalization rules in
  [`.agents/rules/code-style.md`](.agents/rules/code-style.md).

> [!CAUTION]
> A small bug in moderation logic can affect thousands of users across
> dozens of groups. When in doubt, ask a maintainer before merging.

## Local Setup

Requirements:

- Python 3.14
- `uv`
- PostgreSQL for runtime work (a local server or a managed instance)
- Redis only when testing the optional L2 cache

Fork the repository, then clone your fork:

```bash
git clone https://github.com/<your-username>/tcbot
cd tcbot
```

Install the locked dependencies and prepare a local-only config:

```bash
uv sync --locked
cp config.env.example config.env
```

Fill `config.env` with placeholders or local values only, then run the bot:

```bash
uv run python -m tcbot
```

> [!IMPORTANT]
> `config.env` is yours alone. It must never be committed.

## Development Workflow

1. Sync with `main` and create a focused branch. Use lowercase,
   hyphen-separated names describing the change (for example,
   `fix-warn-expiry` or `help-docs`), branched off `main`.
2. Choose one focused concern per change. Inspect the current
   implementation before editing.
3. Respect module boundaries:

   | Concern | Location |
   |---|---|
   | Command handlers | `tcbot/modules/` |
   | Conversation pipelines (`*_executor.py`, `*_conversation.py`, `*_steps.py`, `*_panels.py`, or domain names) | `tcbot/modules/helper/pipelines/` |
   | Shared handler helpers | `tcbot/modules/helper/` |
   | Database access (always via helpers, never raw SQL) | `tcbot/database/` |
   | Runtime utilities | `tcbot/utils/` |

4. Reuse the existing workflow, role, formatting, and dispatch helpers
   instead of duplicating behavior.
5. Update documentation and diagrams when behavior or structure changes,
   and add a concise entry under `[Unreleased]` in [`CHANGELOG.md`](CHANGELOG.md).
6. Do not bump versions; maintainers cut releases separately.

## Commits

Use a scoped Conventional Commit, such as `feat(moderation): add ...`,
`fix(cache): correct ...`, or `docs(contributing): explain ...`. Keep
one logical change per commit with a useful body for non-trivial
changes, and give every commit its own `CHANGELOG.md` slice.

## Validation

Run the checks relevant to the change. For most code changes:

```bash
uv run ruff format --check .
uv run ruff check .
uv run pyright
uv run python scripts/check_file_size.py
uv run python -m compileall -q tcbot
uv run python -c "import tcbot"
git diff --check
```

The pre-commit hooks auto-fix lint and formatting locally; the commands
above are check-only and match CI.

When your change touches behavior and the test suite is available, also run:

```bash
uv run pytest tests/ -q -m "not postgres and not redis"
```

The marker expression excludes both integration groups, so this command never
contacts a deployment server. Database-backed tests read
`TCBOT_TEST_DATABASE_URL` and Redis integration tests read
`TCBOT_TEST_REDIS_URL`; those variables skip the tests when unset, and the
PostgreSQL group also runs only on the worker that owns the test schema. If you
set them, point them at disposable services: the PostgreSQL tests rebuild the
shared `test` schema and disposable `tcbot_*` scratch schemas with
`DROP SCHEMA ... CASCADE`, and the Redis tests write and delete keys in the
`test` schema namespace (`tcbot:test:...`). No test targets `public` or
`development`. CI supplies
disposable services and runs the PostgreSQL group in a serial step before the
parallel suite.

To also run the database-backed group locally, point
`TCBOT_TEST_DATABASE_URL` at a disposable PostgreSQL server and run
the group serially (no `-n auto`):

```bash
uv run pytest tests/ -q -m postgres
```

Serial is required, not a preference: only one xdist worker owns the
`test` schema, so a parallel run silently skips most PostgreSQL tests
on the other workers and reports a false pass. It is a follow-up, not
a required local gate; CI runs it on every push and pull request.

> [!WARNING]
> Run one pytest invocation at a time against a given test database. The
> PostgreSQL tests rebuild and empty one shared `test` schema, so two
> overlapping runs drop each other's tables mid-test and surface as misleading
> failures (missing relations, deadlocks, duplicate identities). Parallel
> workers inside one run are supported; parallel runs are not.

For documentation-only changes, at minimum read the changed files, check
relative links and stale paths, and run:

```bash
git diff --check
```

If a validation command cannot run, include the exact command and error in the
pull request description.

> [!TIP]
> CI runs the Ruff, file-size, import, Pyright, and pytest gates. The `compileall` and `git diff --check` checks are local-only; run them before pushing.

## Pull Requests

1. Push your branch to your fork and open a pull request against `main`.
2. Explain what changed and why, which user, operator, or contributor
   behavior is affected, and any configuration, database, migration, or
   deployment impact.
3. List the validation commands you ran and their results.
4. Attach screenshots or log excerpts only when they clarify a
   user-visible change.
5. Respond to review comments (a short "Done" or the reason you did not
   apply a suggestion), keep the branch updated with `main`, and avoid
   rewriting history once review has started.

## Review Checklist

- [ ] The change is limited to the intended scope.
- [ ] Existing behavior and backward compatibility are preserved unless the
      change intentionally modifies them.
- [ ] Documentation and `CHANGELOG.md` are updated where needed.
- [ ] No secrets or private deployment data are included.
- [ ] Relevant validation commands pass.
- [ ] The pull request explains configuration, database, or deployment impact.

## Security

Do not report security-sensitive details in a public issue. Follow
[`SECURITY.md`](SECURITY.md): describe the impact and reproduction safely,
then contact a maintainer privately.
