# Asyncio Gather-First, Concurrency, and Fan-Out Rules

This document defines the mandatory asynchronous execution, concurrency-first orchestration, structured task management, parallel database and backend access, Telegram fan-out, timeout, cancellation, startup, shutdown, and background job standards for TCF Bot.

The governing performance rule is **concurrency by default for independent asynchronous I/O**: when operations do not depend on one another, can safely overlap, and fit within the configured resource budget, they must be started concurrently instead of being needlessly awaited one after another. The implementation must deliberately select `asyncio.gather()`, `asyncio.TaskGroup`, `gather_bounded()`, `fan_out()`, or another appropriate asyncio primitive according to the workload and its failure contract.

This is a mandatory whole-application execution standard, not an optional optimization reserved for selected or merely latency-sensitive features. It covers every asynchronous path in TCF Bot: update dispatch, middleware, filters, command and message handlers, callback queries, rich-message data assembly and formatting dependencies, application services, pipelines, database access, HTTP and other external backends, Redis, cache operations, initialization, scheduled jobs, workers, and shutdown-related work.

**Gather-first rule:** whenever two or more asynchronous operations are independent, their inputs are available, their side effects can safely overlap, and their combined work fits the applicable resource budget, they must be started concurrently. `asyncio.gather()` is the default primitive for a small, fixed set of independent awaitables whose ordered results are needed and whose failure semantics are acceptable. Use `asyncio.TaskGroup`, `gather_bounded()`, `fan_out()`, queues, worker pools, or other appropriate asyncio/project primitives when their lifecycle, scale, or failure semantics require them. Unnecessary sequential `await` chains are prohibited throughout the application.

This is not a blind instruction to wrap every function in `asyncio.gather()`. A single operation is awaited directly; dependent steps remain ordered; atomic transactions remain within their owning transaction; CPU-only formatting is not made faster by `gather()`; and unbounded task creation is not an acceptable substitute for capacity planning. These are execution-correctness boundaries, not reasons to avoid concurrency where it is safe.

The primary performance objective is the lowest practical end-to-end latency, minimal queueing, high throughput, and stable performance while handling many simultaneous users, updates, and background tasks. Optimize the complete critical path, not merely isolated functions. **Zero latency cannot be guaranteed or claimed.** Network propagation, remote services, database execution, queueing, rate limits, scheduling, and hardware impose non-zero costs. The engineering target is to remove avoidable waits and approach the lowest latency the system can actually achieve.

Speed is a primary design and review objective, but it does not override correctness, data integrity, security, cancellation safety, Telegram limits, or real downstream capacity. A faster-looking implementation that races, drops updates, corrupts state, exhausts pools, or increases tail latency is not an optimization.


Its primary objectives are to:

- Maintain a responsive, non-blocking event loop.
- Minimize avoidable sequential I/O waits and reduce user-visible latency.
- Enforce bounded concurrency and predictable resource consumption.
- Prefer structured concurrency over unmanaged task execution.
- Make failure propagation, partial failures, and cancellation explicit.
- Prevent database session conflicts and connection pool exhaustion.
- Respect Telegram API limits and federation-wide operational constraints.
- Provide consistent observability, graceful shutdown, and reliable recovery.
- Require a concurrency review for every asynchronous workflow and every code path that performs multiple I/O operations, not only latency-sensitive workflows.
- Maximize useful overlap without violating ordering, atomicity, rate limits, or downstream capacity.
- Design for high concurrent-user and high task-volume workloads with bounded queues, fair admission, and predictable overload behavior.
- Track end-to-end latency and tail latency across the complete request path, including queue and pool wait time.

These rules apply to asynchronous handlers, application services, domain pipelines, database helpers, backend and cache operations, Telegram operations, application initialization, scheduled jobs, and background workers.

**Related project documentation:**

- Handler authorization and permission boundaries: [`security-rules.md`](security-rules.md).
- Python conventions, typing, module boundaries, and direct-source imports without re-export layers: [`code-style.md`](code-style.md).
- CI/CD and validation requirements: [`docs/operations/ci-cd.md`](../../docs/operations/ci-cd.md).

---

## 1. Core Async Principles

All asynchronous application code must follow these principles.

### 1.1 Event Loop Safety

The application owns its asyncio event loop. Application components must cooperate with that lifecycle rather than creating independent event loops.

Rules:

- Keep asynchronous execution asynchronous from entrypoint to completion.
- Always `await` coroutine calls unless they are deliberately scheduled and supervised.
- Never call `asyncio.run()` inside handlers, database helpers, services, pipelines, or scheduled jobs.
- Never block the event loop with synchronous I/O, long-running CPU operations, or blocking waits.
- Do not create independent event loops to work around an existing asynchronous integration.
- Use the application's established lifecycle for startup, shutdown, and resource management.

### 1.2 Concurrency Is Not Parallel CPU Execution

`asyncio` provides cooperative concurrency. It does not automatically execute CPU-bound Python code in parallel.

Use concurrency for independent operations involving asynchronous I/O, such as:

- Telegram API requests.
- Asynchronous database queries.
- Asynchronous network requests.
- Independent external service lookups.
- Concurrent domain operations with explicitly defined failure semantics.

Use appropriate worker infrastructure for CPU-bound operations.

Concurrency improves overlap of asynchronous I/O waits; it does not make CPU-bound Python code execute in parallel or guarantee that adding tasks makes a workload faster.

### 1.3 Resource Ownership

Every asynchronous operation must have a clear owner responsible for its lifecycle.

The owner must define:

- When the operation starts.
- How many concurrent operations are allowed.
- How failures are propagated or isolated.
- What happens when the caller is cancelled.
- How timeouts are enforced.
- How resources are released.
- How the operation is observed and stopped.
- Which shared concurrency, connection-pool, rate-limit, and queue budgets apply.
- Whether the operation is independent, ordered, idempotent, and safe to overlap.

Unmanaged fire-and-forget execution is prohibited.

### 1.4 Mandatory Whole-Application Gather-First Execution

Every asynchronous execution path in TCF Bot must be reviewed for safe concurrency. This is a universal implementation requirement, not an optional optimization and not a rule limited to commands, selected modules, or latency-sensitive workflows.

Rules:

- Whenever two or more independent asynchronous I/O operations are ready to run, start them concurrently by default. Do not await them one after another without a concrete dependency, consistency, ordering, rate-limit, or capacity reason.
- For a small, fixed set of independent awaitables whose ordered aggregate results are needed and whose failure semantics are acceptable, use `asyncio.gather()` as the default.
- Use `asyncio.TaskGroup` when child tasks belong to one logical operation and must share a structured lifetime, especially when a child failure must cancel unfinished siblings.
- Use `gather_bounded()` for supported bounded database workloads and `fan_out()` for federation-wide Telegram operations. Use bounded queues or fixed worker pools for large or streaming workloads. Do not replace project-level controls with unrestricted `asyncio.gather()`.
- Apply this rule throughout update dispatch, middleware, filters, commands, messages, callback queries, rich-message data loading, services, pipelines, database access, backend integrations, Redis, caches, initialization, scheduled jobs, workers, and all other asynchronous subsystems.
- In handlers and services, gather independent context, permission, profile, settings, locale, metadata, and domain reads when they are required by the same response and can safely run concurrently.
- In rich-message and response assembly, concurrently resolve independent asynchronous data dependencies before deterministic rendering. Do not turn ordinary synchronous string or markup formatting into artificial tasks.
- Prefer a batch query, bulk API, Redis pipeline, or native backend batching when it reduces round trips and is semantically correct. Concurrency is the default for independent calls when batching is unavailable or inferior.
- Keep dependent steps sequential. Start a dependent step only after the required values or state are available. Keep writes ordered when they affect the same consistency boundary.
- Do not create nested or per-record task explosions. Concurrency must have a clear owner and coordinated process-wide resource budgets.
- Do not add asyncio tasks to CPU-bound Python work and expect them to execute in parallel. Use the appropriate thread, process, or worker model when profiling demonstrates a CPU bottleneck.
- Never wrap a single awaitable or a purely synchronous function in `gather()` without a concrete technical reason. The requirement is concurrent execution of independent work, not decorative use of an API.
- Do not claim that `asyncio`, `gather()`, caching, batching, or any other optimization guarantees zero latency.

