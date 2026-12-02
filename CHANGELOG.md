# Changelog

All notable changes to this project are documented here. For workflow details, see [`docs/operations/ci-cd.md`](docs/operations/ci-cd.md). For project overview, see [`README.md`](README.md). For contributor rules, see [`CONTRIBUTING.md`](CONTRIBUTING.md). For AI agents see [`AGENTS.md`](AGENTS.md). For AI agent knowledge see [`docs/README.md`](docs/README.md).

## [Unreleased]

This section summarizes the changes since v7.1.0 (2026-11-19). The deployment
must apply Alembic revision `0026_moderation_delivery` on the next start.

### Added

- **One rich-message transport for every user-facing surface** (`tcbot/modules/helper/rich/`): headings, paragraphs, quotes, tables, lists, links, mentions, buttons, media, slideshows, and forwards are built as `InputRichMessage` payloads and rendered by Telegram. There is no parse mode and no second message format.
- **Standalone delivery workers** (`tcbot/workers/`): the enforcement tick, immediate delivery, and review-card retry now live outside the command pipeline, so background delivery has its own package and the moderation delivery database modules never import the workers.
- **Shared Telegram action primitives** (`tcbot/telegram_actions.py`): join enforcement, kick handling, connect replay, fail-closed removal, and moderation delivery import the same member-restriction operations from one shared module.
- **One revoke queue writer** (`tcbot/database/schema/functions/moderation.sql`): expiry and account erasure call `queue_revoke_enforcement`, so the primary-group carve-out, idempotency, and target scope cannot drift between the two producers.
- **Rich buttons replace native inline keyboards** (`rich/button.py`): callback, URL, Web App, login, copy-text, switch-inline, and disabled buttons carry the documented colour and layout fields. A keyboard that cannot be expressed as rich buttons is dropped with an ERROR instead of being sent as a native fallback.
- **Kurigram 2.2.28 is the sole Telegram framework** (`tcbot/__main__.py`, `tcbot/modules/helper/handlers.py`): native long polling, one client per bot token, worker sizing from the host and database pool, and no webhook transport.
- **Durable federation enforcement** (`tcbot/database/moderation_delivery.py`, `tcbot/workers/enforcement.py`): ban, mute, unban, expiry, kick repair, and connect replay are queued as durable runs with per-target attempts, retry deadlines, and terminal outcomes. A restart no longer loses a decided action.
- **Durable review-card edits** (`tcbot/database/notifications_db.py`, `tcbot/workers/review_cards.py`): a decided card is edited through an outbox that retries a refused edit and keeps its attempt budget across restarts.
- **MTProto identity lookups and a PostgreSQL-backed session store** (`tcbot/database/mtproto.py`, `mtproto_store.py`): stale or restricted accounts resolve without a group sweep, and the shared session is leased so only one process polls a bot token.
- **Schema-scoped two-level cache** (`tcbot/database/cache/`): in-memory L1 plus optional Redis L2, with generation guards, tombstones, and a bounded FIFO mutation queue. Keys include the configured schema so deployments sharing one Redis cannot serve each other's roles or locales.
- **Persistent scheduling** (`tcbot/database/scheduler/`): APScheduler with a SQLAlchemy job store, startup reconciliation, bounded run budgets, and optional pg_cron ownership for database-only jobs.
- **Account erasure queue** (`tcbot/database/erasure_db.py`): a Telegram account deletion anonymizes the stored profile, memberships, and open decisions without deleting unrelated records.
- **Health and metrics** (`tcbot/alive.py`): `/health` reports database, cache, scheduler, circuit, and polling state, and returns 503 while a dependency is degraded. `/metrics` is available when the observability extra is installed.
- **A command registry for conversation escapes** (`tcbot/utils/prefixes.py`): a command registered after a flow was built still reaches its own handler instead of being swallowed by the conversation fallback.

### Changed

