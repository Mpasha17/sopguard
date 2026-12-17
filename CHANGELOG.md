# Changelog

All notable changes to SOPGuard. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0] - 2026-12-17

### Added

- **One-line integrations.** `guard.wrap_openai(client)` for the OpenAI SDK (sync and async, and other
  OpenAI-compatible SDK clients) with steer-and-retry and hand-off; `run_tool_calls` for supervised tool loops;
  Gemini helpers (`s.wrap_tools([...])` for automatic function calling, `run_function_calls`, `check_reply`);
  `guard.langgraph_tools(tools)`; async tools in the SDK (`acall`).
- **HTTP client** `SOPGuardClient` with retries and `fail_mode="closed" | "open"`, same shape as the SDK.
- **Policy authoring CLI:** `sopguard lint` (16 checks, `--strict`, `--json`), `validate`, `test` (YAML policy
  tests with scripted judge verdicts), `simulate` (shadow-run JSONL transcripts), `diff`, `generate` (draft
  rules from a plain SOP in Markdown, text or PDF with an LLM, compile- and lint-repaired), `init` (starter SOP
  and tests), `db migrate | status | purge`.
- **Human review queue and dashboard** at `/ui`: overview stats, pending escalations with approve/reject, audit
  search, decision detail, policy versions with diff and rollback. API under `/v1/reviews`, `/v1/audit`,
  `/v1/stats`, `/v1/decisions/{id}`.
- **Escalation alerts** to a webhook, JSON or Slack format, in the background with retries.
- **Policy versioning:** every policy the service runs is stored by hash; `/v1/policy/versions`,
  `/v1/policy/diff`, `POST /v1/policy/reload` (refuses a policy that doesn't compile), `POST /v1/policy/activate`.
- **Multi-tenant mode:** `SOPGUARD_POLICY_DIR` (one SOP per tenant), tenant-bound API keys, per-tenant data.
- **Shadow mode** (`SOPGUARD_MODE=shadow`): decide and audit without stopping anything.
- **Persistence:** SQLite store (WAL, versioned migrations) for decisions, session state, reviews and policy
  versions. Sessions survive restarts. `Guard(..., db=...)` in the SDK.
- **Security:** API keys with a reviewer role, rate limiting, request-size limits, text-length limits, PII
  redaction of stored audit records (on by default in the service).
- **Observability:** `/livez`, `/readyz`, Prometheus `/metrics`, JSON logs with request ids, optional
  OpenTelemetry spans per decision.
- `openai:` and `xai:` LLM specs.
- Docs: operations, integrations, policy authoring, releasing; contributing and security policies.
- Release workflow (GitHub release, GHCR image, PyPI trusted publishing when enabled), Dependabot, pre-commit.

### Changed

- The API service is configured through `Settings` (environment variables, validated at startup) and uses an
  async upstream client with timeouts and retries for the proxy.
- In-memory sessions are bounded (LRU and idle TTL) and the in-memory audit buffer is capped.
- `approve()` also resets the steer streak, so an approved step isn't escalated for earlier steers.
- Docker image: healthcheck on `/readyz`, SQLite at `/data/sopguard.db`, PDF support. Compose runs the
  Freshdesk worker only with `--profile freshdesk`.
- The package version is read from `sopguard.__version__`; the package ships `py.typed`.

### Notes

- Evaluation results and the Freshdesk numbers are unchanged; the offline eval and its release gate still run
  in CI.

## [0.1.0] - 2026-11

- First release: policy compiler, supervisor runtime with LLM judge, SDK, LangGraph adapter, FastAPI session
  API and OpenAI-compatible proxy, Freshdesk worker and webhook, evaluation harness and results, Gradio demo.