The whole-application concurrency audit must cover, where applicable:

- Incoming update scheduling, handler dispatch, middleware, filters, and authorization checks.
- Command, message, callback-query, inline-keyboard, and other Telegram handlers.
- Rich-message data dependencies, response context resolution, localization, formatting inputs, and Telegram send/edit operations.
- Service and domain-pipeline orchestration.
- Independent database reads and supported bounded database writes.
- Telegram requests and federation fan-out.
- Independent HTTP, Redis, cache, storage, and other backend calls.
- Independent application startup, client creation, connection initialization, and resource readiness steps.
- Independent worker items, scheduled-job subtasks, and shutdown cleanup operations where safe.

For every group of independent awaitables kept sequential, the implementation or review must identify the concrete dependency, consistency requirement, rate limit, resource constraint, client limitation, or measured reason that prevents concurrent execution. A preference for sequential code or failure to consider concurrency is not sufficient justification.

---

## 2. Pattern Selection

Choose the concurrency primitive based on the required execution and failure semantics, not simply because several operations can run simultaneously.

| Situation | Preferred pattern |
|---|---|
| One independent asynchronous operation | Direct `await` |
| A small, fixed set of independent operations requiring ordered aggregate results and acceptable `gather()` failure semantics | `asyncio.gather()` |
| A few independent operations that must share one lifecycle or fail-fast sibling cancellation | `asyncio.TaskGroup` |
| Large or bounded database workloads | `gather_bounded()` |
| Federation-wide Telegram operations | `tcbot.utils.dispatch.fan_out()` |
| User-driven multi-step workflows | Domain-specific asynchronous pipeline |
| Sequential operations with dependencies | Sequential `await` |
| Long-running application-owned workers | Supervised background task lifecycle |
| Scheduled expiration, cleanup, or maintenance | APScheduler through `tcbot/database/scheduler/` |
| Blocking I/O | `asyncio.to_thread()` when appropriate |
| CPU-intensive processing | Managed process pool or dedicated worker |

**Selection requirements:**

- Prefer structured concurrency when tasks belong to the same operation and should terminate together.
- Use `gather()` for small, independent awaitable sets when ordered aggregate results are needed and its exception and cancellation behavior is intentional.
- Use bounded execution for potentially large workloads.
- Preserve sequential execution whenever ordering, transaction integrity, or dependencies require it.
- Never introduce concurrency merely to reduce the apparent number of `await` statements.
- Do not use `TaskGroup` or `gather()` as decoration around a single operation.
- Do not stack per-handler semaphores, per-helper semaphores, and global semaphores without defining how their limits interact.

### 2.1 Dependency and Concurrency Planning

Before implementing a multi-step workflow, identify its dependency graph rather than assuming that source-code order is required execution order.

Rules:

- Identify which inputs are available at entry, which operations depend on those inputs, and which outputs are required by later steps.
- Run independent nodes in the same dependency layer concurrently.
- Await a layer's required results before starting the next dependent layer.
- Keep state-changing operations ordered when they affect the same record, transaction, Telegram entity, or externally visible state.
- Prefer a single batch operation when the backend can fetch or mutate the required data more efficiently than many concurrent round trips.
- Bound fan-out before work is scheduled, not only after tasks have already been created.
- Avoid nested concurrency limits that multiply the effective number of in-flight operations.

### 2.2 Startup and Resource Initialization

Application startup must use concurrency for independent initialization steps, but must respect dependencies and readiness requirements.

Rules:

- Build an explicit startup dependency order for configuration, logging, database engines and session factories, Redis/cache clients, Telegram clients, dispatch infrastructure, workers, and the scheduler.
- Initialize independent resources concurrently when the pinned integration permits it and the resources do not depend on each other's readiness.
- Initialize dependent resources only after their prerequisites are ready.
- Do not start handlers, workers, or scheduled job production before the services they require are ready.
- Use structured task ownership for concurrent initialization. A startup failure must stop sibling initialization work and trigger cleanup for resources that were already created.
- Make initialization idempotent where practical and prevent duplicate clients, pools, schedulers, or workers.
- Keep startup bounded by explicit connection and initialization timeouts.
- Do not parallelize migrations, schema changes, or other operations whose ordering and exclusivity are part of their correctness contract.

---

## 3. Asynchronous Handler Design

Handlers are lightweight application entrypoints and orchestration boundaries.

They should validate the incoming request, obtain the required context, delegate domain operations, and construct the appropriate response.

Persistence belongs in `tcbot/database/` domain helpers. Shared formatting belongs in reusable helpers. Multi-step domain workflows belong in appropriately named modules under `tcbot/modules/helper/pipelines/`.

Rules:

- Keep handlers small, typed, and asynchronous.
- Separate request validation, authorization, domain execution, persistence, and presentation.
- Follow `security-rules.md` for all authorization and permission requirements.
- Guard optional update, message, user, and chat context before accessing it.
- Use the actual API exposed by the pinned Kurigram integration and project context types.
- Do not assume PTB-specific accessors such as `effective_message`, `effective_user`, or `effective_chat` unless they are explicitly implemented by the current project abstraction.
- Do not introduce compatibility shims solely to preserve obsolete framework conventions.
- Avoid direct SQL, database session management, and duplicated persistence logic in handlers.
- Await all Telegram API and database operations.
- Start independent context lookups and independent domain reads concurrently using `asyncio.gather()` by default for small fixed sets, or the correct structured/bounded primitive when required, instead of adding avoidable sequential round trips.
- Keep handler execution non-blocking and avoid slow setup, repeated context lookups, or synchronous I/O on the update path.
- Do not create unmanaged background work from a handler.
- Do not catch and suppress unexpected failures merely to keep the handler returning successfully.
- Do not serialize unrelated updates globally unless the application contract requires it. Preserve ordering only at the narrowest required scope, such as a specific entity or workflow.
- Do not create one task per incoming update manually when the Telegram framework already owns handler scheduling and concurrency.

A handler may orchestrate multiple domain helpers, but it must not become an alternative implementation of their business logic.

### 3.1 Service and Pipeline Orchestration

Application services and domain pipelines must apply the same concurrency-first standard as handlers. Moving work into a service does not make unnecessary sequential I/O acceptable.

Rules:

- Orchestrate independent service calls concurrently when their inputs are already available.
- Keep the dependency graph visible and avoid hiding unrelated serial network or database round trips inside helper chains.
- Return typed results and preserve explicit failure semantics when aggregating concurrent operations.
- Do not parallelize steps that share mutable domain state or rely on the result of a previous step.
- Ensure every multi-await service or pipeline has an explicit dependency graph and gather-first review.
- Keep transactions inside the database helper or unit of work that owns them; do not fan out pieces of one transaction into separate tasks.
- Avoid redundant nested `gather()` calls when one orchestration boundary can own the concurrency and deadline.

### 3.2 Backend, HTTP, Redis, and Cache Operations

All backend I/O must use the asynchronous client and connection-pooling abstractions already established by the project.

Rules:

- Use native asynchronous clients for network I/O. Do not call synchronous HTTP, Redis, or other network clients from the event loop.
- Reuse application-scoped clients and connection pools when supported by the client library; do not construct a new client or connection pool for every handler call.
- Run independent backend requests concurrently when their inputs and side effects are independent.
- Prefer backend batch operations, Redis pipelines, multi-key commands, or equivalent native batching when they are supported by the pinned client version and reduce round trips without changing semantics.
- Apply explicit connection limits, request timeouts, overall deadlines, and bounded concurrency.
- Keep retry policy, circuit breakers, and error classification at the established project boundary. Do not multiply retries across nested helpers.
- Treat cache misses, stale values, and cache invalidation as domain behavior. Concurrent cache refreshes must not cause uncontrolled stampedes or overwrite newer state with stale results.
- Do not assume that a network timeout proves the remote operation did not happen.