- **Moderation delivery has one database layer** (`tcbot/database/moderation_delivery.py`, `moderation_delivery_sql.py`): run, target, attempt, queue, claim, settlement, recovery, repair, and report projections now live in two files, and the old ledger, SQL, and recovery modules are gone.
- **The primary group has one source of truth** (`tcbot/database/connection_options.py`, `tcbot/database/schema/functions/moderation.sql`): the inactive main group is read from `community_settings`, not a session GUC, so a pooled connection cannot carry a stale id and a database-only job does not need the application to publish one.
- **Stale recovery and retry limits are shared** (`tcbot/database/moderation_delivery.py`, `tcbot/database/schema/functions/moderation.sql`): the worker and pg_cron call the same recovery function, both use a 30-minute stale window, and a parity test pins the Python and SQL values.
- **Warning cleanup after an automated ban has one owner** (`tcbot/workers/enforcement.py`, `tcbot/modules/helper/pipelines/warn_executor.py`): the enforcement worker clears only the chats where the threshold ban landed. The executor no longer clears the whole warn slate, and the unused `clear_all_warns` helper is gone.
- **Persisted schedules are purged before loading** (`tcbot/database/scheduler/__init__.py`): rows whose pickled callable names a retired module are removed on the job-store worker thread, then the two stable worker schedules are registered with the current callables.
- **Roles are Owner, Admin, Developer, and Moderator** (`tcbot/database/users_roles.py`, `alembic/versions/0013_role_vocabulary.py`): stored founder and tester values are migrated, and promotion input accepts only the four final names.
- **Community links derive from chat ids** (`tcbot/__init__.py`, `tcbot/modules/helper/rich/link.py`): `MAIN_CHANNEL`, `MAIN_GROUP`, `LOGS`, and `APPEALS` replace the static `COMMUNITY_*_URL` settings. A private destination without a username uses a bot-created invite link.
- **Federation moderation accepts only supergroups and forums** (`tcbot/modules/connect.py`, `tcbot/modules/helper/targets.py`, `tcbot/modules/helper/guards.py`): a basic group has no per-user ban or mute primitive, so connecting one and running moderation there are refused with an explicit notice. Behavior changes: a basic group must be upgraded to a supergroup before it can join the federation.
- **The main group is a federation origin, not a connected group** (`tcbot/database/groups_db.py`, `tcbot/modules/connect.py`): the configured primary group stays out of the connected list and count while still receiving enforcement and accepting moderation commands.
- **Proof is required and archived as a rich slideshow** (`tcbot/modules/helper/pipelines/proof_*.py`, `rich/media.py`): evidence is uploaded before the decision is written, a failed or partial upload aborts the action, and a re-ban requires fresh evidence. Behavior changes: a ban cannot be filed without landed proof.
- **All active decisions use the database clock** (`tcbot/database/*`, `tcbot/database/schema/functions/*.sql`): expiry, retries, warn counts, role expiry, and enforcement claims compare deadlines with PostgreSQL `now()`, so host clock skew cannot make two read paths disagree.
- **Configuration is parsed and validated once** (`tcbot/__init__.py`, `config.env.example`): `PORT` is numeric, `DB_SCHEMA` accepts only `public`, `test`, and `development`, list settings accept a list, tuple, or CSV, overlong numeric values fall back safely, and `INFRA_CHAT_IDS` keeps only negative chat ids.
- **Shutdown disconnects the client, releases the MTProto lease, and closes the database last** (`tcbot/__main__.py`): proof uploads, error reports, member harvests, and cache mutations drain within bounded budgets even after a cancellation.
- **Permission refusals name the cause** (`tcbot/modules/helper/pipelines/errors/classify.py`): missing rights, a lost chat, an unaddressable target, a flood wait, and a revoked session get distinct operator guidance instead of a generic bad-request label.
- **Error reports and console lines share one redaction boundary** (`tcbot/utils/logger.py`, `tcbot/modules/helper/pipelines/errors/`): token-shaped strings, URL credentials, bound SQL parameters, auth-key bytes, and exact configured secrets are scrubbed before a record is logged or shipped.
- **The Docker image runs as an unprivileged user** (`Dockerfile`): the runtime image contains production and observability packages only, and the build port is the exposed port.

### Fixed

