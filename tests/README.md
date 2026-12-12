# Test layout

Cases are grouped by the subsystem that owns the behavior. File names
describe the domain and scenario and end in `_cases.py` (the configured
pytest discovery pattern); function names keep the `test_` prefix pytest
collects.

| Directory | Covers |
|---|---|
| `authz/` | Tier gates, executor-versus-target checks, roles, callbacks, promotion |
| `database/` | Engine and admission, cache, schema objects, migrations, PostgreSQL and Redis integration |
| `moderation/` | Ban, kick, mute, warn, unban, appeal, proof, enforcement delivery |
| `regression/` | Cross-domain regression suites kept from the remediation waves |
| `rich/` | Rich builders and transports, i18n catalogs, menus, keyboards, text measurement |
| `runtime/` | Dispatch, circuit breakers, scheduler, startup/shutdown, logging, config, update processing |
| `telegram/` | MTProto client and lease, Kurigram contract, extraction, greeting and joins |

`conftest.py` pins the full dummy configuration surface before `tcbot`
is imported and owns the shared fixtures. `postgres_support.py` builds
and empties the dedicated `test` schema; the `postgres` and `redis`
markers gate the service-backed groups, which skip when
`TCBOT_TEST_DATABASE_URL` / `TCBOT_TEST_REDIS_URL` are unset.

Run the service-free suite with:

```bash
uv run pytest tests/ -q -m "not postgres and not redis" -n auto
```

With a disposable PostgreSQL server reachable, run the database-backed
group serially as a follow-up:

```bash
TCBOT_TEST_DATABASE_URL=<disposable-postgres-url> uv run pytest tests/ -q -m postgres
```

Never add `-n auto` to this command: only one xdist worker owns the
`test` schema (`postgres_support.owns_test_schema`), so every other
worker skips its PostgreSQL tests and the run reports a false pass.
Run one such invocation at a time against a given test database.