### 3.3 Rich-Message and Response Assembly

Rich messages, formatted responses, keyboards, status panels, summaries, and other composed Telegram outputs must follow the same gather-first execution rule. Message composition must not become a hidden source of sequential database or backend round trips.

Rules:

- Identify all asynchronous data required to render the response, including user and chat profiles, roles and permissions, locale, settings, feature flags, counters, statistics, metadata, and independent domain records.
- When those data sources are independent, load them concurrently with `asyncio.gather()` for a small fixed set, or with the appropriate bounded/structured primitive for larger or failure-coupled work.
- Do not fetch each rich-message field, keyboard label, status counter, or profile item sequentially when the inputs are independent.
- Prefer a consolidated database query, batch lookup, cache multi-get, or backend pipeline when it reduces round trips and preserves the required consistency.
- Separate asynchronous data collection from deterministic rendering. Once the required data is available, construct text, entities, markup, and inline keyboards without inventing tasks for ordinary synchronous formatting.
- If a rendering component itself requires independent asynchronous data, start those data operations concurrently at the composition boundary instead of awaiting each component serially.
- Preserve stable field ordering, markup structure, escaping rules, localization behavior, and output determinism regardless of task completion order.
- Handle optional data according to an explicit partial-result contract. Do not silently replace required data with placeholders after unexpected failures.
- Avoid N+1 lookups while rendering lists, tables, leaderboards, group summaries, or multi-user views. Fetch in batches or use bounded concurrency when batching is unavailable.
- Do not perform unnecessary database or backend work merely to decorate a message. Cache reusable read-only context with correct invalidation and freshness rules.
- Keep Telegram send/edit calls awaited and supervised. Send independent messages concurrently only through the approved bounded Telegram dispatch/rate-limit path.

A rich-message implementation that loads five independent pieces of data through five serial `await` statements must be redesigned to overlap those I/O operations unless a documented dependency or consistency requirement prevents it.

### 3.4 Per-Update and Per-Entity Ordering

Concurrency should improve throughput across independent updates without breaking ordering where it matters.

Rules:

- Allow unrelated chats, users, and domain entities to make progress concurrently within framework and application limits.
- Serialize operations only when the same entity or workflow requires an ordered state transition.
- Use explicit per-key coordination only when required; do not introduce a global lock that serializes the entire bot.
- Keep lock hold times short and avoid holding application locks across unrelated network calls or slow database operations.
- Do not use `asyncio.gather()` to race updates that mutate the same state without a consistency mechanism.

### 3.5 Middleware, Filters, and Update Dispatch

The complete update path before and around a handler is part of the performance-critical application architecture. Middleware, filters, permission checks, context builders, and dispatch configuration must not introduce avoidable serial I/O or global head-of-line blocking.

Rules:

- Review asynchronous work in every middleware, filter, authorization hook, context resolver, and handler wrapper for independent I/O that can be gathered.
- Avoid repeated database reads across middleware and handlers. Reuse a request-scoped context or approved cache rather than fetching identical values multiple times.
- Run independent filter or metadata lookups concurrently when the framework's filter semantics and side-effect contracts permit it. Preserve required short-circuit behavior when later checks depend on earlier results or are intentionally skipped.
- Configure the pinned Kurigram integration's supported update/handler concurrency mechanism to allow unrelated updates to progress concurrently. Do not invent configuration names or create a second competing dispatcher.
- Do not add a global application lock or serial queue for all updates. Scope ordering and locks to the chat, user, record, or workflow that actually requires them.
- Ensure each update has bounded work, deadlines, and a clear overload path. A burst of updates must not create an unbounded number of tasks or exhaust database and Telegram connection pools.
- Keep framework-managed handler scheduling as the owner of incoming update tasks unless the project has an explicitly supervised alternative.

### 3.6 Multi-User and High-Task-Volume Execution

TCF Bot must be designed to keep making progress when many users, chats, callbacks, and background tasks are active at the same time.

Rules:

- Permit independent users, chats, and update types to execute concurrently within a deliberate capacity budget.
- Avoid global serialization and head-of-line blocking. A slow operation for one chat must not unnecessarily block unrelated chats.
- Apply per-resource limits for PostgreSQL, Redis, Telegram, HTTP services, filesystem work, and CPU workers instead of using one arbitrary concurrency value for all workloads.
- Use bounded admission, queues, or fixed worker pools for bursts and large task sets. Bound the number of queued items as well as the number of active operations.
- Apply backpressure or an explicit overload response when capacity is exhausted. Do not silently accumulate unlimited work in memory.
- Preserve fairness so one noisy chat, user, or bulk job cannot consume all capacity needed by normal updates. Use per-key or per-class quotas where the architecture requires them.
- Isolate long-running or low-priority jobs from latency-sensitive update handling when they would otherwise compete for the same constrained resources.
- Avoid unnecessary task creation, duplicate work, cache stampedes, and retry storms under load. Use request coalescing or single-flight coordination where repeated identical work can safely share one result.
- Tune concurrency using representative load tests and live measurements, not by setting every limit to an arbitrarily large number.
- Define overload behavior, queue limits, shutdown behavior, and recovery behavior for each long-lived worker system.

---

## 4. Structured Concurrency with `asyncio.TaskGroup`

`asyncio.TaskGroup` is the preferred primitive for concurrent operations that belong to the same logical execution scope.

It is available in Python 3.11 and later and is part of the standard asyncio API supported by the project's Python 3.14+ baseline.

### 4.1 Preferred Usage

Use `TaskGroup` when:

- Multiple independent operations must complete before continuing.
- Their lifecycle belongs to the current operation.
- A failure should cancel the remaining sibling operations.
- The caller must not leave unfinished child tasks behind.
- Resource cleanup and exception propagation must be predictable.

Example:

```python
async def resolve_moderation_context(
    executor_id: int,
    update: Update,
    args: list[str],
    ctx: Ctx,
) -> tuple[Role, Target]:
    async with asyncio.TaskGroup() as group:
        role_task = group.create_task(
            db.users_roles.get_effective_role(executor_id),
            name="resolve-executor-role",
        )

        target_task = group.create_task(
            extraction.extract_target(ctx, args),
            name="resolve-moderation-target",
        )

    return role_task.result(), target_task.result()
```

The example is illustrative and must use the exact project types and Kurigram integration interfaces.

### 4.2 Failure Semantics

When a task inside a `TaskGroup` raises an exception other than `CancelledError`:

- The remaining unfinished sibling tasks are cancelled.
- The task group waits for its child tasks to finish.
- Failures are propagated through an exception group when appropriate.
- The task group does not exit while its managed children are still running.

Rules:

- Do not catch and suppress exceptions inside child tasks unless partial success is explicitly part of the contract.
- Handle `ExceptionGroup` at an appropriate application or domain boundary.
- Use `except*` when selective handling of grouped exception types is necessary.
- Avoid converting unexpected failures into successful-looking return values.
- Keep child task execution independent whenever practical.

### 4.3 Task Naming

Name important concurrent tasks when doing so improves diagnostics.

Task names should describe the operation rather than contain user-controlled content or sensitive information.

Examples:

```python
name="load-user-profile"
name="resolve-target-chat"
name="refresh-group-metadata"
```

Avoid excessively detailed names that create high-cardinality observability data.

---

## 5. Parallel Work with `asyncio.gather()`

`asyncio.gather()` remains supported and useful. However, its behavior must not be confused with structured concurrency.

### 5.1 Basic Usage

Use `gather()` for a small collection of independent awaitables when aggregate ordered results are required and its failure behavior is acceptable.

```python
role, user_locale = await asyncio.gather(
    db.users_roles.get_effective_role(executor_id),
    db.settings_db.get_user_locale(executor_id),
)
```

Rules:

- Use `gather()` as the standard simple aggregation primitive for a small, fixed set of independent asynchronous operations when all results are required and its failure behavior is acceptable.
- Only execute independent operations concurrently.
- Preserve the original input order when consuming aggregated results.
- Avoid sharing mutable state between concurrent operations.
- Ensure every operation has an appropriate timeout and resource boundary.
- Do not parallelize dependent operations.
- Prefer `TaskGroup` when sibling operations should share a single failure and cancellation lifecycle.
- Use `gather_bounded()` or another approved bounded worker pattern instead of passing a large or unbounded collection directly to `gather()`.
- Do not wrap a single awaitable in `gather()` without a concrete API or orchestration reason.

### 5.2 Exception Behavior

By default, `asyncio.gather()` propagates the first exception raised by its awaitables.

An important distinction:

**Other submitted awaitables are not automatically cancelled when one awaitable raises an exception.**

They may continue executing after the caller has already received the exception.

Cancellation behavior is distinct:

- If the `gather()` call itself is cancelled, all submitted awaitables that have not completed are cancelled.
- If an individual submitted `Task` or `Future` is cancelled, it is treated as though it raised `CancelledError`; the `gather()` call itself is not thereby cancelled, and its other awaitables are not automatically cancelled.

This can cause:

- Operations continuing after the handler exits.
- Unexpected side effects after a failure.
- Additional sibling failures may not be surfaced through the original await point.
- Resources remaining occupied longer than expected.
- Confusing application shutdown behavior.

Therefore:

- Never assume `gather()` provides TaskGroup-style sibling cancellation.
- Do not use it for coordinated side-effecting operations when unfinished siblings must stop after a failure.
- Do not assume calling `gather.cancel()` after it has already propagated an exception will cancel the remaining operations.
- Prefer `TaskGroup` whenever a shared lifecycle is required.

### 5.3 `return_exceptions=True`

Only use `return_exceptions=True` when partial results are an intentional part of the operation's contract.

Every returned element must be inspected before it is treated as a successful result.

Rules:

- Distinguish returned values from returned exceptions.
- Handle only explicitly anticipated error categories.
- Preserve unexpected exceptions for the appropriate reporting boundary.
- Never silently replace failed results with success defaults.
- Never treat cancellation as an ordinary operational failure.
- Do not use exception objects as if they were valid domain results.

Remember that cancellation-related exceptions require special treatment. `asyncio.CancelledError` is derived from `BaseException`, not ordinary `Exception`.

For ordinary structured work, prefer `TaskGroup` instead of using `return_exceptions=True` as a workaround for unclear failure handling.

### 5.4 Mandatory `gather()` Review

For every function, handler, service, pipeline, middleware, filter, callback, rich-message builder, backend workflow, database helper, worker, and scheduled job that contains two or more independent asynchronous operations, implementation and review must explicitly consider concurrent execution. `asyncio.gather()` is the default for a small, fixed set of independent awaitables when all results are required and its failure semantics fit. This applies across the whole bot, not only to workflows labeled latency-sensitive.

Rules:

- If a small, fixed set of independent operations needs all results and ordinary `gather()` failure semantics are acceptable, use `asyncio.gather()` rather than serial awaits.
- If sibling cancellation and one shared operation lifetime are required, use `TaskGroup` instead.
- If the set is large or dynamically sized, use bounded execution rather than unrestricted `gather()`.
- If the operations are federation-wide Telegram requests, use `fan_out()`.
- If the operations are dependent, state-changing within one consistency boundary, or part of one transaction, preserve the required ordering.
- A decision not to use concurrency must have a concrete correctness, resource, rate-limit, or measured-performance reason. “Sequential is easier to write” is not sufficient.

---

## 6. Bounded Concurrency and Fan-Out

Concurrency must be bounded according to the capacity and behavior of the downstream system.

A workload is not considered bounded merely because it contains a semaphore.

### 6.1 Bounded Execution Requirements

Rules:

- Never create an unrestricted number of tasks for large group, user, or record collections.
- Use `gather_bounded()` for project-supported bounded database bursts.
- Use `fan_out()` for federation-wide Telegram operations.
- Use a fixed-size worker pool or bounded queue for large dynamic workloads.
- Prefer incremental consumption over eagerly creating thousands of coroutine objects.
- Keep concurrency limits configurable and aligned with actual downstream capacity.
- Avoid creating multiple independent concurrency controls that collectively exceed the intended process-wide limit.

A semaphore limits the number of operations inside its protected section. It does not automatically limit the number of tasks already created.

Additionally, a semaphore created separately for each handler invocation does not enforce a process-wide concurrency limit.

Use the project's shared dispatcher or centralized resource controls when a global limit is required.

### 6.1.1 Avoiding Concurrency Multiplication

Concurrency limits must be designed as one resource budget across the application, not as unrelated local numbers.

Rules:

- Define process-wide limits for scarce resources such as database connections, Telegram requests, and external HTTP connections.
- When running multiple application replicas, account for the aggregate connection pools and concurrent requests across all replicas; a process-local semaphore does not enforce a deployment-wide limit.
- Coordinate per-handler, per-worker, per-service, and global limits so their combined in-flight work cannot overwhelm the downstream system.
- Avoid nested fan-out where each parent task launches another full-sized fan-out without a shared budget.
- Avoid creating all child tasks first and relying on a semaphore only to limit the protected operation.
- Prefer a bounded queue or fixed worker pool for large streaming workloads.
- Expose concurrency limits through the established configuration system where operational tuning is required.
- Do not increase concurrency to hide slow queries, missing indexes, poor batching, or an undersized downstream service.

### 6.2 Database Concurrency

Database concurrency must respect:

- Connection pool capacity.
- Maximum database connections.
- Transaction lifetime.
- Query execution cost.
- Database server capacity.
- Circuit breaker and timeout policies.

Never create more concurrent database work than the configured database infrastructure can reasonably sustain.

Avoid N+1 query patterns disguised as parallel execution. Prefer an appropriately designed batch query when several records can be retrieved together.

Rules:

- For independent database reads that cannot reasonably be combined into one query, run them concurrently with separate session scopes and the configured database concurrency limit.
- For independent writes, verify idempotency, uniqueness constraints, locking behavior, and transaction boundaries before enabling concurrent execution.
- For the same user-facing operation, gather independent database read helpers rather than awaiting them serially, provided each helper obtains an independent session and the aggregate pool budget allows it.
- Prefer a single projection or batch query for rich-message, profile, permission, dashboard, and summary data when it avoids multiple database round trips.
- Do not queue database work without a bounded admission policy; pool wait time is part of end-to-end latency.

### 6.3 Capacity, Backpressure, and Fairness

High concurrency must translate into useful throughput rather than a larger backlog. The application must manage active work and waiting work explicitly.

Rules:

- Define capacity separately for incoming updates, database operations, Telegram requests, Redis, external HTTP clients, and CPU workers.
- Bound both active operations and pending queue depth. A semaphore alone does not prevent an unbounded number of waiting tasks.
- Use bounded queues and a fixed number of workers for sustained or streaming workloads.
- Apply backpressure before the process reaches memory, connection-pool, or downstream-service exhaustion.
- Keep interactive user updates ahead of maintenance or bulk work where priority separation is required, without starving background jobs indefinitely.
- Use per-chat, per-user, or per-workload fairness controls when a single source can overwhelm shared capacity.
- Monitor queue wait time separately from execution time. Rising queue wait time is a saturation signal, not a reason to create unlimited additional tasks.
- Handle overload deliberately through bounded waiting, controlled rejection, retry-after behavior, or deferral to a durable job queue.
- Ensure replicas and processes collectively stay within database and external-service limits. Process-local limits must be multiplied by the deployment replica count during capacity planning.

---

## 7. Multi-Group Telegram Fan-Out

Federation-wide Telegram actions must use the project's centralized dispatch implementation:

`tcbot.utils.dispatch.fan_out()`

Do not replace its project-level guarantees with raw `asyncio.gather()`.

### 7.1 Standard Usage