- **A scheduler boot keeps the live review-card job** (`tcbot/database/scheduler/__init__.py`, `tests/test_scheduler_jobstore.py`): the retired-callable marker matched the stable `tcbot.notification_worker` job id inside the pickled job state, so every boot deleted the healthy row and reset its next run. The purge now matches the `module:function` callable reference, and a real-pickle regression test proves the live enforcement and notification schedules survive. Behavior changes: the review-card retry schedule keeps its persisted fire time across restarts.
- **A proven bot cannot be promoted or moved between staff roles** (`tcbot/modules/admins.py`, `promote_steps.py`, `promote_decision.py`): the role-change branch and the role-change callbacks ran before the bot refusal, so a bot that already held a staff role could be moved up a tier, and an approval could grant the first role. All four entry points now refuse a proven bot before the write.
- **A no-op demote reports the live role instead of claiming success** (`tcbot/modules/helper/pipelines/demote_actions.py`): a target whose role changed during the proof window kept the new role while the log said it was demoted. The gate now re-reads and returns the live role, a target that became Owner is still refused, and the unban gate treats a surviving Owner as protected.
- **A transient role read no longer discards an active decision's delivery** (`tcbot/workers/enforcement.py`): the Owner pre-check cancelled the run when the role store failed, leaving the decision active with no retry. The run now returns to the queue, so the next worker tick retries the check. Behavior changes: a role-store outage delays enforcement instead of cancelling it.
- **A stale apply cannot keep restricting after its decision is revoked** (`tcbot/workers/enforcement.py`, `tcbot/database/moderation_delivery.py`): the worker re-reads the action after each delivery chunk. If the decision changed, it stops before the next chunk, queues a durable corrective revoke for the chats the chunk reached, and cancels the apply run. Behavior changes: a revoke that lands during an apply is repaired automatically.
- **An unban with an unreachable group no longer promises an automatic retry** (`tcbot/modules/helper/pipelines/unban_executor.py`, `i18n/*/unbanning.toml`, `docs/flows/unbanning.md`): a group that left the federation leaves no target row, and a revoked decision is not replayed on reconnect, so the reply now reports the reached count and asks the operator to check that group. Behavior changes: the settled-shortfall note no longer claims the remaining groups are retried automatically.
- **A join repair records the system as the requester** (`tcbot/modules/greeting.py`): the joining target was written into `requested_by_user_id`, misattributing a system-triggered repair. The field is now empty for a join repair.
- **A reused join repair ensures its chat target exists** (`tcbot/database/moderation_delivery.py`): a run created while the chat was inactive could be returned by the next join without a target row, so the worker cancelled an empty repair. Reuse now re-runs the idempotent queue write.
- **A cancelled run clears dead retry deadlines** (`tcbot/database/moderation_delivery.py`, `moderation_delivery_sql.py`): a failed target on a terminal cancelled run kept a future retry that could never fire. Cancellation now clears those deadlines while keeping the target status and error detail.
- **A stale attempt cannot settle a newer delivery** (`tcbot/database/moderation_delivery.py`, `tcbot/workers/enforcement.py`): `complete_target` now takes the attempt observed at claim time, locks the target, and updates only while that attempt still owns it. Behavior changes: a worker whose lease was replaced no longer records an outcome against the newer attempt.
- **Cancellation never steals another worker's claim** (`tcbot/database/moderation_delivery.py`, `tcbot/workers/enforcement.py`): a cancellation terminalises only the pending targets it started, leaves an in-progress target owned by its worker, and records the requested reason even when a trigger already reached a terminal status. A cancelled worker releases only the `(target, attempt)` pairs it still owns.
- **A second join can start a new repair episode** (`tcbot/database/moderation_delivery.py`): the join-repair idempotency key now carries an episode version. A join while a repair is queued or running returns that run; a join after the previous repair became terminal creates a new one instead of becoming a no-op.
- **Every moderation executor re-checks the executor and target at the mutation point** (`ban_executor.py`, `kick_executor.py`, `mute_executor.py`, `warn_executor.py`, `unban_executor.py`, `appeal_review.py`): a demotion or promotion during the proof, demote, or grant window can no longer produce an action the entry gate would have refused.
- **The Owner is protected on every path** (`guards.py`, `identity.py`, `greeting.py`, `workers/enforcement.py`): ban, kick, mute, warn, unban, join enforcement, deferred delivery, and connect replay refuse a current Owner, and a failed role read fails closed.
- **Enforcement retries respect the circuit and the attempt budget** (`workers/enforcement.py`, `workers/review_cards.py`, `utils/dispatch.py`): a skipped slot does not spend an attempt, a half-open probe is reserved before a claim, and a permanent refusal is terminal instead of retried forever.
- **Unban and unmute revoke only the decision they read** (`tcbot/database/bans_db/_lifecycle.py`, `tcbot/database/mutes_db.py`): a re-ban or re-mute that lands after the command read is no longer lifted by a stale unban or unmute. Behavior changes: a superseded decision reports as already resolved instead of revoking the newer one.
- **A run with no deliverable target is closed instead of claimed forever** (`database/moderation_delivery.py`, `workers/enforcement.py`, `maintenance.py`): a disconnected or non-due target set now ends the run with an explicit reason, and a manual re-drive leaves permanent or inactive targets terminal.
- **Cache invalidation cannot resurrect a revoked role or locale** (`database/cache/twolevel.py`): generation guards, pending markers, tombstones, and a post-fetch check keep a read that overlaps a revocation from republishing the old value into either layer.
- **Concurrent moderation writes keep one active record** (`bans_db/`, `mutes_db.py`, `warns_db.py`, `queues_db.py`): lock ordering, conditional revokes, database-clock deadlines, and the active-role constraint prevent duplicate active bans, extended mutes, lost warnings, and stale promotion decisions.
- **Appeal and promotion decisions re-read the reviewer and target before the irreversible write** (`appeal_review.py`, `promote_decision.py`): a demoted reviewer or a promoted target can no longer approve, reject, grant, or revoke with a stale rank.
- **Callback prompts are bound to their message and owner** (`scope.py`, `guards.py`, moderation flows): a stale Cancel, Done, Skip, or decision button from an older prompt is acknowledged and ignored instead of acting on a newer flow.
- **A stale or foreign review card cannot settle another claim** (`workers/review_cards.py`, `notifications_db.py`): completion is bound to the claim's attempt and message id, and a cancellation returns the claim.
- **Configuration failures are reported in the correct startup stage; ambiguous chat/thread values normalize to unset** (`tcbot/__init__.py`, `tcbot/__main__.py`): an unset chat no longer carries a thread, and a missing API credential is not labelled as a logging failure.
- **The expired-mute appeal note names the mute** (`tcbot/database/schema/functions/moderation.sql`, `alembic/versions/0025_expiry_note.py`): an expired mute no longer records "Ban expired" on its withdrawn appeal.
- **Membership retention has one owner** (`tcbot/database/scheduler/jobs.py`): the daily erasure job no longer deletes memberships behind the operator-tunable retention policy.
- **The rich transport keeps chosen-chat keyboards and clears terminal ones** (`rich/button.py`, `rich/edit_msg.py`): a `switch_inline_query_chosen_chat` button keeps its query and chat-type flags, and an explicit empty markup removes the old keyboard on every edit path.
- **Overlong numeric targets are rejected instead of raising** (`tcbot/modules/helper/extraction/resolve.py`): a pasted token beyond Python's integer conversion limit resolves to no target.
- **Health reports polling, transport, and dependency state honestly** (`tcbot/alive.py`): a stopped polling loop, a parked Kurigram client, or an open circuit returns 503 instead of a green check.
- **Schema migrations preserve configured data and land in the configured schema** (`tcbot/database/migrations.py`, `alembic/env.py`, `tcbot/database/schema/`): a bootstrapped database receives views, functions, triggers, policies, and seed rows; operator-tuned retention and schedule rows are not reset; advisory lock scopes include the schema.

