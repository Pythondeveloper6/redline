# Threat model

[← Index](index.md) · [Security](security.md)

This is the structured threat model behind [Security](security.md). It exists so that a
reviewer (internal or an independent third party) can check each claim against the code.
[Security](security.md) explains the controls to users; this page lists assets, trust
boundaries, entry points and residual risks. Redline has **not** had an independent
security review yet.

## Scope and assumptions

- Redline runs **inside** the application process (middleware/plugin + database hooks) and
  serves its UI and JSON API under a mount path (default `/_redline/`) of the same server.
- It targets development and staging. Production use is limited to the recording-only
  preset in [Production](production.md).
- The host, its filesystem, the Python environment and the application code are trusted.
  An attacker who can change them owns the application anyway.

## Assets

| Asset | Where | Why it matters |
|---|---|---|
| Captured request data: headers, query strings, bodies, SQL text and parameters, logs, exception locals | the trace store (SQLite file or shared PostgreSQL store) | Personal data, credentials and business data can leak through it |
| Source callsites and snippets | the store | Reveal code structure and literals |
| Access credentials: Redline token, basic-auth hashes, session cookie, `REDLINE_SECRET_KEY` | settings, environment, cookies | Grant UI/API access |
| Database connections of the app | in-process engines | EXPLAIN re-runs recorded reads on them |
| The app's availability | the process | Recording costs CPU, memory and disk |

## Trust boundaries and entry points

| # | Boundary | Entry points | Main controls |
|---|---|---|---|
| B1 | Browser / network → Redline UI and API | `GET/POST {mount}/api/*`, login, static assets, SSE stream | access policy (`local`, `token`, `basic`, framework hook, `open` only by opt-in), CSRF checks on mutations, `Host` check against DNS rebinding, `X-Frame-Options: DENY`, rate-limited login, constant-time comparison, `read_only` and per-feature switches |
| B2 | Any client → recorded application | every request the app serves | redaction before persistence, capture byte budgets, sampling, route rules; profiling and check tags honoured only for authorised callers |
| B3 | Redline → the app's database | EXPLAIN, index advice, catalog reads | only recorded single read-only `SELECT`s, re-validated on the stored text; rolled-back transaction; `explain_analyze` off by default |
| B4 | Redline → disk | store file(s), WAL, profile blobs | private file permissions, retention/pruning, WAL check, network-filesystem refusal; **no encryption at rest** |
| B5 | Redline → other services | OTLP export, load and refactor-check targets, webhooks, the GitHub API (`redline check comment`), OpenAPI downloads | nothing is sent by default; every egress needs an explicit command or setting; load targets are path-only on the server's own port; credentials (GitHub token, webhook URL) go only over https (plain http only to loopback for the token), never across redirects; answers are size-capped |
| B6 | Developer machine / CI → Redline CLI | `redline check`, `check-sql`, `analyze`, `load` | static commands parse source and never import it; `check-imports` imports in an isolated subprocess only when asked |

## Threats (STRIDE) and mitigations