```python
from tcbot import database as db, telegram_actions
from tcbot.utils.dispatch import count_transient_errors, fan_out

active_groups = await db.groups_db.active_groups()

results = await fan_out(
    [
        telegram_actions.ban_member(ctx.bot, group["chat_id"], target_id)
        for group in active_groups
    ]
)

failed = count_transient_errors(results)
```

This example assumes the existing dispatcher contract and must remain aligned with its actual implementation.

### 7.2 Required Dispatcher Guarantees

`fan_out()` must provide the following guarantees:

- Bounded concurrent Telegram operations.
- Stable result ordering corresponding to the input ordering.
- Per-operation failure isolation.
- No single ordinary group failure aborting the remaining federation operations.
- Explicit handling of expected and unexpected failures.
- Cancellation propagation when the calling operation or application is cancelled.
- No accidental swallowing of application-level cancellation.
- Consistent integration with Telegram rate limiting, timeout, and circuit breaker policies.

The helper must not turn unexpected infrastructure errors into indistinguishable successful results.

### 7.3 Error Classification

Differentiate operational outcomes.

Examples include:

| Outcome | Treatment |
|---|---|
| Successful Telegram operation | Success |
| Target already in the desired state | Expected no-op when applicable |
| Missing administrator permissions | Permanent group-specific failure |
| Invalid target or group identifier | Validation or permanent failure |
| Telegram rate limiting | Respect the server-provided wait policy |
| Temporary network failure | Retry only when safe and eligible |
| Telegram service failure | Classify according to retry policy |
| Operation timeout | Treat the outcome as potentially uncertain |
| Application cancellation | Propagate cancellation |

Use `count_transient_errors()` for its defined transient-error metric.

Do not interpret that metric as the total number of failed groups.

### 7.4 Reporting and Auditing

Federation-wide operations must preserve operational visibility.

Where applicable, record:

- Total targeted groups.
- Successfully completed operations.
- Expected no-op outcomes.
- Permanent failures.
- Transient failures.
- Timed-out or uncertain outcomes.
- Retry attempts.
- Operation duration.

Provide partial-failure summaries to staff when the outcome affects moderation or federation management.

Important moderation operations must follow the project's audit requirements.

### 7.5 Rate Limiting and Retry Policies

Telegram rate limits must be respected across concurrent operations.

Rules:

- Use the existing Telegram-aware dispatch and rate-limiting infrastructure.
- Respect server-provided retry delays.
- When multiple processes or replicas share the same Telegram bot identity, do not assume process-local rate limiters enforce the global Telegram budget; use the established shared coordination or deployment strategy.
- Never implement aggressive retry loops.
- Retry only explicitly classified transient failures.
- Use bounded retries and an overall operation deadline.
- Use exponential backoff with jitter where application-level retry is required.
- Do not retry permission, validation, or other permanent failures.
- Do not retry a side-effecting request merely because its response timed out. The remote operation may already have succeeded.
- Require idempotency or state verification before repeating operations with uncertain outcomes.

Avoid duplicating retry behavior already implemented by Kurigram or the project's dispatch layer.

---

## 8. Timeouts and Deadlines

All potentially unbounded external operations must have an explicit timeout or deadline policy.

Python's `asyncio.timeout()` and `asyncio.timeout_at()` are preferred for scoped asynchronous deadlines.

### 8.1 Timeout Selection

Use different timeout budgets for different operation categories.

Examples:

- External Telegram lookups.
- Database operations.
- External HTTP requests.
- Domain workflows.
- Multi-group moderation operations.
- Background processing.

Rules:

- Use the existing `cfg` configuration system.
- Use dedicated settings with names that describe their actual purpose.
- Do not hardcode timeout literals in application logic.
- Do not reuse unrelated settings merely because they contain duration values.
- A debounce duration is not automatically an operation timeout.
- Use the database's existing `db_call()` timeout instead of adding unnecessary duplicate timeout layers.
- Prefer native client-level connection and request timeouts where supported.
- Define an overall workflow deadline when multiple operations contribute to a single user-facing operation.
- When concurrent child operations share one user-facing workflow, propagate one absolute deadline or remaining time budget instead of granting every nested call a fresh full timeout.
- Use client-level connection and pool-acquisition timeouts in addition to, not as an accidental replacement for, the workflow deadline.
- Distinguish a per-attempt timeout from the complete retry budget.

### 8.2 Scoped Timeout with `asyncio.timeout()`

Example:

```python
async def fetch_external_user(
    user_id: int,
    *,
    timeout_seconds: float,
) -> dict[str, object] | None:
    try:
        async with asyncio.timeout(timeout_seconds):
            return await external_lookup(user_id)

    except TimeoutError:
        log.warning(
            "External user lookup timed out for user %s",
            user_id,
        )
        return None
```

Returning `None` is acceptable only when the lookup is optional and the caller can safely continue without its result.

Mandatory operations should propagate a meaningful failure rather than silently degrade.

### 8.3 Absolute Deadlines

Use `asyncio.timeout_at()` when several operations must share one overall time budget.

This prevents each nested operation from receiving a fresh full timeout and accidentally extending the total workflow indefinitely.

Use the event loop's monotonic clock for deadline calculations rather than wall-clock timestamps.

### 8.4 `asyncio.wait_for()`

`asyncio.wait_for()` remains valid, but it should not be applied mechanically to every external call.

Use it when a specific awaitable needs an individual timeout wrapper or its cancellation behavior is explicitly desired.

Remember:

- A timeout cancels the awaited operation.
- The operation may perform asynchronous cleanup before cancellation finishes.
- The total wait can exceed the configured timeout while cancellation cleanup completes.
- Nested timeouts require deliberate ownership and exception handling.

Do not combine multiple overlapping timeout mechanisms without a documented reason.

---

## 9. Cancellation and Shutdown Safety

Cancellation is a normal part of asynchronous application lifecycle management.

It occurs during:

- Handler cancellation.
- Application shutdown.
- Worker termination.
- Scheduler shutdown.
- Timeout enforcement.
- Structured task group failure.
- Parent task cancellation.

Cancellation must never be treated as an ordinary successful completion.

### 9.1 Required Cancellation Behavior

Rules:

- Preserve `asyncio.CancelledError`.
- Never swallow cancellation with broad exception handlers.
- Use `try/finally` for resource cleanup.
- If catching `CancelledError` explicitly, perform necessary cleanup and re-raise it.
- Do not return a successful-looking default after cancellation.
- Do not use `uncancel()` as a routine workaround.
- Do not shield routine application operations from cancellation.
- Keep cleanup bounded and avoid delaying shutdown unnecessarily.

Example:

```python
async def worker() -> None:
    try:
        await do_work()

    except asyncio.CancelledError:
        log.debug("Worker cancellation requested")
        await cleanup()
        raise
```

Prefer `finally` when cleanup does not require explicit cancellation-specific branching.

Cleanup failures must also remain observable.

### 9.2 `asyncio.shield()`

`asyncio.shield()` is not a general-purpose method for preventing task cancellation.

Use it only when a narrowly defined operation genuinely needs protection from caller cancellation.

If shielding is necessary:

- Retain a strong reference to the protected task.
- Supervise its completion.
- Observe its exceptions.
- Define when it will be cancelled.
- Ensure application shutdown can still manage it.

Never use shielding to create unmanaged background tasks.

### 9.3 Graceful Shutdown

Application shutdown must:

1. Stop accepting new background work.
2. Stop or pause scheduled task production where appropriate.
3. Cancel application-owned workers that should not continue.
4. Await their completion.
5. Release database and Telegram resources.
6. Flush required audit and operational records within a bounded shutdown budget.
7. Preserve cancellation and report cleanup failures.

Do not terminate while silently abandoning important application-owned operations.

---

## 10. Background Tasks and Supervision

Long-running background tasks must have an explicit application owner.

Preferred ownership mechanisms:

- `asyncio.TaskGroup` for bounded structured lifetimes.
- The application's established worker lifecycle.
- A dedicated task supervisor for long-lived application services.

