# Changelog

All notable changes to the packages in this repository (`redline-core`, `django-redline`,
`fastapi-redline`, `flask-redline` and `litestar-redline`) are documented here. They are
versioned and released in lockstep.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). While the
version is below `1.0` the public API may change between minor versions.

## Unreleased (0.5.0b4)

### Added

- **Differential flamegraph comparison**: `redline_core.profiler.diff_profiles` (and
  `GET api/profiles/diff`, automatic `profile_diff` in `GET api/compare`, and the
  `diff_profiles` MCP tool) compares two Speedscope profiles to report per-function
  self-time and total-time deltas (`added`, `removed`, `regressed`, `improved`).
- **Live terminal watch mode (`redline watch`)**: streams newly recorded requests, slow
  endpoints, errors and detected issues directly in the terminal, supporting both SQLite
  and PostgreSQL stores (`--store-url`), filters (`--slow-ms`, `--only-issues`, `--route`),
  NDJSON (`--json`) and single-shot tail (`--once`).
- **Opt-in per-request memory tracking**: `Settings.capture_memory` (off by default) uses
  reference-counted stdlib `tracemalloc` to record net and peak traced allocations plus the
  top allocation callsite, with a new `high_memory_allocation` detector
  (`Settings.high_memory_bytes`, default 10 MB).
- **PostgreSQL `HypoPG` what-if index verification**: `redline_core.hypopg.verify_hypothetical_index`
  tests suggested `CREATE INDEX` statements without disk writes or locks, reporting planner
  index adoption and predicted cost reduction and always resetting hypothetical indexes.
- **`redline mcp` upgrades**: supports PostgreSQL stores via `--store-url` /
  `REDLINE_STORAGE_URL` and negotiates MCP protocol versions (`2024-11-05`, `2025-03-26`,
  `2025-06-18`).
- **Django 6.0+ `django.tasks` instrumentation**: `django-redline` connects to
  `django.tasks.signals` (`task_enqueued`, `task_started`, `task_finished`) when present,
  recording enqueue spans on the originating request and linking executed tasks in the
  Jobs UI.
- **Template open-in-editor links**: Django `template` spans capture the resolved template
  origin path as a clickable callsite.
- **Hypermedia live badge updates**: `badge.js` listens to `htmx:afterOnLoad` and
  `turbo:before-fetch-response`, updating the floating badge live from `Server-Timing`, and
  defers initial DOM attachment to `requestAnimationFrame`.
- **Customizable profiler frame filtering**: `Settings.profile_ignore_frames` collapses
  extra path patterns alongside built-in framework markers and excludes them from
  `diff_profiles`; `Settings.profile_min_ms` filters low-signal frames in `diff_profiles`.
- **Per-request self-overhead visibility**: kept traces record `redline_overhead_ms` in
  `trace.tags` so operators can inspect Redline's own per-request processing time.
- **Self-protecting circuit breaker**: `Settings.overhead_budget_ms`,
  `circuit_breaker_threshold` and `circuit_breaker_cooldown_s` automatically pause
  recording for a cooldown window on repeated overhead breaches or capture failures,
  surfaced via `Recorder.circuit_breaker_state()` and `operational_health()`.
- **SQLite disk quota (`Settings.max_disk_mb`)**: caps total DB + WAL + SHM disk usage,
  pruning first and dropping new writes (`disk_quota_drops`) rather than filling the disk.
- **Zero-code local launcher (`redline run -- <cmd>`)**: auto-attaches Redline to
  FastAPI, Flask, Litestar and SQLAlchemy engines in local dev mode via a temporary
  `sitecustomize.py`, refusing to attach in production environments.
- **One-command MCP onboarding (`redline init --mcp`)**: writes or merges a `.mcp.json`
  entry for Claude Code / Cursor alongside `redline.toml` and `.gitignore`.

### Fixed

- **Truncated JSON secret redaction**: shared `BodyCapture` in `redline_core.redact`
  replaces duplicated adapter buffers in FastAPI, Flask and Litestar and masks unclosed
  trailing secret strings containing whitespace at the `max_body_bytes` cut boundary.
- **`PostgresStore` hardening**: `mask_url()` now redacts query-string secrets even when
  the URL has no `/` path; `_open()` preserves `search_path` when `connect_kwargs` also
  supplies `options`; `_reap_dead_runs()` marks stale `"running"` load runs as failed.
- **`redline mcp` stability**: serializes non-JSON-native tool outputs with `default=str`
  and catches unexpected handler errors as JSON-RPC `-32603` responses instead of exiting.
- **`Redactor` hot-path cleanup**: avoids copying `bytearray`/`memoryview` in `json_safe`,
  precompiles `redact_tables` regexes in `__init__`, and eliminates bound-method `lru_cache`
  reference cycles.

## 0.5.0b3 (2026-12-04)

### Added

- `redline check growth` measures a read-only suite across datasets of increasing size and
  compares adjacent sizes. A shared SQLite store adds sampled query counts. The Checks page
  opens the JSON report. Use `--allow-linear-latency` for endpoints expected to scale with row count.
- `redline check plan` saves and compares query-plan baselines across releases and database
  changes. Download EXPLAIN JSON or compare a saved plan directly from the Explain drawer.
  Thanks to Davidamgad2 for both check features.

- The SQL Server Compose suite now checks estimated and actual ODBC plans, SHOWPLAN
  permissions, a separate plan login, and unused indexes. Estimated parameterized ODBC
  plans compile with typed local variables without embedding bind values.

- Load scenarios can sample external metrics during each step with live metric sources.
  The existing string form still reads historical metrics once per step after the run.

- The load run's limiting-resource verdict can name **server workers**. Each process counts
  requests in progress and samples the peak once a second; the per-second counts are summed
  across processes. Set `server_concurrency` (workers x threads, `None` = unknown) and the
  verdict reports "server workers saturated" when the server is at that capacity for at least
  half of a step's seconds. The check runs after the connection pool and before CPU.
- The `unknown` verdict lists in `not_measured` the limits (`workers`, `queue`, `database`)
  that had no samples, so it no longer says "nothing exhausted" for a limit it could not see.
- Raw DB-API cursors record the rows and the time of their fetches. `fetchone`, `fetchmany`,
  `fetchall`, `fetchval` and iteration set `rows` and `fetch_s` on the statement's span, and
  fetch time of 5 ms or more is also a `custom` child span named `fetch`. Large raw-cursor
  results now reach the row-count detectors, and their fetch time is attributed instead of
  unattributed. The SQLAlchemy engine's result counter shares the same fetch code.
- The pymongo integration records aggregation (`aggregate`, `aggregate_raw_batches`),
  `list_indexes`, `drop`, `rename`, each further batch of an aggregation cursor (named after
  the call that created it) and `Database.command` (named by the command's first key). Before,
  their time appeared as unattributed time.
- `instrument_motor()` (in the pymongo module) records the awaited collection calls of motor,
  the asyncio MongoDB driver: one span per call, lasting until its result arrives. It is
  tested against a stand-in motor module; the real-library test is skipped when motor is not
  installed, and motor is not in the CI job.
- `instrument_client_method` takes an `after` hook, called with the result of each successful
  call, traced or not. It lets a method that returns a cursor tag it for later spans.
- The raw-SQL N+1 rewrite covers joins, a key predicate anywhere in an `AND` chain, driver
  `?`/`%s` placeholders, `.first()`/`.fetchone()` results (code block), aggregates with
  `GROUP BY`, and a helper function called once per row (a `<helper>_many(keys)` code block).
  Each shape it cannot rewrite gets its reason: a stored procedure call, a per-parent
  `TOP`/`LIMIT` (window function), an `OR` on the key, an aggregate without `GROUP BY`, and
  a statement built at run time (an f-string, concatenation, `format()` or a variable), which
  gets its own reason instead of the generic batching hint.
- `redline load --register-url` can be repeated: one run is registered with several
  application instances, each with its own store, and no PostgreSQL is needed. The recording
  probe passes only when every instance recorded the run (a warning names the others); the
  bottleneck tables are merged after the run (exact means, p95 as an upper bound) and resource
  samples are merged per step.
- Store backends by URL scheme: a package registers a `redline.stores` entry point, and
  `storage_url` or `--store-url` accepts its `scheme://` URL (`redline_core.storage.registry`).
- `redline load report RUN_ID --register-url URL ...` rebuilds a run's merged bottleneck table
  from the applications that recorded it (`--json OUT` writes `{run_id, bottlenecks}`).
  `redline load --json` adds the merged table under `merged_bottlenecks` when several
  `--register-url` flags are given.
- `redline_core.testing.store_contract.StoreRunContract`: a contract kit for store backends.
  A backend's test module subclasses it with a `store` fixture and runs the run checks
  (run round trip, listing, deletion, per-step bottleneck counts, other runs not counted).
  The `testing` module is now a package; its names are unchanged.

- `redline load --recording sampled|full|off` sends the `rec=` part of `X-Redline-Run`.
  `full` keeps every tagged request with no cap (the recorder at full load); `off` makes a
  known run's requests capture nothing (the application's latency without Redline).
