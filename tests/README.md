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