### Removed

- **The community rules feature** (`tcbot/modules/rules.py`, `tcbot/database/rules_db/`, `rules/`, `acknowledge/`, `alembic/versions/0023_remove_rules_feature.py`): `/rules`, `/tcrules`, rule publication, join acknowledgement, and the moderation rules picker are gone. Moderation goes from reason to proof. Revision 0023 drops the rules tables and objects.
- **The pre-consolidation moderation delivery modules** (`tcbot/database/enforcement_ledger.py`, `enforcement_sql.py`, `enforcement_recovery.py`, `tcbot/modules/helper/pipelines/moderation_enforcement.py`, `tcbot/modules/helper/pipelines/telegram_actions.py`, `tcbot/notification_worker.py`): the canonical owners are `tcbot/database/moderation_delivery.py`, `moderation_delivery_sql.py`, `tcbot/workers/enforcement.py`, `tcbot/workers/review_cards.py`, and `tcbot/telegram_actions.py`. No compatibility module or forwarding import was added.
- **The unused `enqueue_reconcile_run` SQL helper and the primary chat session GUC**: the database functions read the stored `community_settings.primary_chat_id`, and revision `0026_moderation_delivery` drops the retired function.
- **The webhook transport and its settings** (`tcbot/alive.py`, `config.env.example`, `.github/workflows/run-bot.yml`): the bot uses Kurigram long polling only; `WEBHOOK_URL` and `WEBHOOK_SECRET` are no longer read.
- **`python-telegram-bot`, MarkdownV2 helpers, Mongo-era code, Replit/Kilo deployment files, and the auto-fix workflow**: these paths are deleted, not wrapped. No compatibility module or forwarding import was added.
- **The static `COMMUNITY_*_URL` settings**: use the chat ids instead.

