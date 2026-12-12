# Backup and restore

This page describes how to protect and restore the PostgreSQL state that TCF
Bot depends on. The bot has no built-in backup command, so operators own the
backup schedule and storage. The procedures below use standard PostgreSQL
tools.

Related pages: [database layer](../architecture/database.md),
[setup](../getting-started/setup.md), and
[runtime mechanics](../architecture/runtime.md).

## What must be backed up

The authoritative state is the schema selected by `DB_SCHEMA`:

| Schema | Back it up? | Reason |
|---|---|---|
| `public` | Yes, in deployment | The deployment's tables, data, and `alembic_version`. |
| `development` | Yes, if used | Operator work against a shared server. |
| `test` | No | Rebuilt and emptied by the test suite. |

Back up the whole schema, including reference data from `seed.sql` objects,
role assignments, moderation history, enforcement ledger tables, and
`alembic_version`. The APScheduler job store
(`apscheduler_jobs`) is also in the schema; restoring it is optional, because
the bot reconciles schedules at startup. A restored row is reusable only while
its stored callable reference still imports; an obsolete reference is purged by
`_purge_unusable_jobs` before the scheduler loads the table, and the current
schedule is then registered.

Redis is a cache with no authoritative data. Do not back it up. After a Redis
loss the bot repopulates L1 and L2 from PostgreSQL.

## Before a backup

- Record the configured `DB_SCHEMA` and the deployed revision from
  `alembic_version`.
- Note the values of `MAIN_GROUP`, `MAIN_CHANNEL`, `PROOFS`, `LOGS`,
  `LOGS_ERRORS`, and `APPEALS`. These are runtime configuration, not database
  rows, and must exist in the target environment.
- Keep the credentials and the dump file out of the repository and out of
  public artifacts.

## Create a logical backup

For the deployment schema, a schema-scoped custom-format dump is the usual
choice:

```bash
# * Keep the password out of the process argument vector: any local user can
# * read argv of a running command. Supply it through the environment instead.
PGPASSWORD="$DB_PASSWORD" pg_dump "$SAFE_DATABASE_URL" \
  --schema=public \
  --format=custom \
  --file=tcbot-public.backup
```

`SAFE_DATABASE_URL` is the configured URL with the password removed; build it
from the host, port, database, and user without the `user:password@` authority.
`DB_PASSWORD` comes from the platform secret manager or a protected shell
environment, never from a repository file. For a non-public schema, replace
`public` with the configured `DB_SCHEMA` value (such as `development`). A plain
SQL dump uses the same credential-free URL:

```bash
PGPASSWORD="$DB_PASSWORD" pg_dump "$SAFE_DATABASE_URL" \
  --schema=public --file=tcbot-public.sql
```

If the deployment uses pg_cron, capture its job definitions separately from
`cron.job`, because they live outside the application schema. Record the
`PG_CRON_ENABLED` setting as well.

## Restore

Restore into a freshly created disposable database, never the deployment
database and never `development`. `pg_restore --clean` drops objects in the
target; that is safe only when the whole target database is disposable.

```bash
PGPASSWORD="$TARGET_DB_PASSWORD" pg_restore --dbname="$SAFE_TARGET_DATABASE_URL" \
  --schema=public \
  --clean --if-exists \
  tcbot-public.backup
```

`$SAFE_TARGET_DATABASE_URL` is the credential-free URL of the disposable
restore database (built the same way as `$SAFE_DATABASE_URL` above). Do not
run this command against the URL the bot uses in production. `--schema=public`
selects the dumped source schema; it does not rename it and does not make a live
deployment safe.

Use the same credential-free URL rule for the target connection. Alternatively,
use a `.pgpass` file or a libpq service file so no password appears in a command
line at all.

For a plain SQL dump, apply it with `psql` against the target database. After
the restore, query the `alembic_version` table and compare its value with the
newest revision in `alembic/versions/` (currently
`0041_expired_revoke_episodes`). The bot applies any pending revisions at
startup, so a restored database behind the code head is upgraded automatically.
Downgrades do not rewind most recent revisions. For `0029` through `0037`:

| Revision | Downgrade behaviour |
|---|---|
| `0029_drop_stale_overloads` | No-op: retired overloads stay dropped |
| `0030_index_active_expiry` | Drops the expiry index |
| `0031_drop_blank_reason_check` | Restores the check, and fails when blank reasons exist |
| `0032_lock_run_refresh` | No-op: locked refresh functions and revocations stay |
| `0033_drop_broadcast` | No-op: broadcast tables and helpers stay absent |
| `0034_recovery_guards` | No-op: created tables, indexes, and schema objects stay |
| `0035_revoke_guards` | No-op: retired definer functions stay dropped |
| `0036_remove_transfer_permission` | Restores the transfer permission and Owner grant |
| `0037_erasure_guard_columns` | No-op: the stricter erasure guard stays |
| `0038_expiry_batches` | Drops the claim index; the additive batch functions stay |
| `0039_repoint_delivery_targets` | No-op: scoped cron names and repoint moves stay |
| `0040_repoint_duplicate_targets` | No-op: the stranded-duplicate repoint guard stays |
| `0041_expired_revoke_episodes` | No-op: expired revokes keep minting fresh episodes after terminal failures |

A downgrade across a no-op revision moves only the version stamp. Running
older code against a schema that already applied those revisions can
therefore fail. Restoring a database newer than the running code requires
the matching application version or a backup restore, not a downgrade.

## Post-restore checks

1. Start the bot against the restored database with the same `DB_SCHEMA`.
2. Confirm `/start` responds in private chat and the main menu renders.
3. Confirm the connected chats pane in `/tcs` lists the connected groups.
4. Confirm `/checkme` for the configured Owner shows the Owner role.
5. Confirm a read-only `/check` and `/tcstats` render without degraded notices.
6. Confirm the proof and log destinations receive a test action.
7. Verify that active bans and mutes are still reflected in the connected
   groups; replay can be forced by reconnecting a group if needed.

## Consistency notes

- The decision and its enforcement run commit in one transaction, so a logical
  backup taken outside a transaction may capture a decision without its run.
  Use `pg_dump` consistency and recheck unsettled runs with `/tcrepair` after a
  restore.
- Notification outbox rows are durable edits; a restored pending row is
  retried by the notification worker.
- A restore does not move Telegram state. Proof media and log posts remain in
  Telegram, and the database references to them remain valid as long as the
  target chat ids match.

## Security

- Encrypt backup files at rest and in transit.
- Never pass a DSN containing a password to `pg_dump`, `pg_restore`, or `psql`:
  command-line arguments are visible in process listings. Strip credentials
  from the URL and supply the secret through `PGPASSWORD`, `.pgpass`, or a
  libpq service file.
- Do not include secrets, tokens, or private chat ids in log excerpts or
  documentation.
- Restrict access to dumps to the operators who need them.
- Test a restore periodically into a disposable `tcbot_restore_check` database
  rather than trusting an untested backup. Never restore into the deployment
  database or `development`.

## Validation hints

Relevant tests include `tests/database/migrations_cases.py`,
`tests/database/migration_bootstrap_cases.py`, and `tests/database/schema_*_cases.py`.
