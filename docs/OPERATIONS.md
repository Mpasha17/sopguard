# Operating the SOPGuard service

This page covers running `sopguard serve` / the Docker image for real traffic: configuration, auth, tenants,
persistence, the review queue, alerts, observability and the limits you should know about.

## Configuration

Everything is an environment variable (12-factor). `sopguard serve` flags override the matching variable.
The service validates the configuration at startup and refuses to start on a bad value.

| Variable | Default | Meaning |
|---|---|---|
| `SOPGUARD_POLICY` | bundled Northwind SOP | SOP file (Markdown with `sopguard` blocks, or YAML) |
| `SOPGUARD_POLICY_DIR` | unset | Multi-tenant: a directory of `<tenant>.md` / `.yaml` files, one per tenant |
| `SOPGUARD_DEFAULT_TENANT` | see Multi-tenant | Tenant used when a request names none |
| `SOPGUARD_TENANT_KEYS` | unset | `tenant=key,tenant2=key2`: keys bound to one tenant |
| `SOPGUARD_MODE` | `enforce` | `shadow` decides and audits but never stops a step |
| `SOPGUARD_JUDGE_LLM` | `fake` | Judge for semantic rules: `gemini[:model]`, `groq[:model]`, `openai[:model]`, `xai[:model]`, `ollama[:model]`; comma-separated = fallbacks |
| `SOPGUARD_UPSTREAM` | Groq OpenAI endpoint | Upstream for the `/v1/chat/completions` proxy |
| `SOPGUARD_UPSTREAM_API_KEY` | unset | If set, the proxy sends this key upstream (callers then authenticate to SOPGuard only) |
| `SOPGUARD_UPSTREAM_TIMEOUT_S` / `_RETRIES` | 60 / 2 | Upstream timeout and retries (429 and 5xx, with backoff) |
| `SOPGUARD_DB` | in memory | SQLite file for decisions, sessions, reviews and policy versions (Docker: `/data/sopguard.db`) |
| `SOPGUARD_AUDIT` | unset | Optional JSONL mirror of every decision |
| `SOPGUARD_API_KEYS` | unset | Comma-separated API keys (16+ characters). Empty = auth off |
| `SOPGUARD_REVIEWER_KEYS` | unset | Keys allowed to approve/reject and change policies. Unset = every API key may |
| `SOPGUARD_REQUIRE_AUTH` | 0 | Refuse to start without API keys (set this in production) |
| `SOPGUARD_RATE_LIMIT_PER_MINUTE` | 600 | Per key (or per client IP without auth); 0 disables |
| `SOPGUARD_MAX_BODY_BYTES` | 1000000 | Larger requests get 413 |
| `SOPGUARD_MAX_TEXT_CHARS` | 32000 | Longer customer or agent messages get 422 |
| `SOPGUARD_SESSION_TTL_S` | 86400 | Idle sessions are evicted from memory (they stay in the database) |
| `SOPGUARD_MAX_SESSIONS` | 10000 | In-memory session cap (least recently used are evicted first) |
| `SOPGUARD_REDACT_PII` | 1 | Redact card numbers, emails and phone numbers in stored audit records |
| `SOPGUARD_LOG_FORMAT` / `_LOG_LEVEL` | `json` / `INFO` | `json` or `text` logs |
| `SOPGUARD_ESCALATION_WEBHOOK` | unset | URL to POST each new review to |
| `SOPGUARD_ESCALATION_WEBHOOK_FORMAT` | `json` | `slack` for a Slack incoming webhook |
| `SOPGUARD_PUBLIC_URL` | unset | Used to put a dashboard link in alerts |
| `SOPGUARD_OTEL` | 0 | Emit an OpenTelemetry span per decision (`pip install "sopguard[otel]"`) |
| `SOPGUARD_METRICS_PUBLIC` | 0 | Serve `/metrics` without auth (for a scraper inside your network) |

## Authentication and roles

* Send the key as `x-sopguard-key: <key>`, `x-api-key: <key>` or `Authorization: Bearer <key>`. Keys are
  compared in constant time; logs and audit records only ever show a short hash of the key.
* On the proxy (`/v1/chat/completions`) the `Authorization` header belongs to the upstream model provider and
  is forwarded, so use `x-sopguard-key` there. If `SOPGUARD_UPSTREAM_API_KEY` is set, SOPGuard sends that key
  upstream itself and accepts `Authorization: Bearer <sopguard key>` from callers.
* **Reviewer** keys (`SOPGUARD_REVIEWER_KEYS`) are needed to approve or reject reviews, call
  `/v1/sessions/{id}/approve`, reload a policy or roll one back. If you set no reviewer keys, every API key
  may do these things, which is fine for a single team but not for a shared service.
* With no keys at all, auth is off and every caller is an anonymous reviewer. That is only for a laptop. Set
  `SOPGUARD_REQUIRE_AUTH=1` in production so a missing secret stops the deploy instead of opening the API.
* `/livez`, `/readyz`, `/health` and `/ui` (the page itself, not its data) need no key. The dashboard asks for
  a key and keeps it in the browser's session storage.

Generate keys with `openssl rand -hex 24`.

## Multi-tenant