- Each load step reports a `recording` block: tagged requests seen and kept, dropped by the
  store queue, the recorder's own milliseconds per request, and the sampling ratio. The
  console prints one `recording step N` line per step, and warns when drops pass 1% of the
  tagged requests or the recorder's time passes 5% of the mean request time. The
  `shared-dev` and `production` presets name the run budget (`run_sample_rate`,
  `run_sample_max_per_s`) with its default values.

- Work a request started on a thread that outlives it is recorded as a job trace
  (`thread:<name>`, method `TASK`) tagged `parent_trace_id`, and the request is tagged
  `late_thread_work`. Settings `late_thread_jobs` and `late_thread_job_max_s`.
- The timeline shows one lane per thread when a request ran work on several threads.
- A request whose thread work was still running when it ended shows a "Work continued after
  the response" notice that links to its job traces, found by the `parent_trace_id` tag.

- Contract tests for the pymongo, kafka-python, pika, Google Cloud Storage and Azure Blob
  integrations run against the real libraries in the integration CI job. They check that each
  patched method still exists and that one call yields one span.
- `integration_status()` and `redline instrumentation` report `partial` with the `missing`
  patch targets when an installed library lacks a method an integration patches. The docs table
  lists the library version the contract tests ran against.

- `max_sessions` (default 10000) caps the flows open per worker. Thinking sessions no longer
  use `max_inflight`, so a long think time does not drop arrivals at the request cap.
- `sticky_scope = "session"`: with `identity_mode = "sticky"`, each arrival takes the next
  identity in turn. The default `"worker"` keeps the old meaning (one identity per worker
  process).
- `[auth] per_identity = true` gives each identity its own token, fetched on its first send
  and refreshed before it expires. Identities take extra `fields` (extra CSV columns or a
  JSON Lines `fields` object) that the token request reads as `{identity:field}`; a command
  reads `REDLINE_IDENTITY_<FIELD>`. `max_concurrent_refresh` bounds the token requests in
  flight.
- A JWT's `exp` claim sets the token lifetime when no `expires_extract` or `ttl_s` does.
- `[auth] fail_on_401_ratio` (default 0.5) stops a run when most responses are 401 for three
  seconds, with the error `credentials rejected`. Responses the scenario expects to be 401
  are not counted; `0` turns the guard off.
- Flow `extract` reads a whole list: a JSON path with `[*]` and `pick = "first"` (default),
  `"last"` or `"random"` (seeded by the scenario `seed`), so sessions open different items.
  An empty list ends the flow with error class `empty`.
- A users profile holds N virtual users open: `mode = "users"` with `stages = [{ users, duration_s }]`
  (or `users` and `duration_s`), or `redline load --users N --duration D` and
  `--user-stages 50:2m,100:2m`. This is a closed model: the number held does not depend on the
  server's speed, each stage reports its users and request rate, and the verdict is
  `closed model` with no knee. Users are split over the workers and agents.
- `redline load --fail-flow-p95-ms NAME=X` (repeatable) exits 1 when flow NAME's p95 journey
  latency, think time included, exceeds X ms. An unknown flow name is a usage error. Runs
  carry `summary.latency_unit = "request"`; the step table notes the unit.
- The `json_count` response check: `{ json_count = "$.items[*]", min = 1 }` (with `min`,
  `max` or both) fails a response whose list is too short or too long (`assertion`).

### Changed

- Remote agents declare their message protocol (`v`, now 2). A scenario with flows needs
  protocol 2 on every agent: an older agent is refused before the run starts, because its
  step histograms count whole journeys. Plain-request scenarios run on any agent.
- `max_inflight` counts plain requests on the wire. Flows are limited by `max_sessions`.
- For scenarios with flows, a step's latency and counts are per request. Before, each step
  recorded the whole journey, so a step's p95 included its flow's think time. A request is
  timed from its own start, and `sent`, `ok` and `err` count requests. A flow is one arrival:
  the new `arrivals` count and the `achieved` rate count arrivals, `request_rps` counts
  requests, and the flow's whole-journey numbers stay in `summary.flows`. Scenarios without
  flows are unchanged.
- Load scenarios no longer send one virtual user's cookies to another. A scenario that
  depended on the shared cookies (one login request, then many cookie-less requests) must
  declare the cookie as an identity `cookies` entry. `cookies = "none"` turns off the
  response cookies altogether, so only declared cookies are sent.
- Load scenarios: values from `{var:...}` and `{data:...}` in a request path are URL-encoded
  (`/` and `?` inside a value stay in one segment; query values use `+`/`%` encoding). Use
  `{raw:var:name}` or `{raw:data:source.column}` for the old, unencoded insert. A path that
  is exactly one `{data:source.path}` placeholder, or one after a single `/`, stays raw.
  Generated scenarios from
  `load init --from-traces` use `{raw:data:...}`.
- `instrument_dbapi(module, engine_connections=...)`: `"skip"` (default) leaves connections
  that SQLAlchemy opens on the driver unwrapped while an engine is instrumented, and
  `"record"` wraps them. The raw-cursor proxy does not record statements that an instrumented
  engine is executing, so an application that uses an engine and direct connections on one
  driver gets each statement recorded once.
- The task-queue integration is tested against a real Redis broker and a two-process pre-fork
  worker in the integration CI job: linked jobs, one job per retry, spans recorded in a child
  process, a store every child writes to, a warm restart without lost or doubled jobs, and
  scheduled tasks as root jobs.
- The unattributed-time check counts only the request thread's spans as coverage, so parallel
  pool work no longer hides a gap on the request thread. Its finding reports `thread_ms`.
- Requests tagged with a running load run are no longer all kept. The new settings
  `run_sample_rate` (default 1.0) and `run_sample_max_per_s` (default 50, per process) cap
  them; slow and failed requests and the probe are never capped. Set
  `run_sample_max_per_s = 0` to keep every tagged request as before. Each worker process has
  its own budget.
- The bottleneck table scales each step's query and route counts by the sampling ratio
  (requests seen over requests kept) and reports `sampling_ratio` per step. Means are not
  scaled. Traces kept for another reason (error, slow, sample rate) are counted as they are.

### Fixed

- Load runs count each request of a flow in the step it is sent in, not the step its arrival
  was scheduled in: latency, counts, errors and the `step` of `X-Redline-Run` follow the send
  time, so think time no longer moves a slow step's requests into an earlier step or the knee.
  Arrivals still count in their scheduled step.
- The run summary's `recording` block includes the application's last sample interval: the
  generator waits one sample interval after the last step before it reads the counters, so the
  last second of requests is no longer missing from `seen` and `kept`.
- SQL Server permission results are cached separately for each connection source. Live
  tests cover least-privilege catalog and index advice, async plans and pooled connection cleanup.
- The recording probe shares request rendering with load workers and can verify each registered
  instance using repeatable `--probe-url` options. It reports HTTP status, and per-identity auth
  refresh accounts for time spent fetching tokens.
- Recorder queue drops are attributed to the originating run and step even when runs overlap.
  Merged worker-saturation verdicts keep each instance's samples paired with its own capacity.
- Automatic DB-API instrumentation preserves Django's native connections and avoids duplicate SQL
  spans. Raw cursor row counts only include non-null `fetchval()` results, because a null scalar
  can also signal the end of the result set.
- Late thread traces are saved at their deadline with a truncation tag. Cancelled futures and idle
  AnyIO workers no longer count as late work or inflate server concurrency.
- Raw SQL N+1 fixes handle separate execution and fetch, stable SQLAlchemy binds and one-shot
  iterables. Automated diffs preserve the result row shape.
- The raw SQL N+1 detector offers no rewrite when the loop may change or reassign a bound value
  or the iterable, or creates or reassigns the connection or cursor. Before, a "high" confidence
  diff could read a value or receiver too early and return empty results.
- When a raw SQL rewrite is withheld (a value assigned inside the loop, `.one()`,
  `.mappings().all()`, a later fetch and similar), the finding names the reason instead of
  showing generic `IN :ids` code.
- Docs: corrected the qualification status of MySQL, SQL Server, the Celery pre-fork worker,
  the shared PostgreSQL store and RQ/Dramatiq.

- A stored run's config holds no value of the `[auth]` token request. Every literal header,
  JSON or body value of `auth.request` is masked whatever its name (only `{identity:field}`
  placeholders stay), so a credential under a name the key-based mask did not know is no
  longer stored.
- Agents received identities without their `fields`, so a per-identity token request could
  not render `{identity:field}` on a remote generator. Identity headers, cookies and fields sent
  to an agent are now bounded (256 entries, 4,096 characters each, no line breaks).