### Documentation

- **The fan-out guide imports the shared Telegram primitives from their canonical owner** (`.agents/rules/asyncio-gather-rules.md`): the example now uses `tcbot.telegram_actions` instead of the removed pipeline module.
- **The scheduler guides name the callable-reference purge boundary** (`docs/architecture/runtime.md`, `docs/flows/persistence.md`): both pages explain that the retired-module purge matches the stored `module:function` reference and never the live job id.
- **The persistence guide records the join-repair target and cancelled-retry contracts** (`docs/flows/persistence.md`): reuse re-runs the idempotent queue write, cancellation clears a retry deadline the terminal run cannot consume, and connect replay does not lift a revoked or expired decision.
- **The security guide states the no-op demote contract** (`docs/architecture/security.md`): a target that became Owner during the proof window is still refused, a changed staff role is reported as the live role, and the unban gate treats a surviving Owner as protected.
- **The Telegram reference records the current Context7 and official-documentation re-check** (`docs/reference/telegram-api.md`): Kurigram 2.2.28 is still unindexed in Context7, the Bot API query still returns changelog fragments, and the official `channels.editBanned` page still separates bot eligibility from the required chat administrator right.
- **The architecture, flow, and reference guides match the rich transport, Kurigram runtime, durable enforcement, cache contract, and the current migration head** (`docs/`, `AGENTS.md`). The worker and database ownership sections now name `tcbot/workers/`, `moderation_delivery.py`, and `tcbot/telegram_actions.py`.
- **The module-splitting rule prohibits forwarding re-exports** (`.agents/rules/code-style.md`): a split now requires updating callers to the focused submodule instead of keeping an old dotted path alive.
- **The Telegram reference records the installed version and authorization layers** (`docs/reference/telegram-api.md`): Kurigram 2.2.28, TL layer 234, bot-token identity, method eligibility, chat rights, target state, and the documented RPC errors. MTProto is not described as an authorization bypass.
- **The configuration reference and template list every runtime, test, and Compose setting** (`docs/reference/configuration.md`, `config.env.example`).

## Releases

### v7.x

- [7.1.0](docs/releases/v7.1.0.md)

### v6.x

- [6.9.0](docs/releases/v6.9.0.md)
- [6.8.0](docs/releases/v6.8.0.md)
- [6.7.0](docs/releases/v6.7.0.md)
- [6.6.1](docs/releases/v6.6.1.md)
- [6.6.0](docs/releases/v6.6.0.md)
- [6.5.1](docs/releases/v6.5.1.md)
- [6.5.0](docs/releases/v6.5.0.md)
- [6.4.0](docs/releases/v6.4.0.md)
- [6.3.0](docs/releases/v6.3.0.md)
- [6.2.0](docs/releases/v6.2.0.md)