Rules:

- Prefer `TaskGroup.create_task()` over unmanaged `asyncio.create_task()`.
- Keep a strong reference to every deliberately detached task.
- Observe every task's completion and exception.
- Give important tasks descriptive names.
- Provide cancellation and graceful shutdown mechanisms.
- Prevent duplicate worker startup.
- Do not launch an unlimited number of workers.
- Do not create tasks inside loops without a defined concurrency budget.
- Never assume that a task remains managed simply because it was created with `asyncio.create_task()`.

Fire-and-forget execution is prohibited unless the application explicitly owns and supervises that task.

---

## 11. Scheduled Jobs and APScheduler

Scheduled operations are managed by the application through:

- APScheduler 3.11.3.
- `AsyncIOScheduler`.
- `SQLAlchemyJobStore`.
- `tcbot/database/scheduler/`.

Scheduled jobs belong to the application lifecycle, not to individual Telegram handlers.

### 11.1 Job Execution

Rules:

- Use native asynchronous job functions for asynchronous work.
- Do not block the scheduler's event loop.
- Keep scheduled functions focused on one domain operation.
- Run independent subtasks concurrently when doing so improves the job's critical path and respects shared resource limits.
- Use `TaskGroup` for coordinated child operations and bounded workers for large job workloads.
- Re-load the latest database state when a job executes.
- Do not trust previously captured application state.
- Keep scheduled execution independent of the lifetime of the handler that originally scheduled it.

`AsyncIOScheduler` supports native coroutine jobs. Synchronous job functions are executed through the configured executor and must not contain unbounded blocking work.

### 11.2 Job Persistence

Persistent job data must remain serializable and stable across application restarts.

Pass:

- Primitive identifiers.
- Small serializable values.
- Explicitly defined job parameters.

Do not pass:

- Telegram bot instances.
- Database sessions.
- Live connections.
- Handler contexts.
- Request objects.
- Locks, semaphores, or task objects.
- Large in-memory application objects.
- Unserializable closures or dynamically created callables.

Use stable, importable job functions and reload all necessary dependencies inside the job.

### 11.3 Reliability and Idempotency

Every scheduled job must be designed for repeated execution.

Rules:

- Make operations idempotent whenever practical.
- Verify that the target record still exists.
- Check current state before applying changes.
- Handle records already processed or expired.
- Prevent duplicate scheduling where appropriate.
- Use stable job identifiers.
- Configure `replace_existing`, `max_instances`, `coalesce`, and `misfire_grace_time` according to the intended execution contract.
- Ensure concurrency inside a job does not bypass scheduler-level overlap controls or process-wide resource budgets.
- Log unexpected exceptions with relevant operation identifiers.
- Never assume that a scheduled job executes exactly once.

A job may execute after its original business context has changed.

### 11.4 Scheduler Lifecycle

Rules:

- Start the scheduler once through the application lifecycle.
- Do not start schedulers from module import side effects.
- Avoid duplicate scheduler initialization.
- Stop the scheduler through controlled application shutdown.
- Keep persistent job-store ownership explicit.
- Do not assume a persistent job store provides distributed locking or multi-process scheduler coordination.
- Ensure the deployment topology has a clear scheduler owner.

---

## 12. Asynchronous Database Access

Database operations must use the established asynchronous database abstraction.

Domain-focused database helpers belong in `tcbot/database/`.

They use SQLAlchemy statements through the asynchronous engine's `engine.db_call()` boundary.

That boundary provides the project's database execution policies, including circuit breaker and call timeout handling.

### 12.1 Database Helper Responsibilities

Rules:

- Keep helpers asynchronous and properly typed.
- Keep persistence logic out of Telegram handlers.
- Follow the ownership and module boundaries defined in `code-style.md`.
- Use SQLAlchemy statements rather than introducing separate raw database access paths.
- Always await database calls.
- Run independent database calls concurrently when they cannot be combined into a more efficient batch query and when the connection-pool budget permits it.
- Return plain domain data, mappings, typed structures, or DTOs where practical.
- Avoid exposing live sessions, cursors, or database implementation details to handlers.
- Keep database transactions inside the helper that owns the operation.
- Ensure the established circuit breaker and timeout policies are consistently applied.

### 12.2 `AsyncSession` Concurrency Safety

A SQLAlchemy `AsyncSession` represents mutable transaction state.

It is not safe to share a single `AsyncSession` across multiple concurrently executing tasks.

This is a strict rule.

When using:

- `asyncio.TaskGroup`
- `asyncio.gather()`
- `gather_bounded()`
- Other concurrent database execution patterns

Each independently executing database task must receive its own properly scoped `AsyncSession` created from the project's session factory or approved database boundary.

Do not concurrently execute multiple operations against one shared session. A session represents mutable transaction state and is not a concurrency primitive.

The session lifecycle must remain within the database helper or explicitly defined unit of work that owns it. Do not pass a live session to sibling tasks merely to avoid opening separate task-scoped sessions.

When the project database abstraction owns session creation, verify that its concurrent-call contract really creates isolated sessions for each task before parallelizing calls through it.

### 12.3 Transaction Integrity

Do not parallelize operations that belong to one atomic transaction.

Rules:

- Keep dependent database writes sequential within their transaction.
- Do not use `gather()` to issue multiple concurrent statements through one transaction session.
- Put multi-step atomic changes in one appropriately scoped database helper.
- Avoid distributing one transaction across independently executing tasks.
- Do not use `gather()` to execute writes that must succeed or fail as one atomic unit.
- Never reuse one transaction session across concurrent child tasks.
- Treat transaction rollback and session cleanup as mandatory failure-handling behavior.

### 12.4 Query Efficiency

Prefer efficient database access over increasing concurrency to compensate for inefficient queries.

Rules:

- Use column projection when full model rows are unnecessary.
- Batch related lookups when practical.
- Prefer one appropriately indexed query or bulk statement over many concurrent round trips when that is cheaper and preserves semantics.
- Use concurrent independent lookups only when batching is unavailable or materially worse.
- Avoid N+1 query patterns.
- Pre-resolve per-item data for paginated views before formatting.
- Avoid repeating identical queries inside loops.
- Use suitable SQLAlchemy loading strategies.
- Return plain data before leaving the database helper when ORM session lifetime should end.
- Avoid implicit lazy-loading I/O in asynchronous code.

When adding index-sensitive queries:

- Add the appropriate index definition under `tcbot/database/base/`.
- Create and ship the corresponding Alembic revision.
- Validate the query and migration through the project's database validation process.

### 12.5 Database Concurrency Limits

Bound database bursts according to the actual SQLAlchemy connection pool and database capacity.

Do not treat a large number of concurrent queries as inherently faster.

A burst must not cause:

- Connection pool exhaustion.
- Excessive connection acquisition waiting.
- Increased database contention.
- Unnecessary lock contention.
- Excessive memory consumption.
- Cascading timeout failures.

Use `gather_bounded()` for supported independent database workloads.

The helper's concurrency limit must be coordinated with the configured database pool, not chosen arbitrarily.

### 12.6 Retry Safety

Database timeouts and connection failures require careful treatment.

A timed-out write may have reached the database even when the caller did not receive confirmation.

Therefore:

- Never blindly retry uncertain writes.
- Prefer idempotent database operations.
- Use unique constraints or explicit idempotency mechanisms where appropriate.
- Verify resulting state before retrying an operation with an uncertain outcome.
- Do not bypass the central database circuit breaker with independently implemented retries.

---

## 13. Blocking Operations and CPU-Intensive Work

Blocking operations must not execute directly inside the event loop.

### 13.1 Prohibited Operations

Avoid:

- `time.sleep()`; use `await asyncio.sleep()`.
- Synchronous network clients inside asynchronous execution.
- Synchronous database access outside approved database boundaries.
- Long-running CPU loops.
- Large image processing or compression workloads.
- Expensive synchronous file operations.
- Raw blocking subprocess execution from handlers.
- Blocking work inside lightweight Flask keep-alive routes.
- Unbounded synchronous work in scheduled jobs.