- A token is read when each request is sent, not copied when the arrival starts. A flow with
  long think time no longer sends a token that expired during its pauses.
- A token with a lifetime shorter than `refresh_before_s` is refreshed at half its lifetime
  (at most once a second) instead of every 0.5 s.
- An identity's `Authorization` header no longer overrides the refreshed token; the scenario
  is refused when an identity sets the token header.
- The recording probe is built like a worker's request: scenario headers, the first
  identity, the `[auth]` token and one data row, and it can be a flow's first `GET` step
  when a scenario has no plain `GET`. Before, a scenario that needed a token or a
  `{data:...}` path had its probe rejected or raised an uncaught error. A rejected
  credential (`401`/`403` with no trace) and a request that cannot be built are reported as
  probe failures, and a skipped probe prints a note (a failure with `--require-recording`).
- Virtual users on one worker no longer share cookies. A `Set-Cookie` from one user's
  response was sent on the next user's requests through the shared connection pool. Each
  arrival now keeps its own jar (`cookies = "per_user"`, the default).



- The raw-cursor proxy forwards `execute`, `executemany` and `callproc` arguments exactly as
  the application passed them. A `None` parameter is no longer dropped, and positional
  parameters after the first are no longer lost. Recording still reads the same values.
- SQL that an application ran through a direct driver connection was recorded twice when an
  engine on the same driver was also instrumented.
- `note_pool_wait` updates its counter under the same lock the sampler reads it with.
- A wrapped client method that returns an awaitable without being a coroutine function (a
  future, as some asyncio drivers do) is timed until the awaitable completes. Before, its span
  was recorded at the moment the future was returned, so it showed no wait.


- The Celery integration recorded no jobs in a worker that starts its pre-fork children with
  the spawn method (the macOS default): a spawned child rebuilds the app object when it
  unpickles a task, so the identity check dropped every task. It now compares the app's main
  name as well. Two unnamed apps (`Celery()` with no main name) match only by identity.
- `instrument_dbapi(psycopg2)` no longer breaks psycopg2's C functions
  (`extras.register_default_jsonb(conn)`, `sql.Identifier(...).as_string(conn)`), including on
  SQLAlchemy engine connections. psycopg2 connections and cursors are now recording subclasses
  of the driver's own classes instead of proxies. Iteration over a named (server-side) cursor
  is not counted.
- A `multiprocessing.pool.ThreadPool` created during a request no longer tags the request with
  `late_thread_work` or attributes its later work to that request.
- The OpenAI and Anthropic integrations report a missing SDK class as `partial`, with a
  warning, like the other integrations, instead of skipping it silently.
- The pymongo integration records `Collection.watch` and `Database.watch` (`op="watch"`, also
  for the change stream's further batches), and the Motor integration records
  `AsyncIOMotorDatabase.command`, named by its first key.

### Security

Findings of the security review of this release, all fixed in the same branch with regression
tests:

- A remote agent now refuses a token request whose `auth.request.path` does not start with a
  single `/`. An absolute URL there replaced the checked `auth.request.base_url`, so a
  controller could aim the token request at a link-local, metadata or non-allowed address.
- The `rec`, `identity`, `flow`, `page` and `fstep` parts of `X-Redline-Run` are dropped with
  `run_id` and `step` when the run is unknown, and ignored when the header names no run. A
  client could otherwise attach invented identity, flow or page tags to a trace that was
  stored for another reason.
- The lockfile moves `opentelemetry-api`, a dependency of the integration tests, to 1.45.3
  (CVE-2026-126360).

## 0.5.0b2 (2026-11-26)

### Added

- `redline load init` ends a TOML scenario with a commented-out example of the optional
  keys (`[auth]`, `[[flows]]`, `extract`, `expect`, `max_ms`, `think_s`, `own_connection`).
  Uncomment a line to use that key.
- `redline instrumentation` lists each loaded raw DB-API driver as `dbapi:<driver>` and shows
  whether `instrument_dbapi` wraps it, so raw-cursor SQL that is not recorded shows up as a
  blind spot. These rows never trigger the auto-instrument warning.
- `instrument_client_method` (and its context-manager form `client_span`) wraps one method
  of any client as a client span, recording kind, operation, target, duration, payload size
  and error. New opt-in integrations built on it: pymongo, Kafka (`kafka`), pika, Google Cloud
  Storage and Azure Blob Storage. `auto_instrument` covers them.
- An `unattributed_time` detector flags a web request when no span covers at least
  `unattributed_time_ms` (100 ms) and at least `unattributed_time_ratio` (half) of its time.
  On a load run, that uncovered time appears as an `other` row in the bottleneck table.
- `redline_core.contrib.threads.instrument_threads()` runs `ThreadPoolExecutor.submit` (so
  `map` and `run_in_executor`) and `Thread.start` in a copy of the request's context. Their
  SQL and outbound calls stay under the request, and each span carries the thread name in
  `span.data["thread"]`. Opt-in only; `uninstrument_threads()` undoes it.
- Load runs can span several generator hosts. `redline load agent` runs workers for a
  controller (`redline load ... --agents https://gen1:7700,https://gen2:7700`); the controller
  sends each agent its share of one global step plan and a shared start time (clock offsets are
  measured), merges the agents' per-second histograms exactly like local workers', and reports
  generator CPU per step, marking a step `generator_limited` when a worker was above 90% of a
  core. Agents need a token, support TLS and target allow-lists, and never run a token command.
- A flow can model a user: `think_s` (a number or `[min, max]` range) pauses between its steps
  and `own_connection` gives each session its own connection. Each step reports the peak number
  of sessions in flight, so 20 arrivals per second with 5 s of think time shows about 100.
- Load requests are timed to the first byte as well as the last (`ttfb_p50_ms` / `ttfb_p95_ms`
  per step and in the summary). `type = "stream"` holds a server-sent-events or chunked response
  open for `hold_s` and counts events; `type = "websocket"` (extra `redline-core[load-websocket]`)
  connects, sends scripted messages, times the replies and holds the connection. Each step
  reports how many were open at once. Browser traffic can be grouped per page load with a
  `page=<id>` part in `X-Redline-Run` (`GET api/runs/{id}/pages`).
- The MCP server (`redline mcp`) now covers the whole package, so an agent can run a full
  performance investigation. New tools: `list_load_runs`, `get_load_run`, `load_run_summary`
  (flows, recovery, drift, identities, limiting resource, resources), `load_run_bottlenecks`,
  `load_run_metrics`; `validate_scenario` and `generate_scenario_from_openapi` / `_traces` /
  `_stages` (scenarios are parsed or built, never run); `analyze_sql_plan` (a pasted SQL Server
  plan), `database_capabilities`, `lint_sql`, `scan_sql_source`, `scan_sql_project`,
  `analyze_source`, `analyze_project`, `doctor`, `check_report`, `check_findings`, `fix_prompt`,
  `diagnose_preview`; and `list_traces`, `list_endpoints`, `compare_traces`, `search_sql`,
  `index_advice`, `cache_summary`, `external_summary`, `job_summary`, `history`,
  `compare_periods`, `list_releases`.
- Tools that change state are opt-in: `start_load_run` and `stop_load_run` need
  `redline mcp --allow-load --load-target URL` (the target is fixed by the operator and one run
  at a time is allowed), `delete_load_run` needs `--allow-delete-runs`. Without the flags they
  are neither listed nor callable.
- MCP tool arguments are checked against each tool's JSON schema (types, enums, ranges,
  lengths); results are bounded, and credentials in URLs, token-like values, header, cookie and
  identity values are masked.