| Threat | Category | Mitigation | Residual risk |
|---|---|---|---|
| Unauthenticated read of traces | Information disclosure | access policy; `404` until configured outside debug; doctor `--production` flags `open` | an operator can still choose `access="open"` |
| Secrets stored in clear | Information disclosure | key-based redaction of headers, query, bodies, logs and locals; SQL parameter policies; route rules | free text and values under innocent names are not caught ([what redaction misses](security.md#what-redaction-does-not-catch)) |
| Cross-site request deletes or triggers EXPLAIN | Tampering | CSRF token / same-origin checks on every mutation | depends on the browser enforcing SameSite and Origin |
| DNS rebinding against a loopback instance | Spoofing | `Host` allow-list for the loopback policy; `ALLOWED_HOSTS` on Django | another app on the same origin is trusted |
| Forced recording of attacker requests | Tampering / DoS | profile and check headers honoured only for authorised callers; bounded queue drops instead of blocking | high-cardinality traffic still costs CPU before sampling |
| A caller invents or tampers with load runs through the register endpoints | Tampering | `accept_remote_runs` is off by default and in every preset; same access policy and CSRF rules as other mutations; refused while `read_only`; every field is type- and size-checked; the config is masked again server-side; only runs registered over HTTP can be changed over HTTP; a made-up `X-Redline-Run` id keeps no trace | an authorised token holder can write false run results to a remote-registered run |
| Generator credentials leak through the run command | Information disclosure | the access token comes from `REDLINE_TOKEN` or a file, never argv; a PostgreSQL URL reaches a UI-started child through the environment and is masked in every message | environment variables are visible to the same user's processes |
| A UI or API caller makes the generator run a command or read a file | Elevation of privilege | scenario keys `auth`, `identities`, `identities_file` and `data` are refused from `POST api/runs` (400) and only read from a scenario file; the token command runs without a shell | a scenario file is trusted like any script you run |
| Identity or token secrets stored or logged | Information disclosure | only the identity name is recorded; header, cookie, token-command and token-request credentials are masked in the stored config; the token is never put in a log, message or error | the secret still lives in the generator process |
| The plan login's credentials leak, or a plan upload attacks the parser | Information disclosure / DoS | `explain_url` is masked in config and API output; plan upload rejects DTDs and entities (`<!`), caps size (5 MB), elements (20,000) and depth, and never executes anything; the probe only calls `HAS_PERMS_BY_NAME` | the plan login is a second credential to protect |
| A caller drives a remote generator against internal targets or runs code on it | Elevation of privilege / SSRF | an agent needs a token (constant-time compare, 16+ characters), listens on loopback by default, can be limited with `--allow-target` (exact scheme/host/port), resolves target names and blocks link-local and metadata addresses, refuses token commands and callables, files, `${VAR}` expansion and unknown keys, bounds every worker config; the token endpoint is checked like the target, and request, flow-step and token-request paths must start with a single `/` so they cannot name another host | whoever holds the agent token can aim load at any other allowed host; protect the token and use TLS |
| A client forges load-run tags or timing (`X-Redline-Run` parts `step`, `rec`, `sent`, `identity`, `flow`, `page`, `fstep`; `X-Request-Start`) | Tampering | parts are pattern- and length-checked; every run tag is dropped unless the run is registered and running; `rec=off` and the queue-time inputs count only for a known run, and queue time is clamped to 0-600 s | whoever knows a live run id (a random 32-hex id) can add or hide requests of that run and skew its queue time |
| Several `--register-url` / `--probe-url` targets get the wrong credentials | Information disclosure | the Redline token goes only in the `Authorization` header of the register URLs, without following redirects, with a warning for plain http to a non-loopback host; probes and load requests never follow redirects | every `--register-url` receives the same `REDLINE_TOKEN`; a `--probe-url` receives the scenario's credentials like the target does |
| A store plugin or plan/growth file attacks the process | Tampering / DoS | store backends load only from installed `redline.stores` entry points; plan and growth files are parsed as JSON, size-capped in the browser (10 MiB), depth-limited, and a saved plan baseline keeps only operator labels, table and index names (no predicates or values) | an installed package is trusted like any other dependency |
| Arbitrary SQL through EXPLAIN | Elevation of privilege | EXPLAIN takes trace/span ids, never SQL; `is_explainable` on stored text; rolled back | under `explain_analyze` a planted `SELECT` calling a side-effecting function would run (in a rolled-back transaction) |
| Store file stolen from disk or backups | Information disclosure | redaction, retention, file permissions | no at-rest encryption |
| Crafted request data makes redaction slow | Denial of service | redaction patterns are linear-time; error, header and identifier texts are cut before they are scanned | free-text capture still costs CPU proportional to the capture budgets |
| Recorder exhausts memory/disk | Denial of service | span/SQL/body/trace byte budgets, bounded writer queue, retention | budgets do not bound total process memory; see [capacity](production.md#capacity-and-failure-behavior) |
| Exported telemetry leaks data | Information disclosure | OTLP export omits bodies, SQL text and free-text tags; preview by default | collector security is the operator's |
| Malicious dependency or tampered release | Tampering | trusted publishing, PEP 740 attestations, CI actions pinned to full commit SHAs, checkouts without persisted credentials, least-privilege workflow permissions, Dependabot, `pip-audit` / `zizmor` in review | users must verify attestations themselves |

## Review checklist for an independent reviewer

1. Access policy: every route under the mount goes through the same guard (`access.py`), including static assets, the SSE stream and the login form.
2. CSRF: every non-GET API route checks the token/origin (`access.py`, adapter routes).
3. EXPLAIN: `is_explainable` cannot be bypassed via comments, CTEs, multiple statements or vendor-specific syntax (`explain.py`, `explain_mssql.py`, `sql.py`).
4. Redaction runs before *every* persistence path, including jobs, logs, exception locals and refactor-check results (`redact.py`, `privacy.py`, `recorder.py`).
5. No egress without explicit opt-in (`otlp.py`, `load/`, `check/`, webhook commands).
6. File permissions and path placeholders of the store (`storage/safety.py`).
7. The bundled UI renders recorded data without HTML injection (React escaping; no `dangerouslySetInnerHTML` on recorded values).

## Needs a human

- An independent third-party security review against the checklist above.
- Validation of the deployment topology (proxy, TLS, filesystem, process model) in each
  environment where Redline is enabled; `redline doctor --production` covers what can be
  checked from inside the process.