### 13.2 Blocking I/O

Use `asyncio.to_thread()` when unavoidable blocking I/O must be isolated.

Example:

```python
result = await asyncio.to_thread(
    sync_file_operation,
    argument,
)
```

Requirements:

- Use it sparingly.
- Ensure the underlying operation is safe to execute in a worker thread.
- Avoid overwhelming the default executor.
- Use dedicated bounded execution infrastructure for substantial workloads.
- Do not assume cancelling the awaiting coroutine terminates the underlying synchronous function.
- Ensure resource cleanup and error handling remain observable.

### 13.3 CPU-Bound Work

`asyncio.to_thread()` is not automatically a solution for CPU-bound pure-Python workloads.

For computationally expensive operations, prefer:

- A managed process pool.
- A dedicated worker process.
- An existing application job execution infrastructure.

Consider thread execution only when the workload's underlying implementation releases the GIL or the runtime demonstrably supports the intended parallel execution model.

Never introduce a process pool or executor without defining its lifecycle, worker count, and resource budget.

### 13.4 Subprocesses

When subprocess execution is genuinely necessary, prefer asyncio-compatible subprocess APIs such as `asyncio.create_subprocess_exec()`.

Rules:

- Avoid shell execution when argument-based execution is sufficient.
- Validate inputs.
- Apply operation timeouts.
- Manage stdout and stderr consumption.
- Terminate and reap child processes when cancellation or timeout occurs.
- Do not leave orphaned processes behind.

---

## 14. Telegram Callback Queries

Callback queries must be acknowledged promptly.

A callback query should be answered before lengthy database operations, network requests, or visible response editing.

Example:

```python
query = update.callback_query

if query is None:
    return

await query.answer()

await safe_edit_cb(
    query,
    "Processing complete.",
)
```

Rules:

- Validate that the callback query exists.
- Call and await the appropriate Kurigram callback-answer method immediately, before database lookups, backend calls, rich-message assembly, or other potentially slow work.
- Do not include slow context reads in a `gather()` that must finish before callback acknowledgement. Acknowledgement is its own first fast-path operation.
- After acknowledgement, gather independent callback context reads, permission/profile/settings lookups, and response data using `asyncio.gather()` for a small fixed set or an appropriate bounded/structured primitive for larger work.
- Avoid answering the same callback multiple times unintentionally.
- Keep visible edits and subsequent operations appropriately supervised.
- Handle expired or invalid callbacks according to the project's Telegram error-handling conventions.
- Prevent duplicate side effects from repeated callback delivery or rapid repeated taps using the project's idempotency and state-transition rules.
- Do not let one slow callback block unrelated users or chats; preserve framework-level concurrency and per-entity ordering only where required.

The example assumes the current Kurigram integration exposes the illustrated method names.

---

## 15. Error Handling and Observability

Asynchronous failures must be visible, classifiable, and actionable.

### 15.1 Error Handling

Rules:

- Catch exceptions at the narrowest boundary that can handle them correctly.
- Do not use broad exception handling to conceal programming errors.
- Preserve exception context.
- Distinguish expected operational failures from unexpected application failures.
- Propagate cancellation.
- Avoid converting infrastructure failures into successful-looking values.
- Use project-standard logging and error classification.

### 15.2 Structured Logging

Include useful operational context where available:

- Operation name.
- Handler or pipeline identifier.
- Telegram chat or group identifier.
- Relevant domain record identifier.
- Task or job identifier.
- Attempt number.
- Execution duration.
- Error classification.

Never log:

- Bot tokens.
- API credentials.
- Authentication secrets.
- Sensitive user data.
- Unnecessary message contents.
- Unredacted database credentials.

### 15.3 Performance Monitoring

Important asynchronous workflows should expose useful measurements.

Examples:

- End-to-end update latency from dispatch to final Telegram response.
- Handler, middleware, filter, callback acknowledgement, rich-message data-loading, rendering, and Telegram send/edit durations.
- Operation duration, including time spent waiting for pool capacity or rate-limit admission where available.
- Queue wait time, queue depth, active workers, and rejected or deferred work.
- Concurrent operations and queue depth.
- Throughput by update/workload class and per-chat fairness indicators where useful.
- Timeout frequency.
- Retry frequency.
- Database pool utilization.
- Fan-out success and failure counts.
- Scheduler job execution duration.
- Worker failures.
- Circuit breaker state transitions.

Avoid high-cardinality metric labels containing user-controlled identifiers.

Observability must help diagnose operational problems without introducing excessive overhead.

---

## 16. Testing Asynchronous Execution

Concurrency behavior must be validated, not inferred from code appearance.

When developing or modifying asynchronous execution, test the relevant behaviors.

### 16.1 Required Test Scenarios

Where applicable, cover:

- Successful execution of independent operations.
- Correct result ordering.
- TaskGroup cancellation following sibling failure.
- `gather()` behavior when one operation fails.
- Correct handling of `return_exceptions=True`.
- Bounded maximum concurrency.
- Partial failure isolation in `fan_out()`.
- Correct classification of Telegram failures.
- Timeout enforcement.
- Cancellation propagation.
- Cleanup after cancellation.
- Database session isolation between concurrent tasks.
- Database transaction rollback behavior.
- Retry limits and idempotency.
- Background task exception supervision.
- Scheduled job idempotency.
- Graceful application shutdown.
- Concurrent command, message, and callback handling across many unrelated users and chats.
- Handler, middleware, and filter concurrency under burst load.
- Rich-message assembly with several independent asynchronous data dependencies.
- Callback acknowledgement latency under database and backend load.
- Bounded queue behavior, overload handling, and recovery after saturation.
- Fairness between interactive updates and bulk/background jobs.
- Cache stampede and duplicate-work prevention under concurrent requests.

### 16.2 Concurrency Assertions

Do not validate bounded concurrency merely by checking that a semaphore exists.

Test the actual maximum number of simultaneous operations.

Verify that:

- Active operations never exceed the configured limit.
- Failed operations do not silently increase concurrency.
- Cancellation does not leave unfinished tasks behind.
- Results correspond to the intended input records.
- Expected failures do not prevent unrelated operations from completing.

Prefer deterministic synchronization primitives such as `asyncio.Event` when testing concurrency behavior instead of fragile timing assumptions.

### 16.3 Regression Protection

When changing a shared dispatcher, database execution wrapper, timeout mechanism, or background task supervisor, validate existing callers and their execution contracts.

A change to concurrency infrastructure can affect many unrelated handlers and pipelines.

### 16.4 Latency and Throughput Validation

For performance-sensitive changes, validate the actual critical path instead of assuming that concurrent-looking code is faster.

Rules:

- Compare the sequential baseline with the concurrent or batched implementation using representative workloads.
- Measure end-to-end latency and, where useful, p50, p95, and p99 latency rather than reporting only the fastest run.
- Measure throughput, active concurrency, queueing, connection-pool wait time, timeout rate, and error rate where instrumentation exists.
- Test at realistic group counts, update volume, database pool sizes, and Telegram/API limits.
- Verify that increasing concurrency does not worsen tail latency, trigger pool exhaustion, or increase retry storms.
- Keep benchmark fixtures deterministic and avoid fragile wall-clock assertions in ordinary unit tests.
- Document the chosen concurrency limit and the evidence used to tune it.

---

## 17. Implementation and Review Checklist

Before completing asynchronous development, verify every applicable item.

### Handler and Execution Lifecycle

- [ ] Handler functions remain small and asynchronous.
- [ ] Optional context values are validated.
- [ ] Kurigram API usage matches the pinned integration.
- [ ] No unnecessary framework compatibility layer was introduced.
- [ ] Every coroutine is awaited or deliberately scheduled and supervised.
- [ ] No nested `asyncio.run()` calls exist.
- [ ] No unmanaged fire-and-forget tasks were introduced.

### Whole-Application Fast Path