Put one SOP per tenant in a directory and point `SOPGUARD_POLICY_DIR` at it:

```
policies/tenants/acme.md
policies/tenants/globex.md
```

A request picks its tenant with the `x-sopguard-tenant` header. Without it, the request goes to
`SOPGUARD_DEFAULT_TENANT`, else to a tenant named `default` if there is one, else (with exactly one tenant) to
that tenant; otherwise the request gets 400. Keys in `SOPGUARD_TENANT_KEYS` are bound to
one tenant: they can only reach that tenant, and they don't need the header. Sessions, decisions, reviews,
stats and policy versions are kept per tenant. Internally, session ids of non-default tenants are stored as
`<tenant>/<session id>`, which is what you will see in raw audit exports.

## Persistence and retention

With `SOPGUARD_DB` set, SOPGuard stores in one SQLite file (WAL mode):

* every decision (the audit log),
* every session's tracked state, so a restart or a deploy doesn't forget that a customer was verified,
* the review queue, and
* every policy version it has run.

The schema is versioned and migrated on startup (`sopguard db migrate --db ...` does it explicitly;
`sopguard db status` shows the version and row counts). Retention is up to you:

```bash
sopguard db purge --db /data/sopguard.db --days 90                    # decisions and sessions older than 90 days
sopguard db purge --db /data/sopguard.db --days 7 --sessions-only     # only idle session state
```

Back up the file with `sqlite3 /data/sopguard.db ".backup backup.db"` (safe while the service runs).

## Review queue and alerts

When a step escalates (a threshold that needs approval, a block rule, or the steer budget running out), the
service opens a **review**: one per session and rule set, so a retrying agent doesn't flood the queue.

* Reviewers work the queue in the dashboard (`/ui`, "Review queue") or with `GET /v1/reviews?status=pending`,
  `POST /v1/reviews/{id}/approve` and `POST /v1/reviews/{id}/reject` (optional body `{"note": "...", "reviewer": "..."}`).
* Approving records the approval in the session, so the parked action is allowed when the agent retries it.
  A review can be resolved once; a second attempt returns 409.
* With `SOPGUARD_ESCALATION_WEBHOOK` set, each new review is POSTed in the background with retries. The
  `json` format carries `review_id`, `session_id`, `decision_id`, `rule_ids`, `citations`, `tool` and a link;
  the `slack` format is a one-line message for an incoming webhook. Neither contains the conversation; the
  violation summary comes from the redacted audit record.

## Policy versions, reload and rollback

* `GET /v1/policy` shows the active policy; `GET /v1/policy/versions` lists every version the service ran.
* Edit the SOP file, then `POST /v1/policy/reload`: the new file is compiled first, and if it doesn't compile
  the service keeps the old policy and returns 422.
* `GET /v1/policy/diff?base=<hash>&target=<hash or current>` gives the rule-level diff; `POST /v1/policy/activate` with
  `{"hash": "..."}` rolls back (or forward) to a stored version.
* Every decision records the `policy_hash` that made it.

## Shadow mode

`SOPGUARD_MODE=shadow` (or `sopguard serve --mode shadow`) runs every check and records the decision, but
always answers `allowed: true`. The real decision is in the audit log and in `would_be_feedback`, and the
proxy adds `x-sopguard-shadow-action`. Run a new SOP in shadow mode for a few days, read `/v1/stats` and the
interventions in the dashboard, then switch to `enforce`. To do the same offline over recorded transcripts,
use `sopguard simulate`.

## Observability

* `/livez`: the process is up. `/readyz`: policies loaded and the database answers (use this for load
  balancer and Docker health checks). `/health`: version, mode, tenants, judge and policy hash.
* `/metrics` (Prometheus text format): `sopguard_decisions_total{action,kind}`,
  `sopguard_violations_total{rule_id,action,source}`, `sopguard_decision_latency_ms`, `sopguard_judge_calls_total`,
  `sopguard_judge_tokens_total`, `sopguard_http_requests_total`, `sopguard_http_latency_ms`,
  `sopguard_upstream_requests_total`, `sopguard_upstream_retries_total`, `sopguard_sessions_active`,
  `sopguard_reviews_pending`, `sopguard_tenants`, `sopguard_uptime_seconds`. It needs a key when auth is on,
  unless `SOPGUARD_METRICS_PUBLIC=1`.
* Logs are JSON lines with a request id (send `x-request-id` to set it; it is echoed back either way).
* `SOPGUARD_OTEL=1` emits one span per decision (`sopguard.decision`) with the action, rule ids, tenant and
  latency. Configure the exporter with the standard `OTEL_*` variables.

## Scaling and limits

* **One replica per database file.** Sessions live in memory and are written through to SQLite. Two replicas
  on one file would each have their own in-memory copy of a session. Run a single replica, or put a
  sticky-session load balancer in front keyed on the session id. A Postgres backend is on the roadmap.
* A decision without the LLM judge takes well under a few milliseconds; with the judge it takes as long as the
  judge model. Use `triggers` on semantic rules (`sopguard lint` warns when they are missing).
* The proxy doesn't support `stream: true` (it returns 400).
* SOPGuard supervises what passes through it. Tools the agent can call without asking SOPGuard are not covered.
