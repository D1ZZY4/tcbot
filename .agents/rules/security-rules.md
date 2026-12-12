# Security and Authorization Rules

This file defines authorization boundaries, role and identity safety, secret
handling, and compatibility guarantees for TCF Bot. Moderation authorization
is security-sensitive: a bypass can affect every connected group. Python style
and module boundaries live in [`code-style.md`](code-style.md), async patterns
live in [`asyncio-gather-rules.md`](asyncio-gather-rules.md), and validation
commands live in [`docs/operations/ci-cd.md`](../../docs/operations/ci-cd.md).

---

## Role Resolution and Authorization

- Resolve roles with `users_roles.get_effective_role(user_id)`.
- Use `guards.resolve_and_check()` for executor-versus-target checks.
- Do not chain owner, admin, and role checks manually in handlers.
- Do not compare role ranks inline in command modules.
- Use `ROLE_LABEL` for user-facing role labels.
- Use `identity.classify`, `identity.refuse_message`, and
  `identity.staff_notice` for self, bot, Telegram, Owner, and staff branches.
- Call `Demote.execute(..., trigger="ban"|"kick"|"mute")` before banning, kicking,
  or muting a target who holds a federation role. This demote-before-enforce
  step is best-effort by design: when the role lookup or demote itself fails,
  enforcement still runs (so a transient database outage cannot block the
  moderation action) and the failure is logged loudly. The target may
  therefore keep a role until the join-time enforcement in `greeting.py`
  (notices and repair queueing in `helper/join_enforcement.py`) or a
  manual `/tcdemote` repairs it; the enforcement itself is never blocked by
  the demote failure. The executor verify read after the demote is different:
  when that fresh role read itself fails, ban, kick, mute, and warn-threshold
  abort fail closed (and the worker defers the same way), because proceeding
  could leave a surviving lower role beside the fresh decision that no later
  gate would catch. Unban and appeal-approve paths instead fail closed on
  the same failures.
- Developer and Moderator are assignable roles; Owner and Admin are the governing tiers.
- Admin promotion requests use `queues_db` and the existing promotion workflow.
- Role lookup failures must reject the action (fail closed); never treat a
  failed lookup as a user with no role.
- Preserve `asyncio.CancelledError` in role lookups; re-raise instead of
  converting it into a role result.
- Guard primary groups with `cfg.is_primary_group()`; never inline the
  main/exec tuple check.

## Secrets and Credentials

- Never hardcode bot tokens, database URIs, API keys, passwords, webhook
  secrets, deployment chat IDs, or other credentials.
- Do not log or document secrets, tokens, credentials, raw private input, or
  private chat identifiers.
- Do not print or log secrets from handlers, jobs, or database helpers.
- Keep runtime secrets in environment variables or the platform secret manager.
- Never edit or commit `config.env` during normal work.
- Do not commit tokens, database URIs, API keys, passwords, or private chat IDs
  that should remain secret.

## Compatibility

- Preserve backward compatibility for externally observable production moderation, role, and database behavior unless an approved breaking change is required.
- Compatibility applies to documented behavior, persisted data, and intentionally public interfaces. It does not require preserving obsolete internal Python import paths after a source-module move.
- When an internal symbol moves, update callers to import directly from its defining source module. Do not add re-imports, re-exports, forwarding modules, or compatibility aliases solely to keep the old internal path working; follow `code-style.md`.
- Do not remove meaningful behavior merely to silence a warning.
- Treat every moderation flow change as potentially high impact: verify success
  and failure paths, alternate entry points, and state transitions.
- `alive.py` exposes keep-alive, health, and the optional metrics endpoint.
  `/metrics` is registered only when `prometheus-client` is installed through
  the observability extra. `/health` reports `503` while a dependency is
  degraded; do not weaken that signal.