- [ ] Concurrency-first review covers every asynchronous subsystem, not only latency-sensitive workflows.
- [ ] Independent asynchronous operations use `asyncio.gather()` by default for small fixed aggregates when its semantics fit.
- [ ] No avoidable serial I/O remains in handlers, services, middleware, filters, callbacks, pipelines, database helpers, backends, workers, or scheduler jobs.
- [ ] Incoming updates for unrelated users/chats can progress concurrently within configured framework and application limits.
- [ ] Callback queries are acknowledged before slow data loading or rich-message work.
- [ ] Rich-message dependencies are loaded concurrently and rendered deterministically.
- [ ] No global lock or queue serializes unrelated updates.
- [ ] Work queues, active concurrency, and overload behavior are bounded and observable.

### Concurrency

- [ ] Independent work is genuinely independent.
- [ ] Every asynchronous workflow has been reviewed for avoidable serial I/O, regardless of whether it is currently classified as latency-sensitive.
- [ ] Independent I/O is started concurrently when correctness and resource budgets allow it.
- [ ] `gather()` is used for small independent aggregates when its failure semantics fit.
- [ ] `TaskGroup` is preferred for shared structured lifecycles and sibling cancellation.
- [ ] `gather_bounded()` and `fan_out()` are used for their designated bounded workloads.
- [ ] No task is assumed to be cancelled merely because `gather()` propagated an exception.
- [ ] `return_exceptions=True` results are inspected correctly.
- [ ] Large workloads use bounded execution.
- [ ] Semaphore usage does not hide unbounded task creation.
- [ ] Process-wide concurrency requirements are enforced centrally.

### Telegram Operations

- [ ] Federation-wide actions use `fan_out()`.
- [ ] Telegram rate limits are respected.
- [ ] Retry policies are bounded and safe.
- [ ] Partial failures are classified correctly.
- [ ] Operator-facing outcomes are reported where necessary.
- [ ] Cancellation propagates through dispatch operations.

### Timeouts and Cancellation

- [ ] External operations have appropriate timeouts.
- [ ] Database calls use the established `db_call()` timeout.
- [ ] Overall workflows have appropriate deadlines.
- [ ] No unnecessary nested timeout mechanisms exist.
- [ ] `CancelledError` is never silently swallowed.
- [ ] Resource cleanup remains reliable.
- [ ] No unmanaged shielded tasks exist.

### Database

- [ ] Database access uses the approved asynchronous helpers.
- [ ] Every concurrent task has an independently scoped `AsyncSession`.
- [ ] Transactions preserve atomicity.
- [ ] No N+1 query pattern was introduced.
- [ ] Database concurrency respects connection pool capacity.
- [ ] Required indexes and Alembic revisions are included.
- [ ] Uncertain database writes are not blindly retried.

### Background Work

- [ ] Long-lived tasks have an explicit supervisor.
- [ ] Background task exceptions are observed.
- [ ] Scheduled jobs are idempotent.
- [ ] Job arguments remain serializable.
- [ ] APScheduler lifecycle is application-owned.
- [ ] Duplicate scheduling and overlapping execution are controlled.
- [ ] Shutdown does not silently abandon application-owned tasks.

### Performance and Validation

- [ ] No blocking operation was added to the event loop.
- [ ] CPU-heavy work uses an appropriate execution model.
- [ ] Independent HTTP, Redis, cache, Telegram, and database I/O was reviewed for safe concurrency or batching.
- [ ] Rich-message and keyboard data dependencies are gathered rather than loaded through avoidable sequential round trips.
- [ ] Middleware, filters, handler dispatch, and callback paths have been reviewed for concurrency and head-of-line blocking.
- [ ] Startup and worker initialization use concurrency only where dependency order permits it.
- [ ] High-user/high-task load tests validate queue bounds, throughput, tail latency, and fairness.
- [ ] Concurrency limits are tested.
- [ ] Cancellation and timeout behavior are tested.
- [ ] Partial failure handling is tested.
- [ ] Relevant regression tests pass.
- [ ] Latency-sensitive changes are compared against a baseline using representative workloads.
- [ ] Performance claims are supported by measurements and do not claim guaranteed zero latency.
- [ ] Project CI/CD validation requirements are satisfied.

---

## 18. Authoritative Technical References

Implementation decisions must remain consistent with the project's pinned dependency versions and official documentation.

**Python and asyncio**

- [Python 3.14 asyncio Tasks, TaskGroup, gather, and Cancellation](https://docs.python.org/3.14/library/asyncio-task.html)
- [Python 3.14 asyncio Task and TaskGroup APIs](https://docs.python.org/3.14/library/asyncio-task.html#task-groups)
- [Python 3.14 asyncio Synchronization Primitives](https://docs.python.org/3.14/library/asyncio-sync.html)
- [Python 3.14 asyncio Queues](https://docs.python.org/3.14/library/asyncio-queue.html)
- [Python 3.14 asyncio Streams](https://docs.python.org/3.14/library/asyncio-stream.html)

**SQLAlchemy**

- [SQLAlchemy 2.0 Asynchronous I/O](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html)
- [SQLAlchemy 2.0 Session Basics and Concurrent Session Safety](https://docs.sqlalchemy.org/en/20/orm/session_basics.html)
- [SQLAlchemy 2.0 AsyncSession with Concurrent Tasks](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html#using-asyncsession-with-concurrent-tasks)
- [SQLAlchemy 2.0 Connection Pooling](https://docs.sqlalchemy.org/en/20/core/pooling.html)

**APScheduler**

- [APScheduler 3.x AsyncIOScheduler](https://apscheduler.readthedocs.io/en/3.x/modules/schedulers/asyncio.html)
- [APScheduler 3.x SQLAlchemyJobStore](https://apscheduler.readthedocs.io/en/3.x/modules/jobstores/sqlalchemy.html)
- [APScheduler 3.x User Guide](https://apscheduler.readthedocs.io/en/3.x/userguide.html)

When documentation examples conflict with the project's established abstractions, follow the official API behavior and the actual implementation contracts. Do not assume that an API available in another major or minor dependency version exists in the project's pinned version.

---

**Final Engineering Standard**

TCF Bot must follow a whole-application, gather-first concurrency standard. This is mandatory across incoming update dispatch, middleware, filters, command/message/callback handlers, rich-message assembly, services, pipelines, database helpers, Redis/cache/HTTP backends, Telegram operations, initialization, scheduled jobs, workers, and every other asynchronous subsystem. The rule is not limited to features marked latency-sensitive.

Whenever two or more independent asynchronous operations are ready and can safely overlap within the shared capacity budget, start them concurrently instead of awaiting them serially. `asyncio.gather()` is the default for small fixed sets of independent awaitables when ordered results are needed and its failure semantics fit. `asyncio.TaskGroup` is used when structured sibling lifetime and cancellation are required. `gather_bounded()` and `fan_out()` remain the project-level boundaries for bounded database bursts and federation-wide Telegram operations. Large or streaming workloads use bounded queues or worker pools.

Every handler and helper that performs multiple asynchronous I/O operations must receive a gather-first review. Rich-message data dependencies must be fetched concurrently before deterministic rendering. Callback queries must be acknowledged immediately before slow work. Unrelated users and chats must make progress concurrently, while ordering is enforced only at the narrowest entity or transaction boundary that requires it.

Concurrency is not permission to parallelize dependent operations, split atomic transactions, share one `AsyncSession`, ignore Telegram rate limits, create unbounded tasks, multiply nested concurrency limits, or block the event loop. Prefer batching when it reduces round trips; otherwise overlap independent I/O. Use bounded admission, backpressure, fairness, and resource-specific limits to handle many simultaneous users and tasks without creating an ever-growing queue.

The primary target is the lowest achievable practical latency, high throughput, and stable p95/p99 behavior under realistic high-load conditions. Zero latency is physically impossible and must never be promised. No optimization is acceptable if it introduces data races, hidden failures, leaked tasks, resource exhaustion, lost updates, unsafe database sessions, or unpredictable shutdown.