- A load run reports which resource ran out. While a registered run sends it traffic, each app
  worker samples its own CPU, memory, GC pauses, threads and connection pool once a second
  (`run_metrics`, off in the `production` preset); the run summary carries `resources` per
  step and a `limiting_resource` verdict ("connection pool exhausted (5/5 checked out), wait
  time 40x"), printed by the CLI and served by `GET api/runs/{id}/metrics`. `metric_sources`
  (`package.module:function`) pull in numbers from a database or host monitor per step.
- A `stages` load profile (`--stages 10:1m,200:30s,10:3m`) describes spikes, soaks and any
  custom shape. A step where the rate falls no longer decides the knee; the run summary reports
  how long p95 took to return to its pre-spike level (`recovery`) and checks long steps for
  slow growth in p95 and error rate (`drift`, `drift_verdict` of `stable` or `degrading`).
- SQL Server plan and index tools check their permissions first. A one-time probe reports
  `estimated_plan`, `actual_plan`, `index_usage` and `object_definitions` as granted, missing
  (with the exact `GRANT`) or unknown (`GET api/database/capabilities`, `redline doctor`);
  a plan request that hits a missing permission answers `403 explain_permission` with the
  grant instead of a raw driver error. The new `explain_url` setting runs plans on a separate
  login, `POST api/explain/plan` analyses a pasted XML plan without touching a database, and
  index suggestions list their evidence and lose a confidence level when catalog visibility
  is partial. Managed-instance differences are documented.
- N+1 findings in raw SQL (`text()` or driver SQL) get a real rewrite instead of a hint: a diff
  at the callsite that replaces the per-row SELECT with one `IN` query over all the keys,
  chunked to the database's parameter limit (stated per vendor) and grouped back by the key,
  with the join alternative named when the parent query is in the trace. Dynamic statements get
  the batched statement as a code block.
- Load scenarios can run journeys and check responses. `[[flows]]` chain requests: a step
  `extract`s a value (a JSON path, a header or a regular expression) and later steps use it as
  `{var:name}`; one arrival starts one flow, a failed step ends it and counts once, and the
  run summary and CLI report each flow and step (traces carry `flow` and `fstep` tags).
  `expect` rules and `max_ms` on any request turn a `200` with an error body, an empty list or
  a slow success into an `assertion` failure instead of a success.
- `GET api/runs/{id}/bottlenecks?identity=NAME` splits the bottleneck table per load identity.
- Load scenarios can vary the offered load. `identities` / `identities_file` give many users
  (`round_robin`, `random` or `sticky`, `${VAR}` for secrets, only the name is recorded as the
  `identity` trace tag and in the run summary); `[[data]]` files fill `{data:source.column}`
  in paths, headers and bodies (`sequential`, `random` or `zipf`); `[auth]` gets a token from a
  command, a request or a Python callable and refreshes it before it expires, stopping the run
  with a clear error when a refresh fails. Every key is optional, so existing scenarios run
  unchanged, and `redline load init` writes them (`--data-dir`, `--identities-file`).
- `redline load --store-url postgresql://...` writes the run to the shared PostgreSQL store,
  and the project's `storage_url` setting is used when `--store` is not given, so a load
  generator on another host fills the same bottleneck table as the application. The URL's
  password is never printed.
- Requests tagged with a registered, running load run are kept even when `sample_rate`
  would drop them (`sampled_by="run"`), so low-rate steps still fill the bottleneck table. A
  made-up run id keeps nothing.
- `redline load` can check, before the first step, that the application records the run:
  one tagged `GET` (`step=probe`) and a lookup of its trace, with the likely causes when
  nothing appears. On by default with `--store-url` / `--register-url` (warns), opt-in with
  `--probe` for a file store so existing runs send no extra request; `--require-recording`
  stops the run, `--no-probe` skips it.
- Load runs started from the UI work on the shared PostgreSQL store. The background process
  gets the URL through the environment, and stopping a run whose process is gone closes it
  as `failed`.
- A generator with no shared store registers its run over HTTP:
  `redline load --register-url https://app/_redline` (token from `REDLINE_TOKEN` or
  `--token-file`). The application accepts it only with the new `accept_remote_runs` setting
  (off by default and in every preset) through `POST api/runs/register`, `.../steps` and
  `.../finish`; it re-masks the config, validates every field, and only a run registered
  this way can be changed this way (never a run written by a local process).
- SQL sent through a raw driver cursor is recorded. `engine.raw_connection().cursor()` on an
  instrumented SQLAlchemy engine returns a recording proxy, and
  `redline_core.contrib.dbapi.instrument_dbapi(module)` does the same for a driver used with
  no engine (`sqlite3`, `psycopg2`, `pymysql` ...). Spans carry `source="raw_cursor"`;
  an `executemany` is one span with a `batch_size`. SQLAlchemy's own use of
  `raw_connection` is not double-counted.

### Security

Findings of the security review of this release, all fixed in the same branch with regression
tests:

- MCP `start_load_run` now accepts only an allow-list of scenario keys. It previously refused
  only some local-only keys, so `auth` (a command or Python token provider), `identities` and
  `flows` could reach the detached load process.
- A remote agent no longer trusts a worker config beyond what it documents: unknown keys are
  refused; data must be inline rows (no file read); identities must be resolved (no `${VAR}`
  environment expansion on the agent); the token endpoint is checked like the target; sizes
  are bounded.
- Agent target checks resolve names and check every address (decimal and hex IPs, trailing
  dots, IPv4-mapped IPv6, `fd00:ec2::/32`, DNS names pointing at metadata services), and
  `--allow-target` matches scheme, host and port exactly on a path boundary (no
  `http://app.internal.evil.com` or `http://app.internal@evil.com`). Agent tokens need 16
  characters, connections time out, and a hostile body is a 400, not a crash.
- Histogram decoding is bounded (a small zlib bomb sent to `POST api/runs/{id}/steps` could
  inflate to hundreds of MB and spin for seconds); buckets must be strictly increasing.
- An invented `X-Redline-Run` id is no longer queued as a provisional trace nor looked up in
  the store: the recorder asks a cached known-runs set.
- Remote registration is bounded: at most 50 running registered runs, step numbers up to 1000,
  and metrics only for a run that is still running.
- Secrets: `explain_url` and other URLs mask `odbc_connect`, `pwd`, `uid` and `password` query
  values; the stored run config masks the token endpoint URL and WebSocket messages; generator
  errors and the "open the run" line hide URL credentials; the CLI warns about plain `http`
  to a non-loopback agent or registration URL.
- MCP report tools read only files inside the working directory, and scenario validation
  errors no longer echo the offending value.
- `GET api/database/capabilities` follows the `explain` feature switch, validates the alias
  and bounds its cache.
- A run registered over HTTP is no longer marked failed by the dead-process check on stores
  that once launched a UI run.
- Check-run cleanup removes the private configuration containing raw request headers before
  deleting the PID completion marker, so observers cannot see a finished run while its secrets
  remain on disk.
- A stray `.bak` file was removed from the package source.

## 0.5.0b1 (2026-11-12)

The project moves from alpha to beta.

### Added

- Every finding explains itself: `GET api/issues` items carry `why` (rule, observed,
  threshold, grouping, limits), shown as **Why this fired** on the Issues page.
- `GET api/issues?sort=impact` and a **Fix impact (sampled)** ordering rank findings by
  sampled observed time. Impact is labelled sampled and never additive.
- `redline check verify REPORT --kind KIND` answers whether a fix removed a finding
  (`gone`, `still_present`, `inconclusive`), whether responses stayed equal and whether the
  request got faster. `gone` needs enough after-change samples and complete metrics.
- `redline check compare-live SUITE --old URL --new URL` alternates requests between two
  running versions (order flips each round) to reduce timing drift.
- Latency budgets accept `min_samples`; with fewer timed calls they fail as
  "insufficient samples" instead of judging a meaningless p95.
- `redline instrumentation`, `GET api/instrumentation` and a Settings card report what
  redline cannot see: inactive integrations, truncated traces, traces without a profile and
  dropped or failed writes.
- `scripts/check_metrics_loop.py` repeats record-then-compare against the FastAPI demo to
  look for the intermittent "server-side metrics: unavailable" report.

- AI-agent support: `redline mcp` serves read-only tools (`list_issues`, `explain_issue`,
  `get_trace`, `instrumentation_report`, `verify_fix`, `llm_summary`) over MCP on stdio with no
  new dependency and an optional audit log of tool names and argument keys.
- `redline fix-prompt ISSUE_ID` writes a brief an agent can act on; `redline check findings
  REPORT [--new-only]` lists a report's findings with a brief each.
- `redline agent-skill [--format skill|agents] [--write DIR]` emits the Claude skill and an
  AGENTS.md section. `docs/llms.txt`, `docs/llms-full.txt`, `docs/reference/settings.schema.json`
  and `docs/reference/cli.json` are generated by `scripts/build_llms.py`; CI fails when stale.
- LLM-call observability: `instrument_anthropic()` and `instrument_openai()` record `llm_call`
  spans (provider, model, token counts, status, a prompt hash and size; never prompt or
  completion text). New findings `duplicate_llm_call`, `serial_llm_calls`, `llm_in_transaction`,
  `llm_call_loop` and `uncached_large_prompt`, settings `llm_duplicate_threshold`,
  `llm_serial_min`, `llm_loop_calls`, `llm_prompt_cache_chars`, and `GET api/llm` for sampled
  token usage per route and model. No price table is shipped.
- Opt-in AI diagnosis: `redline diagnose ISSUE_ID` previews the exact request and sends nothing.
  `--send` needs `--send`, `ai_diagnosis = true` and `REDLINE_AI_API_KEY` together
  (settings `ai_diagnosis`, `ai_provider`, `ai_model`).
- The FastAPI demo gains `GET /assistant` (LLM-call findings without a key or network), a
  `.mcp.json` and an `AGENTS.md`.
- `instrument_client_method` and `client_span` (`redline_core`, `redline_core.extending`) record a
  call to any client library as a span with client, operation, target, duration, payload size
  and error class, so a database, queue or storage client without an integration is no longer
  invisible. See "Instrumenting a client" in `docs/extending.md`.
- First-party, opt-in integrations built on it: `instrument_pymongo()`, `instrument_kafka()`
  (kafka-python `KafkaProducer.send`), `instrument_pika()` (`basic_publish`),
  `instrument_google_cloud_storage()` and `instrument_azure_blob()`. Each imports its library
  lazily, returns `False` when it is missing, never records payloads, object names or error
  messages, and is covered by `auto_instrument` and `redline instrumentation`.
- New finding `unattributed_time`: a Django, FastAPI, Flask or Litestar request with at least
  `unattributed_time_ratio` (default 0.5) of its time, and at least `unattributed_time_ms`
  (default 100), covered by no span. It names the profiler's project frame when the trace has a
  profile. Wrapper spans (`view`, `middleware`, `transaction`) do not count as coverage; jobs and
  traces with dropped spans are skipped.
- Load runs: `api/runs/{id}/bottlenecks` gains an item of kind `other` (key `other:uncovered`)
  with the per-request time no span covers, per step. Existing `sql` and `route` items are
  unchanged.
- `instrument_threads()` (opt-in, reversible with `uninstrument_threads()`, idempotent) copies the
  request context into `ThreadPoolExecutor.submit` and `Thread.start` work. SQL and other spans
  recorded on worker threads stay under the request and carry the thread name in
  `span.data["thread"]`; spans from concurrent threads are recorded safely. Work that outlives
  the request is not recorded. Listed as `threads` in `redline instrumentation`, never enabled by
  `auto_instrument`.

### Changed

- Development status classifiers are now `4 - Beta`.

### Security

- Finding explanations echo only finite numbers from detector evidence, never free text, so
  a hostile string in evidence cannot reach the Issues page through **Why this fired**.
- Agent surfaces are read-only by construction. Prompt text never reaches spans, issues, the
  API, fix briefs, MCP output or the diagnosis preview (an end-to-end test with a secret prompt
  covers each). The MCP server answers oversized, malformed and unknown requests with errors and
  keeps serving; its audit log stores no argument values and is created with mode 0600.
- AI diagnosis sends only an allowlisted, redacted set of finding fields to a fixed provider
  host, reads the key from the environment only (never a setting, never printed), and reports
  HTTP status without the response body or key.
- Regression tests cover credential gating of `api/instrumentation` and `api/issues`, no
  redirect following in `check compare-live`, and rejection of non-report files by
  `check verify`.

## 0.5.0a2

### Added

- `redline doctor --production --strict --json` checks a recording-only deployment
  policy without changing configuration. Warnings fail strict checks; JSON remains
  machine-readable when configuration cannot load.
- Authenticated `GET api/health` exposes process-local recorder/storage health without
  querying the trace database. Meta/Recording health also show queue pressure, capture
  failures, write/flush/shutdown failures and reason-specific dropped-item counters.

### Fixed

- Serialize save admission with shutdown so accepted traces cannot land behind a stop
  marker. Bounded close returns a completion result and reports discarded queued work.
- A timed-out shutdown leaves an active writer's connection alone; the writer closes it
  after draining/stopping. Flush no longer reports success for abandoned queued work.
- Writer startup can retry after thread-start failure. Writer/logging failures preserve
  later recording attempts, and counters are protected and reset for a forked process.
- Internal API exception messages are withheld when error-detail capture is disabled.

### Added (production readiness)

- Shared PostgreSQL trace store (`PostgresStore`): set `storage_url` /
  `REDLINE_STORAGE_URL` to a `postgresql://` URL (install `redline-core[postgres]`) so
  several workers and hosts write one store, with the same pages, aggregates, retention and
  background writer as SQLite; schema-versioned, serialized across processes, fork-safe.
- `redline doctor --strict` and `--workers N`: doctor warns (fails with `--strict`) when
  several worker processes share one SQLite file (detected from `WEB_CONCURRENCY`,
  `GUNICORN_CMD_ARGS` or `UVICORN_WORKERS`), and checks the driver and connection of a
  `storage_url` store.
- `engines="auto"` for Flask `Redline`, FastAPI `install` and Litestar `RedlinePlugin`
  captures SQLAlchemy engines created at runtime (per user or per request, e.g.
  token-authenticated SQL Server connections); EXPLAIN works on auto-found sync engines.
- Stored procedures are a query kind: `EXEC`/`EXECUTE`, `CALL` and ODBC `{CALL ...}` spans
  carry `query_kind: "procedure"` and the procedure name, and fingerprint per procedure.
- `ignore_sql` setting (regular expressions); the default skips `sp_set_session_context`
  and `SET ...` session housekeeping.
- Flask requests carry a `blueprint` trace tag; `GET api/endpoints?group_by=blueprint`
  (or `tag:<key>`) and `flask redline endpoints --group-by blueprint` aggregate per blueprint.
- Composite GitHub Action (`uses: Pythondeveloper6/redline@<ref>`) and
  `redline check comment`: job summary plus one sticky pull-request comment.
- `install_if_dev` in every adapter (and `redline_core.environment`): refuses to attach
  when the environment looks like production; `REDLINE_ALLOW_PRODUCTION=1` overrides.
- `redline init`: detects the framework, writes a starter `redline.toml` (or
  `--pyproject`) and adds the store directory to `.gitignore`.
- `redline check ratchet` and pytest `--redline-ratchet` / `--redline-ratchet-update`:
  per-endpoint query-count and latency baselines that only tighten.
- `redline_core.correlation`: a `redline_trace_id` logging filter and a Sentry
  `before_send` hook with an "Open in Redline" link; OTLP spans carry `redline.trace_id`.
- `redline export ID --html OUT`: one self-contained, redacted HTML summary of a recording
  or load run.
- `redline digest`: posts newly seen issues to a Slack-compatible webhook, deduplicated
  through a state file.
- `GET api/metrics` (Prometheus text format) for recorder health; `SQLiteStore.health()`
  counts drops by reason and write failures.
- `auto_instrument` setting (`off` / `warn` / `on`, default `warn`): warn once about, or
  instrument, installed httpx/requests/Redis/boto3.
- RQ (`redline_core.contrib.rq`) and Dramatiq (`redline_core.contrib.dramatiq`) job
  recording with trace-context propagation (`rq` and `dramatiq` extras); FastAPI/Starlette
  `BackgroundTask`s are recorded as jobs linked to the request trace.
- `check-sql` resolves more dynamic SQL (`%`, `.format`, `join` of literals, `+=`,
  straight-line local reassignments) and reports `unresolved_by_reason` and a per-item
  `category`.
- `scripts/measure_static_precision.py` and a labelled corpus measure static-analysis
  precision, recall and false-positive rate, also on your own reviewed findings.
- Live MySQL qualification (EXPLAIN, index advice, killed connections, pre-ping) with
  pymysql, aiomysql and asyncmy, a `mysql` CI job, and a SQL Server per-request engine test
  in the Compose suite.
- *Compatibility* workflow: fresh-venv installs from PyPI and from built wheels
  (`scripts/check_clean_install.py`), and stores written by every published release opened
  by the current code (`scripts/check_store_upgrade.py`).
- `scripts/run_tests.py` runs every package suite from the repository root;
  `benchmarks/real_app.py` measures p50/p95 overhead on a running application over HTTP.
- Documentation pages: API stability and deprecation policy (`docs/api-stability.md`),
  threat model (`docs/threat-model.md`) and operating Redline (`docs/operating.md`).

### Changed (production readiness)

- Installing an adapter with httpx, requests, Redis or boto3 present but uninstrumented now
  logs one warning (`auto_instrument = "off"` silences it).
- A stored-procedure call's fingerprint no longer includes its arguments
  (`EXEC dbo.usp_x`); N+1 detection groups procedure calls and duplicate procedure calls
  are reported as `info`.
- A SQLite store on a network filesystem fails `redline doctor --strict` (still a warning
  by default), and the message recommends the shared PostgreSQL store.
- Adapters build their default store with `redline_core.storage.store_from_settings`;
  `SQLiteStore.from_settings` returns the PostgreSQL store when `storage_url` is set.
- `REDLINE_ENV` and `REDLINE_ALLOW_PRODUCTION` are no longer reported as unknown settings.
- Public API is defined in `docs/api-stability.md`; the internal design contract and
  planning files left the public tree.

### Security

- `access="framework"` with no dependencies or guards attached now refuses every request
  in the FastAPI and Litestar adapters, as Flask and Django already did (it previously
  allowed everyone).
- Free-text redaction (bodies, logs, error messages, locals) runs in linear time; crafted
  input could previously cost seconds of CPU per request. Error, header and identifier
  texts are cut before they are scanned.
- Redaction also masks a bare token used as a URL user name; the default secret key names
  now include access keys, signatures and credentials.
- The EXPLAIN safety check reads MySQL `#` comments, so a quote inside one can no longer
  hide a second statement or a locking clause.
- `redline check comment` sends the GitHub token only over https (plain http only to
  loopback), never follows redirects, caps API answers and validates the repository name.
- OpenAPI downloads for `redline load init` are size-capped and follow redirects only to
  http(s).
- The OTLP export redacts issue titles and the raw SQL included with `--include-sql`.
- The login rate limit counts IPv6 clients per /64 and keeps blocked clients when its table
  is full; Basic authentication takes the same time for unknown and known user names.
- Internal-error API answers redact the exception text.
- Store side files, run files and `redline export --html` pages are created `0600` and are
  never written through a symlink.
- A PostgreSQL store URL is masked correctly when the password contains `/`, `?` or `#`.
- CI and the GitHub Action: third-party actions pinned to full commit SHAs, checkouts do not
  persist credentials, Pages/OIDC permissions limited to the deploy job, matrix values
  passed through the environment, and the action's `extra-args` is never glob-expanded.
- A curated set of flake8-bandit rules is enforced by ruff.

### Fixed (production readiness)

- Tests no longer use the deprecated `starlette.middleware.wsgi` (now `a2wsgi`).

## 0.5.0a1 development baseline

### Added

- Bounded project import summaries detect repeated query helpers across scanned Python
  modules, including explicit aliases, relative imports and stable package re-exports.
- SQLAlchemy session inference covers Optional/Annotated/string annotations and known
  sessionmaker/async_sessionmaker factories and context-manager bindings.
- Offline SQL checks recover stable text-clause constants, safe literal-return SQL
  template helpers and imported literal constants, without importing application code.
  ORM expressions remain explicitly unvalidated and require capture/compilation.
- Optional boto3 SDK operation spans capture service, operation, status and duration
  without storing SDK arguments, response bodies, bucket names or object keys.
- `fastapi_redline.add_background_task` records sync/async in-process tasks as distinct
  jobs with parent correlation. Argument/result capture and exception details are suppressed
  for these jobs; original task exceptions and execution scheduling are preserved.
- Recording health reports installed/loaded/instrumented optional integrations and explains
  that hook status is not evidence of observed activity.

### Fixed

- Split UI pages into lazy chunks while keeping navigation and palette destinations available.
- Disable URL-based module preloads so embedded offline snapshots can load lazy chunks
  from their data-URL import map; verified against a real Safari-rendered export.

## 0.4.0a2 development baseline

### Fixed

- Source analysis respects loop evaluation order: a query producing the outer iterable
  no longer becomes a query-per-row warning. Queries in bodies and nested iterables remain candidates.
- SQLAlchemy `Session.get` and `scalar` are recognized without flagging ordinary dictionary lookups.
- Query-loop guidance includes SQLAlchemy batching and loader options and warns about
  identity-map hits, conditional queries and intentional batching.
- Event-loop samples without a project frame no longer name an outer runner as the culprit.
  Sampled SQLAlchemy work no longer implies a synchronous driver; confirmed driver spans
  keep their specific advice.

### Added

- Same-module query helper summaries, following up to eight helper edges, expose repeated
  calls hidden behind local helpers. These remain syntax candidates requiring runtime review.
- Explicit `--max-files` and `--max-project-bytes` budgets for `analyze` and `check-sql`,
  capped at 10,000 files and 64 MB. UI/default budgets stay at 200 files and 2 MB.

## 0.4.0a1 development baseline

### Added

- SQL failure recordings and issue groups, raw rowcounts, comment-placeholder findings,
  connection lifecycle evidence and observed session-state checks for SQL Server isolation,
  `IDENTITY_INSERT`, value switches, session context and PostgreSQL/MySQL session state.
  A SQL retry-storm finding groups repeated attempts after a transient failure, and
  lifecycle gauges persist in hourly history even when sampling drops the trace.
- SQL Server identity, estimated/opt-in actual XML plan collection, logical-read summaries
  and bounded catalog inspection. Live driver validation remains required.
- Offline `redline check-sql`, explicit online compilation and schema snapshots, bounded
  store auditing, import checks and explicit sanitized OTLP export of SQL spans and issue
  log records. SQL Server
  online checks use server-described parameter types and result columns under NOEXEC, and
  flag literal row reads the described SELECT no longer returns. Snapshots include SQL
  Server triggers and routine parameters, and schema drift recompiles only statements that
  reference affected tables. `redline schema-watch` polls the comparison, writes a baseline
  on its first run and can persist a `schema_drift` issue without running migrations.
  Unused-index analysis covers SQL Server's usage DMV, and repeated raw `text()` SQL gets a
  batching hint when no ORM relationship matches.
- `redline doctor` now runs a real WAL self-test beside the store and warns on Linux
  network/virtual mounts; two independent OS processes are tested writing one SQLite file.
  The SQLAlchemy query path avoids repeated bounding/classification work on ordinary rows.
- The overhead benchmark has an `mssql` cell driven through a fake pyodbc-shaped DBAPI.
- `redline check-imports` follows statically visible imports inside task functions after
  loading each task module, and `redline check compare/run --ruff` includes Ruff JSON in
  Markdown and JUnit without becoming a linter.
- Generic jobs/stages/row outcomes, optional Celery signals, retry outcomes and commit-before-
  failure evidence; Jobs, SQL checker and redaction-preview UI surfaces. Jobs record the
  first failing stage and `GET api/jobs/summary` aggregates outcome, latency and stage
  counts for retained task recordings.
- Shared-dev defaults, SQL value capture policies, privacy profiles and route rules,
  log filters, user/request correlation, read-only secondary trace browsing and nested
  Flask/FastAPI recording.
- pytest SQL-error/session-state assertions and `--redline-all`.

### Changed

- Failed SQL attempts remain visible even when application code catches the exception.
- SQL observers preserve application results and original errors when capture fails;
  recorder ownership isolates engines shared by several applications.
- Bounded SQL/parameters, span data, tags and complete trace payloads; production capture
  uses smaller budgets, value-free diagnostics and safe metadata on privacy failure.
- Duplicate trace IDs across secondary stores are marked and cannot select unrelated evidence.
- Routine CI and docs deploy only after pushes/merges to main; no PR-triggered runs.
- All five distributions move together to 0.4.0a1. See Real-world workflows for support
  boundaries and the local validation report before publishing.

## 0.3.0a1


The refactor check: prove a refactor is safe and measure what it gained. A 0.2 store is
migrated in place to schema version 4 when 0.3 first opens it.

### Added

- Performance workflow UI: endpoint budgets, keyed JSON arrays, numeric tolerances,
  environment labels and observed target runtime warnings, suite coverage, source analysis,
  recording health, scoped suppressions and issue-to-check verification.
- Deterministic findings for repeated writes/aggregate scans, deep OFFSET pagination,
  cumulative round trips, pool waits, response/cache size, ORM instance construction and
  explicitly measured cache decoding; sampled JSON decode hotspots and on-demand catalog
  checks for wide columns, covering indexes and matching generated JSON expressions.
- `redline analyze` and a pytest plugin, with query/outbound-call/issue assertions, explicit
  no-query blocks and UI-inspectable test traces. See Performance workflows in the docs.
- Real `/patterns` demo endpoints and clearly marked synthetic detector examples for UI
  exploration; synthetic timings are not treated as measured application traffic.

- **Refactor check** (`redline_core.check`). A suite of read-only requests (TOML or JSON, or
  built in the UI) is replayed against the old code to make a **baseline** and against the new
  code to make a **comparison**. Per endpoint: a response verdict (`same`, `changed`, `broken`,
  with a JSON path or unified text diff that skips fields that change on every call) and a
  performance verdict (`faster`, `slower`, `same`, `noisy`; Mann-Whitney U test at p < 0.01 plus
  percentage and millisecond thresholds, interleaved requests, warmup, and a query-count rule).
  Server-side query counts, SQL and new or fixed issues come from the app's own traces. See
  [Refactor check](refactor-check.md).
- **CLI**: `redline check record`, `compare`, `run`, `init --from-traces` and `show`; `--json`,
  `--markdown` and `--junit` outputs; `--fail-on` (`slower`, `changed`, `broken`, `noisy`,
  `faster`, `none`); exit codes `0`, `1`, `2`, `3` (app unreachable) and `130`.
- **HTTP API**: `api/checks/suites` (list, create, get, update, delete, TOML export, draft from
  seen traffic), `api/checks/runs` (start, list, get, stop, delete) and
  `api/checks/baselines/import`. New error codes `invalid_suite`, `invalid_baseline`,
  `checks_from_ui_disabled`, `suite_not_found`, `check_run_not_found`, `payload_too_large`;
  `run_active` also covers check runs.
- **UI**: Checks pages (suites, builder, suite, report with latency, response diff, new and fixed
  SQL and issues, live progress, copy as Markdown).
- **Settings**: `checks_from_ui` (`"auto"` by default: debug mode only) and the `checks`
  feature switch.
- **Storage**: schema version 4 with `check_suites`, `check_runs` and `check_results`; the 50
  newest runs per suite are kept.
- The `X-Redline-Check` request header tags traces with `check_run_id`, `check_req` and
  `check_n`.

### Changed

- Refactor check: a request whose response is `broken` is no longer judged for perf (verdict
  `n/a`, reason `broken`, "perf not judged: response broken"); its fixed issues, gone SQL and
  query decrease are not reported as wins and it is left out of the overall speed and the
  query totals.
- Refactor check: requests that the baseline does not have get the response verdict `missing`,
  which fails by default (`--fail-on` now defaults to `slower,changed,broken,missing`) and adds
  a warning and `summary.missing` to the report. A baseline that has none of the suite's
  requests is an error (exit 2; in the UI the run fails with the same message).
- `redline check init` writes `base_url` only when `--base-url` is given or the traces show a
  single host; otherwise a commented `# base_url = ...` line.
- UI: a stopped run shows its partial results labelled "partial: stopped after N of M calls", or
  "No results were kept", never both. The suite page can import a baseline file (up to
  10 MiB), which then appears in the baseline picker.
- The `production` preset sets `checks_from_ui = false`.
- The Django, FastAPI, Flask and Litestar adapters pass `PUT` bodies to the API and accept
  request bodies up to 11 MiB on `api/` routes (Django reads past
  `DATA_UPLOAD_MAX_MEMORY_SIZE` after the access check; Litestar 2.13 or later gets
  `request_max_body_size`), so a large baseline can be imported.
- Tagged check traffic is kept when sampling would have dropped it, but only for a check run
  that is known to the store.

### Security

- Starting a check from the UI is opt-in (`checks_from_ui`), refused in `read_only` mode and
  when the `checks` feature is off. Suites accept only `GET`, `HEAD` and `OPTIONS`, and paths
  only (no absolute URLs); UI runs are capped at 200 requests, 5 000 calls and 15 minutes.
- `${env:NAME}` placeholders in suite headers are never expanded in anything stored or exported;
  secret header values are masked in stored suites and API responses; baselines are redacted on
  write and on import.
- The `X-Redline-Check` tag cannot force storage: it is honoured only for a run that exists in
  the store and is running (or ended less than a minute ago); otherwise its `check_*` tags are
  stripped, and a request that sampling kept only because of the tag is dropped.

## 0.2.0a1 (2026-10-27)

Frameworks, analysis, load testing and history. Everything in 0.1 keeps working: a 0.1
store is migrated in place when 0.2 first opens it, and every new field has a default.

### Added: frameworks

- `flask-redline`: `Redline(app, engine=...)` and `init_app`, Flask-SQLAlchemy engines
  (binds included) found automatically, `flask redline clear|prune|scan|scenario`.
- `litestar-redline`: `RedlinePlugin(settings, engine, path, guards, store)`, picks up
  `advanced-alchemy` engines.
- Django Ninja routes resolved to the real operation (view name and route template).
- All adapters: `Server-Timing` header, floating badge, Server-Sent Events `api/stream`,
  snapshot download, `X-Frame-Options: DENY` on Redline's own responses.

### Added: analysis

- New detectors: `blocking_in_async`, `large_result`, `unbounded_query`,
  `inefficient_count`, `slow_serializer`, `long_transaction`, `external_in_transaction`,
  `slow_external`, `duplicate_external`, `retry_storm`.
- New span kinds: `serializer`, `resolver`, `transaction`, `blocking`, `pool_wait`; SQL spans
  gain `rows`, `has_limit`, `in_transaction`.
- An event-loop lag monitor and watchdog that name the blocking call, active only while a
  request is in flight.
- Log capture per request (`capture_logs`, `log_level`, `max_logs_per_trace`) and exception
  frames with redacted locals (`capture_locals`).
- GraphQL: Strawberry and Graphene resolver spans, with N+1 reported against the resolver
  path.
- `redline_core.contrib`: SQLAlchemy (moved from `fastapi-redline`, which re-exports it),
  httpx, requests, redis-py, asyncpg, psycopg 3 and Marshmallow integrations.
- Database page: SQL search by fingerprint, a workload index advisor and unused-index
  detection (`GET api/sql`, `GET api/indexes`).
- Cache page (hit rate, unread writes, stampedes) and External calls page (latency,
  duplicates, retries) (`GET api/cache`, `GET api/external`).
- Static N+1 scan of templates and DRF serializers (`manage.py redline_scan`,
  `flask redline scan`).

### Added: load testing

- `redline load`: an open-model, coordinated-omission-corrected load generator running in
  separate processes; constant, ramp and step profiles; Poisson arrivals; `stop_on`; knee
  detection; `--fail-p95-ms` and `--fail-error-rate` for CI.
- `redline load init --from-openapi | --from-traces` to generate scenarios; Django and Flask
  scenario generators.
- Runs are stored with per-step histograms and shown on the Load page with a per-step
  bottleneck analysis (`GET api/runs`, `GET api/runs/{id}/bottlenecks`).
- Optional start-from-the-UI (`load_from_ui`, off by default). It sends only paths, to the
  `base_url` setting or a loopback / `allowed_hosts` address; capped at one hour, 5 000 rps
  and 200 steps; run statuses `running`, `done`, `stopped`, `failed`; stopping a run from any
  worker.
- `redline load --ui-url` sets the Redline UI address printed after a run (default from
  `mount_path`, else `/_redline`).
- The knee rule: the first complete step with p95 above 2x the first step's, an error rate
  above 1%, or an achieved rate below 90% of the target; partial steps never decide it.

### Added: history

- Hourly rollups with mergeable latency histograms, releases, an issue index that survives
  trace pruning, kept `history_retention_days` (default 90).
- Release stamping (`release` setting; `REDLINE_RELEASE`, common CI variables, or git).
- History page and `GET api/history`, `api/releases`, `api/history/compare` with
  regressed / improved / new / gone verdicts and new / resolved / persisting issues.

### Added: UI

- Command palette (`Ctrl-K`), keyboard shortcuts, Live mode, open-in-editor links
  (`editor` setting), copy as cURL / HTTPie, replay, compare two requests, Logs and Exception
  tabs, offline snapshots.

### Added: configuration and access control

- Presets `dev`, `staging` and `production`; `redline.toml` / `[tool.redline]`; `REDLINE_*`
  environment variables; layered precedence.
- One access policy for all adapters: `local`, `token`, `basic`, `framework`, `custom`,
  `open` (needs `REDLINE_ALLOW_OPEN=1`); `allowed_ips`, `allowed_hosts`, `trusted_proxies`,
  `read_only`, per-feature switches, `ui_enabled`, `mount_path`, login with a scoped cookie
  and a rate limit.
- Layers: defaults, adapter, preset, file, environment, framework. A native hook (Django
  staff check or `PERMISSION`, FastAPI `dependencies=`, Flask `permission=`, Litestar
  `guards=`) implies `access = "framework"`. `REDLINE_*` values are parsed by type (bools,
  JSON or comma lists, `k=v` tables, `none`); an unknown variable or file key is an error
  with a "did you mean" hint.
- Settings: `preset`, `access`, `access_check`, `allowed_ips` (widens `local`, restricts the
  other policies), `allowed_hosts`, `trusted_proxies`, `token`, `token_file`, `basic_users`,
  `secret_key`, `read_only`, `features`, `ui_enabled`, `mount_path`, `session_ttl_s`,
  `max_login_attempts`, `base_url`, `trust_unix_socket`, `cookie_secure`.
- `redline config`, `redline doctor`, `redline hash-password`; `GET api/config`,
  `POST api/login` and `POST api/logout` (both answer `200` JSON), `X-Redline-UI: 1`; a
  login screen and a Settings page. Under `token` and `basic` the UI shell is public and
  every `api/` call needs credentials. Sessions need `secret_key` with several workers.
- Live mode resumes by `seq` (`after=` or `Last-Event-ID`); the stream closes after five
  minutes on ASGI and about 25 seconds on WSGI servers and the UI reconnects.
- `GET api/indexes` returns candidates with `kind`, `confidence`, `verified`, plus
  `already_indexed`, `explained`, `unused_error` and `cached`; cached for 30 seconds,
  `refresh=1` recomputes; unused indexes are PostgreSQL only.

### Changed

- **Behaviour changes to know about when upgrading from 0.1:**
  - FastAPI, Flask and Litestar: when `access` is not set anywhere (code, `redline.toml`,
    `REDLINE_ACCESS`) and the app is **not in debug mode** (`app.debug`), every Redline URL
    answers `404` and an error is logged at startup. A same-host reverse proxy that adds no
    `X-Forwarded-For` (`proxy_pass http://127.0.0.1:8000;`) used to make every visitor
    "local". Set `access` explicitly: `"token"`/`"basic"` on a server, or `"local"` to
    accept that risk on a development machine. In debug mode the `local` default still
    applies.
  - Under `local`, a unix-socket peer (no client address) is no longer local unless
    `trust_unix_socket = true`.
  - FastAPI `install(dependencies=[])` and Litestar `RedlinePlugin(guards=[])` are the same
    as not passing them (the normal default rules), no longer `access = "framework"` with
    nothing to check. A FastAPI dependency that *returns* `False` now refuses with `403`
    (raising `HTTPException` remains the normal way).
  - Django: the default `PERMISSION` is **active superusers** (was: active staff). Use
    `"PERMISSION": "django_redline.conf.staff_permission"` for the old rule.
  - `X-Redline-Profile: 1` / `?_redline=profile` are honoured only in debug mode or when
    the request carries valid Redline credentials (login cookie, `Authorization` header,
    or a client the `local` policy lets in); `framework` hooks cannot run there, so with
    that policy only debug mode forces profiling. The `production` preset sets
    `profile = "off"`.
  - `X-Redline-Run` tags a trace only when the run exists in the store and is running (or
    ended less than a minute ago); a run started with `redline load --no-store` (or into
    another store) no longer tags the app's traces.
  - UI-started load runs target the server's own listening port (ASGI `scope["server"]`,
    WSGI `SERVER_PORT`) on `127.0.0.1`, never the `Host` header; without a known port (a
    unix socket) the `base_url` setting is required.
  - Replay sends no cookies unless "Send my cookies" is ticked.
  - `server_timing` now defaults to `"auto"` (on in debug mode only). It used to be on
    whenever recording was; set `server_timing = True` to keep the old behaviour.
  - `Sec-Fetch-Site: same-site` is refused on non-GET requests, like `cross-site`.
  - Under `local`, a loopback peer that sends `X-Forwarded-For`, `X-Real-IP` or `Forwarded`
    without being in `trusted_proxies` is refused (`403 forbidden`), so a reverse proxy on
    the same host no longer makes every visitor local.
  - `POST api/runs` needs the `base_url` setting unless the server's listening port is known
    (`400 invalid_body` otherwise).
  - FastAPI's `install(prefix=)`, Flask's `url_prefix` and Litestar's `path` default to
    `None` (then `mount_path`, then `/_redline`).
  - Under `token` and `basic` the API needs credentials on every `api/` call.
  - `GET api/stream` events carry an `id` (the trace's `seq`) and the server closes the
    stream periodically.
  - Log capture uses a log-record factory and follows your loggers' levels; Redline never
    adds a root handler or changes a level, and `log_level` is an extra minimum.
  - Replay refuses paths that point at another origin.
- Storage schema version 3 (migrated in place from 0.1 or 2): `saved_seq` gives the live
  stream an insertion order; writes use `BEGIN IMMEDIATE`; requests that matched no route
  are filed as `(unmatched)` in the history.
- The default `redact_keys` pattern matches `auth` / `authorization` only as whole words and
  also covers `private_key`.
- Documentation is published to GitHub Pages.
- The `redline` console script is installed with `redline-core`.

### Security

- New error codes for access and safety: `login_required`, `invalid_credentials`,
  `read_only`, `load_disabled`, `feature_disabled`, `open_refused`, `too_many_requests`.
- Starting a load run from the UI accepts only paths, never a host, and a forged `Host`
  header can no longer aim it at another machine; UI-started runs are capped.
- Access control: constant-time token and PBKDF2 password checks, signed `HttpOnly`,
  `SameSite=Strict` session cookies, a per-IP rate limit on failed credentials, and
  `X-Forwarded-*` believed only from `trusted_proxies`.
- CSRF is enforced by one shared gate on every non-GET call, login and logout included.
- Redaction: passwords in URL userinfo (`user:password@host`) and secret query values are
  masked in outbound URLs, log messages and exception locals; locals are masked in
  containers to a depth of four and through the free-text rule; secrets in a stored load
  run's config are masked.
- `Server-Timing` is off outside debug mode by default, since it is a side channel.
- An unset `access` no longer exposes Redline behind a same-host reverse proxy: outside
  debug mode the UI and API answer `404` until `access` is set (FastAPI, Flask, Litestar);
  unix-socket peers are not local unless `trust_unix_socket`. `redline doctor` warns.
- Empty `dependencies=[]` / `guards=[]` no longer turn the gate into an unchecked
  `framework` policy; a FastAPI dependency returning `False` refuses.
- Anonymous clients can no longer force profiling and storage with `X-Redline-Profile` /
  `?_redline=profile`, nor attach traffic to a load run with a made-up `X-Redline-Run`.
- A load run started from the UI can no longer be aimed at another loopback service
  through the `Host` header.
- Replay no longer sends the viewer's cookies by default (a recorded request replayed with
  the viewer's session would be a stored CSRF).
- The store directory Redline creates is `0700` with a `.gitignore` of `*`; the database,
  its `-wal`/`-shm` files and load-run files are `0600` (POSIX).
- `cookie_secure` (`"auto"`, `true`, `false`): `"auto"` sets `Secure` for https, including
  `X-Forwarded-Proto: https` from a `trusted_proxies` peer. Logging out revokes that session
  cookie in the process that answered (in memory until it expires). `redline doctor` warns
  when `trusted_proxies` is empty with `token`/`basic` (one shared login rate-limit bucket
  behind a proxy).
- `GET api/config` masks userinfo in `base_url`.
- Session ids and API tokens are no longer stored: cache keys after a session prefix
  (`django.contrib.sessions.cache…`, `session:`) or a secret-looking name are masked, and
  SQL parameters are masked when their table looks secret (DRF `authtoken_token`,
  `django_session`), inside function calls (`crypt(%s, …)`), in `INSERT … VALUES`,
  `ON CONFLICT … SET` and every item of an `IN (…)` list.
- Exception messages, tracebacks (chained ones included) and frame source lines go through
  the free-text redaction rule, which now also masks JWTs, Luhn-valid card numbers and
  `<key>value</key>` elements.
- Request capture: headers whose name looks secret (`X-Auth-Token`, `X-CSRFToken`, …) are
  masked; multipart bodies are parsed (secret fields masked, files reduced to
  `[file: name, N bytes]`); text, GraphQL and XML bodies use the free-text rule.
- Secret route parameters (`token`, `uidb64`, `key`, `signature`, `code`, or a
  `redact_keys` match) are masked in the stored path, e.g. Django's
  `/reset/[redacted]/[redacted]/`; high-entropy segments of unmatched paths are masked too.

## 0.1.0a1

Initial alpha: request profiling, N+1 detection with fix suggestions, EXPLAIN analysis,
flamegraphs, web UI for Django and FastAPI.

### Security

- FastAPI: the default `local_only` guard now also requires a loopback `Host` header
  (`localhost`, `*.localhost`, `127.x.x.x`, `[::1]`), closing a DNS-rebinding read of the
  `GET` endpoints. `loopback_guard(allowed_hosts=[...])` allows other names.
- Django: Redline's views call `request.get_host()`, so `ALLOWED_HOSTS` is enforced on them
  without `CommonMiddleware`.
- EXPLAIN: `is_explainable` now refuses every row-locking clause (`FOR SHARE`,
  `FOR NO KEY UPDATE`, `FOR KEY SHARE`, `LOCK IN SHARE MODE`), matches keywords
  case-insensitively, and re-reads the raw SQL pessimistically so quoting tricks
  (backslash strings, `$$`, MySQL `/*! */` and `--`) cannot hide a second statement.
- Both adapters send `X-Frame-Options: DENY` on the UI; the SPA only links `http(s)`
  suggestion URLs and URL-encodes trace ids.

### Changed

- FastAPI access/CSRF refusals and `HTTPException`s from auth dependencies now use the
  `{"error": {"code", "message"}}` shape (`unauthorized`, `forbidden`, `csrf_failed`).
- `max_rows = 0` now disables the row cap (it used to delete everything); `0` or `None`
  disable any of `max_rows`, `max_age_days` and the new `max_spans_per_trace`.
- `?_redline=` accepts `profile`, `1`, `true`, `yes` and `on` on both adapters (parsed in
  `redline_core.sampling.profile_requested`).
- A 4xx is never an error: Django's `Http404`/`PermissionDenied` are no longer recorded
  as the trace's `error` nor kept by `always_keep_errors`.
- FastAPI with `enabled=False` installs no middleware and no SQLAlchemy listeners.

### Added

- `max_spans_per_trace` (default 2000): spans beyond it are counted, not stored; counts and
  N+1/slow-query issues stay exact; the trace is marked `truncated` and the UI says so.
- Django `REDLINE["STORE"]`, the counterpart of FastAPI's `install(store=...)`.
- `STORAGE_PATH` / `PROJECT_ROOT` accept any `os.PathLike`.
- `SQLiteStore` is fork-safe (gunicorn `--preload`): its writer starts lazily per process.
- Measured overhead, storage size and writer throughput (`benchmarks/`).
