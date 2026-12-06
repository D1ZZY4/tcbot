# Documentation Style and Maintenance Rules

This file defines documentation scope, style standards, project facts to keep
current, and the maintenance workflow for TCF Bot docs. Code conventions live
in [`code-style.md`](code-style.md), and comment and Markdown conventions live
in [`comment-style.md`](comment-style.md). Validation commands live in
[`docs/operations/ci-cd.md`](../../docs/operations/ci-cd.md).

---

## Read Before Work and Update After Work

Before editing documentation, read this file,
[`code-style.md`](code-style.md), [`comment-style.md`](comment-style.md),
[`AGENTS.md`](../../AGENTS.md), and [`CHANGELOG.md`](../../CHANGELOG.md).

When you change *any* documentation file, update the related markdown in the
same turn:

- [`CHANGELOG.md`](../../CHANGELOG.md): entry under `[Unreleased]`
  describing the doc change, worded per
  [`changelog-style.md`](changelog-style.md).
- [`docs/README.md`](../../docs/README.md): if a new doc was added or the
  documentation structure changed, update the category index.
- [`docs/architecture/overview.md`](../../docs/architecture/overview.md):
  if the repository tree changed.
- Any related docs whose content is now stale or whose cross-references would
  break.

## Scope

Documentation normally lives in:

- root docs: `README.md`, `AGENTS.md`
- agent/contributor rules: `.agents/rules/*.md`
- developer docs: `docs/**/*.md`, grouped by category under `docs/`
- translation catalog: `i18n/<locale>/*.toml` with the translator
  contract in [`i18n/README.md`](../../i18n/README.md) (wording changes
  go there, never in Python; see the i18n rules in
  [`code-style.md`](code-style.md))

Rules:

- Do not edit `config.env` while doing documentation maintenance unless
  explicitly asked.
- Keep public contributor and operator guidance separate from agent-only
  rules.

## Documentation Standards

Write in clear English with a professional, friendly tone. Be practical and
direct, not overly formal.

Good documentation should:

- describe current behavior, not planned behavior unless clearly marked,
- verify technical claims, APIs, configuration names, and file paths against the current source tree,
- use the implementation source as the authority for code behavior; treat older documentation and summaries as secondary references,
- show imports from the module that actually defines or owns a symbol, never from a convenience re-export layer,
- link to related docs using relative paths,
- avoid real tokens, database URIs, private credentials, or sensitive chat IDs,
- use code blocks for commands, environment examples, and file-layout examples,
- keep user-facing setup steps separate from agent-only rules,
- mention validation commands when they matter,
- avoid stale references to files that do not exist.

## Project Facts To Keep Current

The following project baseline was recorded on 2026-11-10. Treat it as a verification starting point, not proof of the current repository state. Before relying on any item or updating documentation that mentions it, inspect the current source, `pyproject.toml`, lockfile, and relevant configuration. Update this recorded date only after verifying the complete list.

TCF Bot baseline recorded on 2026-11-10:

- Python 3.14 project target
- `kurigram[fast]>=2.2.28,<3`, the sole Telegram framework, including native
  long polling
- PostgreSQL with SQLAlchemy 2.1 async (every read and write runs through
  `engine.db_call`, which applies the circuit breaker and the call timeout)
- Flask keep-alive server
- `uv` and `uv.lock`
- Ruff

Recent project additions to keep accurate when editing docs:

- Smart mention system in `tcbot/modules/helper/rich/button.py`
  (`mention_button(user_id, name, username=None, *, mention_url=True)`),
  the native rich mention button; `tcbot/utils/i18n.py` owns only the
  catalog, `t()` rendering, and locale resolution. A verified username becomes a
  `t.me/{username}` URL button, and any other addressable id uses the
  documented `tg://user?id=` mention URL. A private-chat panel that would have
  that mention refused passes `mention_url=False`, so only a known username
  becomes a button and every other id renders as its label. A refused profile
  mention degrades to its label once at the transport. Profile readers return
  an empty name for an unknown user so a caller can pass the localized
  `common.action.unknown_user` label instead of showing the ID as a nickname.
  The numeric ID remains the identity key; a username is only the durable link
  when available.
- Batch query helpers in `tcbot/database/users_cache.py`
  (`get_user_mention_data`, `get_mention_data_batch`,
  `get_first_names_batch`).
- Target resolution in `tcbot.modules.helper.extraction.extract_target`:
  reply → args (full ID/username) → args (partial DB search) → text
  mention → @mention, except a typed numeric ID or `@username` that
  verifies as a real user different from the quoted sender overrides
  the reply. Partial-name search runs only with `prefer_explicit=True`
  (read-only `/check`); moderation paths resolve reply, numeric ID,
  and `@username` only, never fuzzy-match.
- Username field on `Identity` and `telegram_users` indexes on `username` and
  `first_name`.
- CI/CD workflows: `.github/workflows/lint-ruff.yml` and
  `.github/workflows/lint-pyright.yml` (format, lint, type checks),
  `.github/workflows/test-pytest.yml` (tests),
  `.github/workflows/dependency-update.yml` (weekly auto-PR),
  `.github/workflows/codeql.yml` (security scanning), and
  `.github/workflows/run-bot.yml` (self-chaining 24/7 runner). All workflows are
  documented in [`docs/operations/ci-cd.md`](../../docs/operations/ci-cd.md).
- i18n system: user-facing strings in `i18n/<locale>/*.toml` (`en-US`
  source of truth, `button.toml` owns every button label once),
  per-request locale resolution (`helper.locale`), per-locale help via
  `get_help(locale)`, translator contract in
  [`i18n/README.md`](../../i18n/README.md), feature guide in
  [`docs/features/language.md`](../../docs/features/language.md).

Core commands:

```bash
uv run ruff check .
uv run ruff format .
uv run python -m tcbot
```

## Update Workflow

1. Inventory the requested Markdown files.
2. Check current repository structure before documenting paths.
3. Inspect the actual source modules and configuration that own every technical fact being documented. Do not infer implementation behavior from filenames, summaries, stale docs, or import aliases.
4. Update docs with minimal but complete edits, using direct source-module paths in code examples.
5. Update indexes when adding a new documentation file.
6. Search for stale links or old filenames.
7. Run lightweight validation.

Suggested validation:

```bash
git --no-pager diff --check
```

For docs-only changes, runtime validation is usually not required unless
documentation examples depend on generated code.

## Detailed Guides

When updating a detailed feature guide under `docs/features/`, include:

- purpose and ownership,
- commands/callbacks involved,
- user flow and staff flow,
- database impact,
- logging behavior,
- edge cases,
- validation hints.

For current detailed feature docs, keep these topics accurate:

- appeal submissions happen in bot DM through deep links,
- `#appeal` matching is case-insensitive,
- ban proof is required,
- warnings are per-group,
- warn-limit auto-ban clears warnings only after successful ban,
- role checks use canonical role helpers.
- user-facing wording lives in `i18n/<locale>/*.toml` (never hardcoded
  in Python outside audit logs, staff operational messages, and infra
  error reports), and every message renders in the resolved locale
  (private chats use the sender, groups use the group).
