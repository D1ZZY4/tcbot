# CI/CD workflows

This page documents the GitHub Actions workflows in `.github/workflows/`. They
cover linting, type checking, tests, security scanning, dependency updates,
and the 24/7 bot runner.

Related pages: [setup](../getting-started/setup.md) and
[runtime mechanics](../architecture/runtime.md).

## Workflow inventory

| Workflow | File | Triggers | Purpose |
|---|---|---|---|
| Lint (Ruff) | `lint-ruff.yml` | Push on main, feat/**, fix/**; PR on main | Format check, lint, file-size budget, import check. |
| Lint (Pyright) | `lint-pyright.yml` | Push on main, feat/**, fix/**; PR on main | Static type check. |
| Test (Pytest) | `test-pytest.yml` | Push on main, feat/**, fix/**; PR on main | PostgreSQL tests first, then the rest in parallel with coverage; a separate job smoke-tests the production observability extra. |
| CodeQL | `codeql.yml` | Push and PR on main, weekly schedule | Security analysis for Python and Actions. |
| Docker Build | `docker-build.yml` | Push and PR on container inputs, dispatch | Builds the image (never pushes), smoke-imports the installed extensions, and validates the Compose configuration. |
| Dependency Updates | `dependency-update.yml` | Weekly schedule and dispatch | Upgrades `uv.lock` and opens a dependency PR. |
| TCF Bot 24/7 Runner | `run-bot.yml` | Dispatch, every 15 minutes, and runtime pushes | Runs the bot with a watchdog and self-chaining handover. |

## Lint and type workflows

All three validation workflows install Python 3.14, install `uv`, and run
`uv sync --locked` with `UV_LOCKED=1` so a stale lockfile fails the build. The
two lint workflows and the observability job set dummy values for `BOT_TOKEN`,
`DATABASE_URL`, `OWNER_ID`, and `PROOFS`. The Pytest test job sets the first
three in the workflow and supplies `PROOFS` from `tests/conftest.py`, so none of
them needs real secrets.

- Ruff runs `ruff format --check .` and `ruff check .`. It also enforces the
  1,000-line file budget across `tcbot/`, checks that `import tcbot` works, and
  imports the benchmark modules and runs them (the `benchmarks/` directory is
  outside the default `testpaths` in `pyproject.toml`, so the workflow invokes
  it explicitly with bounded calibration, then runs the standalone harness and
  asserts the full case list) so a rename in the measured helpers fails here
  instead of at the next manual benchmark run. The step asserts execution and
  case coverage, never timing values; recorded baselines stay manual.
- Pyright runs `uv run pyright`.
- Pytest runs the `postgres`-marked group serially against a PostgreSQL 16
  service, then the remaining tests with `-n auto` and coverage. A Redis 7
  service supports the cache tests. Database and Redis tests skip when their
  service is unavailable.
- The observability job installs `--extra observability` with the committed
  lockfile, constructs the real Sentry Loguru integration, runs the production
  Sentry initialisation with a dummy DSN, and asserts the Prometheus registry
  is available. It uses no secrets.

The test suite sets dummy environment values in `tests/conftest.py` at
collection time and uses the shared `test` schema plus dedicated or
worker-suffixed `tcbot_*` scratch schemas; it never rebuilds `public` or
`development`. A collection hook marks any
test that requests the shared PostgreSQL fixtures so xdist cannot strand it on
a worker that is not allowed to own that schema, and marks any test that
requests the Redis fixture so a service-free local run cannot reach the cache.

## Dependency update workflow

`dependency-update.yml` copies `uv.lock`, runs `uv lock --upgrade` with
`pipefail` so a failed lock resolution cannot be mistaken for "no updates", and
opens a PR on branch `deps/auto-update-<date>` when the lock changed. It validates with
`ruff format --check`, `ruff check`, `pyright`, `import tcbot`, and the
service-free Pytest group; a failing check stops before the PR is opened. It
then generates a Conventional Commit title and body through GitHub Models with
a static fallback. It creates the PR with `BOT_PAT` first when that secret is
configured, because a PR opened with `github.token` triggers no further
workflow runs and its lint, test, and CodeQL checks would never report;
`github.token` is only the fallback. It then sends one rich Telegram
notification to `OWNER_ID` only when the PR was created. `scripts/notify_ci.py` builds an `InputRichMessage`
and uses the same Kurigram transport as the bot, so no Bot API parse-mode send
path remains in the repository.

## 24/7 runner

`run-bot.yml` is the production hosting path. Key behavior:

- A 5-hour runtime window with a 10-minute handover lead, inside a 330-minute
  job timeout.
- A concurrency group named `tcf-bot-runner` with `cancel-in-progress: false`,
  so cron and handover runs queue behind the live run instead of killing it.
- A watchdog restarts the bot if it dies, with linear backoff capped at five
  minutes. Five deaths within ten minutes abort the run and rely on the
  15-minute cron for recovery.
- Self-preempt polls the branch about every two minutes. A runtime push
  (under `tcbot/`, `i18n/`, `alembic/`, `alembic.ini`, `pyproject.toml`,
  `uv.lock`, `.python-version`, `Dockerfile`, `docker-compose.yml`, or this
  workflow) stops the live run gracefully so the queued successor serves the
  new commit. The set matches the workflow's push trigger. Docs-only pushes do
  not restart the bot.
- With `BOT_PAT`, the run dispatches its successor shortly before handover,
  retrying three times. Without it, the 15-minute cron provides restarts.
- Runtime secrets are passed as workflow environment variables. Logs are
  scrubbed of token and URI-shaped credentials plus the exact configured
  secret and federation identifier values (Owner id and chat destinations)
  before being uploaded as a public artifact, and a crash signature check
  saves the last 120 lines. The checkout does not persist its token.

## Required secrets and variables

| Secret | Used by | Purpose |
|---|---|---|
| `BOT_TOKEN`, `DATABASE_URL`, `OWNER_ID` | Runner, notifications | Runtime credentials. |
| `API_ID`, `API_HASH`, `MTPROTO_SESSION` | Runner, notifications | MTProto identity lookups and the rich CI notice. |
| `PROOFS`, `LOGS`, `LOGS_ERRORS`, `APPEALS`, `MAIN_GROUP`, `MAIN_CHANNEL`, `INFRA_CHAT_IDS` | Runner | Infrastructure destinations. |
| `DB_SCHEMA`, `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `REDIS_URL`, `PG_CRON_ENABLED` | Runner | Database and cache configuration. |
| `PORT`, `BIND_HOST` | Runner | Health server listener. |
| `WARN_LIMIT`, `WARN_EXPIRY_DAYS`, `FED_WARN_LIMIT`, `PROMOTION_REQUEST_TTL_DAYS` | Runner | Moderation policy. |
| `PREFIXES`, `COMMUNITY_NAME`, `LOG_LEVEL`, `ALBUM_DEBOUNCE_SECONDS` | Runner | Behavior and display. |
| `MODULES_LOAD`, `MODULES_NO_LOAD`, `SENTRY_DSN`, `KURIGRAM_WORKERS` | Runner | Optional features. Unset `KURIGRAM_WORKERS` keeps automatic sizing. |
| `BOT_PAT` | Runner, dependency updates | Self-chain dispatch and dependency PR creation (preferred, so PR checks trigger). |
| `TCBOT_TEST_DATABASE_URL` | Test job | Local PostgreSQL service URL for the `postgres`-marked tests; not a production secret. |
| `TCBOT_TEST_REDIS_URL` | Test job | Local Redis service URL for the Redis integration tests; not a production secret. |

`GITHUB_TOKEN` and `secrets.GITHUB_TOKEN` are provided automatically.

## Troubleshooting

- A dead runner usually means a bad secret or a database outage. Check the
  scrubbed `bot.log` artifact and the startup stage in the fatal output.
- A PR creation failure is a workflow permission toggle, not a code defect.
- A skipped database test means no server was reachable; check the service
  container and `TCBOT_TEST_DATABASE_URL`.
- The runner ignores docs-only pushes by design; a bot restart needs a runtime
  file change or a manual dispatch.

## Validation hints

Run the same commands locally before pushing:

```bash
uv run ruff format --check .
uv run ruff check .
uv run pyright
uv run python scripts/check_file_size.py
uv run python -c "import tcbot"
uv run pytest tests/ -q -m "not postgres and not redis"
```

CI additionally runs the serial postgres group (an optional local follow-up
against a disposable database; see Validation in `CONTRIBUTING.md`) and the
observability-extra smoke job, which is CI-only. Dependabot manages only
the `github-actions` ecosystem; the weekly dependency-update workflow is
the single authoritative uv lockfile producer.

The marker expression keeps the deployment-backed integration groups out of the
local run. They rebuild a dedicated database schema and write cache keys, so
only run them against disposable services.
