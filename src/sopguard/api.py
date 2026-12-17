"""SOPGuard HTTP service: supervision API, human review queue, policy versions and an OpenAI-compatible proxy.

Supervision API (any language, any framework). Send ``x-api-key`` when keys are configured, and
``x-sopguard-tenant`` in multi-tenant mode (keys bound to a tenant don't need it)::

    POST   /v1/sessions/{sid}/user          {"text": "..."}                      record a customer message
    POST   /v1/sessions/{sid}/check/tool    {"tool": "...", "args": {...}}       -> Decision
    POST   /v1/sessions/{sid}/tool_result   {"tool": "...", "args": {...}, "result": ...}
    POST   /v1/sessions/{sid}/check/message {"text": "..."}                      -> Decision
    POST   /v1/sessions/{sid}/approve       {"rule_id": "..."}                   reviewer: approve a parked action
    GET    /v1/sessions/{sid}               session summary
    DELETE /v1/sessions/{sid}               reviewer: forget the session's state (data deletion)
    GET    /v1/sessions/{sid}/audit         decisions of one session
    GET    /v1/audit                        query decisions (?session=&action=&rule=&since=&interventions=&limit=)
    GET    /v1/stats                        counts by action and top rules (?since=)
    GET    /v1/decisions/{id}
    GET    /v1/reviews                      escalations waiting for a human (?status=pending|approved|rejected|all)
    POST   /v1/reviews/{id}/approve|reject  reviewer: resolve an escalation
    GET    /v1/policy                       active compiled policy
    GET    /v1/policy/versions              every policy version this tenant has run
    GET    /v1/policy/diff?base=&target=    what changed between two versions
    POST   /v1/policy/reload                reviewer: re-read the policy file (hot reload, validated)
    POST   /v1/policy/activate {"hash"}     reviewer: roll back/forward to a stored version
    GET    /v1/tenants                      tenants this key can use

Operations: ``GET /livez``, ``GET /readyz``, ``GET /health``, ``GET /metrics`` (Prometheus), ``GET /ui`` (dashboard).

Proxy mode: point an OpenAI-compatible tool-calling agent at ``POST /v1/chat/completions``. The proxy replays the
conversation into a supervisor session, forwards the request upstream (with timeouts and retries), checks every
returned tool call and message, and on a steer re-asks the model with the supervisor's feedback (up to the steer
budget). Blocks/escalations come back as a hand-off message plus a ``sopguard`` field and an ``x-sopguard-action``
header. With ``SOPGUARD_MODE=shadow`` nothing is ever stopped: decisions are audited and reported only.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from sopguard import __version__
from sopguard.adapters.openai import check_message, replay_messages
from sopguard.llm import LLM, get_llm
from sopguard.policy.compiler import PolicyError, compile_policy, explain
from sopguard.policy.diff import diff_policies
from sopguard.policy.schema import Policy
from sopguard.runtime.audit import AuditLog
from sopguard.runtime.decision import Action, Decision
from sopguard.runtime.judge import Judge, fake_judge_responder
from sopguard.runtime.supervisor import Session, Supervisor
from sopguard.sdk import HANDOFF_TEXT
from sopguard.server.notify import EscalationNotifier
from sopguard.server.security import Authenticator, BodySizeLimit, Principal, RateLimiter, retry_after_header
from sopguard.server.settings import DEFAULT_POLICY, Settings
from sopguard.server.telemetry import Metrics, configure_logging
from sopguard.storage import Store

__all__ = ["DEFAULT_POLICY", "app_from_env", "attach_freshdesk_webhook", "create_app"]

log = logging.getLogger("sopguard.api")
SID_PATTERN = r"^[A-Za-z0-9._:@\-]{1,128}$"
TENANT_PATTERN = r"^[a-z0-9][a-z0-9_\-]{0,62}$"
SessionId = Annotated[str, PathParam(pattern=SID_PATTERN, description="Conversation id (1-128 safe characters)")]
_REQ_ID = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")
_RETRYABLE = {429, 500, 502, 503, 504}
POLICY_SUFFIXES = (".md", ".markdown", ".yaml", ".yml")
DASHBOARD = Path(__file__).parent / "server" / "dashboard.html"
DEFAULT_TENANT = "default"


class UserIn(BaseModel):
    text: str = Field(max_length=200_000)


class ToolIn(BaseModel):
    tool: str = Field(min_length=1, max_length=128)
    args: dict[str, Any] = Field(default_factory=dict)


class ToolResultIn(ToolIn):
    result: Any = None


class ApproveIn(BaseModel):
    rule_id: str = Field(min_length=1, max_length=128)
    approver: str = Field(default="", max_length=128)


class ResolveIn(BaseModel):
    note: str = Field(default="", max_length=2000)
    reviewer: str = Field(default="", max_length=128)


class ActivateIn(BaseModel):
    hash: str = Field(min_length=4, max_length=64)


_replay = replay_messages
_check_choice = check_message


def _review_summary(rec: dict[str, Any]) -> str:
    what = f"tool call {rec.get('tool')}" if rec.get("kind") == "tool_call" else "outgoing message"
    why = rec.get("note") or "; ".join(v.get("message", "") for v in rec.get("violations") or [])[:300]
    return f"{what} escalated: {why}" if why else f"{what} escalated"


def _read_policy_file(path: Path) -> tuple[Policy, str, str]:
    text = path.read_text(encoding="utf-8")
    fmt = "markdown" if path.suffix.lower() in (".md", ".markdown") else "auto"
    return compile_policy(text, fmt), text, fmt


@dataclass
class TenantRuntime:
    """One tenant: its active policy, supervisor and audit log (all tenants share the database)."""

    name: str
    policy: Policy
    source: str
    fmt: str
    path: Path | None
    sup: Supervisor
    audit: AuditLog

    def sid(self, external: str) -> str:
        """Session ids are namespaced per tenant in storage; the default tenant keeps ids unchanged."""
        return external if self.name == DEFAULT_TENANT else f"{self.name}/{external}"


def create_app(
    policy: Policy | None = None,
    judge_llm: LLM | None = None,
    upstream_url: str | None = None,
    audit_path: str | None = None,
    http_client: httpx.Client | httpx.AsyncClient | None = None,
    *,
    settings: Settings | None = None,
    store: Store | None = None,
    notifier: EscalationNotifier | None = None,
    policies: dict[str, Policy] | None = None,
) -> FastAPI:
    """Build the service. Every argument overrides the matching ``SOPGUARD_*`` environment setting.

    ``policies`` (tenant -> Policy) or ``SOPGUARD_POLICY_DIR`` turns on multi-tenant mode.
    """
    cfg = settings or Settings.from_env()
    cfg.validate()
    configure_logging(cfg.log_format, cfg.log_level)
    shadow = cfg.mode == "shadow"
    if judge_llm is None:
        judge_llm = get_llm(cfg.judge_llm, fake=fake_judge_responder)  # type: ignore[arg-type]
    judge = Judge(judge_llm)
    own_store = store is None
    db: Store = store if store is not None else Store.from_url(cfg.db_url)
    upstream = (upstream_url or cfg.upstream_url).rstrip("/")
    own_client = http_client is None
    client: httpx.Client | httpx.AsyncClient = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(cfg.upstream_timeout_s, connect=10.0)
    )
    if notifier is None and cfg.escalation_webhook:
        notifier = EscalationNotifier(cfg.escalation_webhook, cfg.escalation_webhook_format, cfg.public_url)
    auth = Authenticator(cfg.api_keys, cfg.reviewer_keys, cfg.tenant_keys)
    limiter = RateLimiter(cfg.rate_limit_per_minute)
    metrics = Metrics()
    tenants: dict[str, TenantRuntime] = {}
    tenants_lock = threading.Lock()

    def open_review(rec: dict[str, Any], summary: str) -> dict[str, Any] | None:
        if shadow:
            return None  # shadow mode never asks a human to act
        rule_ids = sorted(v.get("rule_id", "") for v in rec.get("violations") or [])
        for r in db.reviews("pending", session_id=rec["session_id"], limit=50):
            if sorted(r["rule_ids"]) == rule_ids and r.get("tool") == rec.get("tool"):
                return None  # the same escalation is already waiting for a human
        review = db.add_review(rec, summary)
        log.info("review opened", extra={"review_id": review["id"], "session_id": rec["session_id"]})
        if notifier is not None:
            notifier.send(review)
        return review

    def build_runtime(
        name: str, pol: Policy, source: str, fmt: str, path: Path | None, sessions_from: Supervisor | None = None
    ) -> TenantRuntime:
        audit = AuditLog(
            audit_path or cfg.audit_path,
            pol.source_hash,
            store=db,
            redact=cfg.redact_pii,
            tenant=name,
            mode="shadow" if shadow else None,
        )
        sup = Supervisor(
            pol,
            judge=judge,
            audit=audit,
            store=db,
            max_sessions=cfg.max_sessions,
            session_ttl_s=cfg.session_ttl_s or None,
        )

        def on_decision(d: Decision) -> None:
            metrics.on_decision(d)
            log.info(
                "decision",
                extra={
                    "tenant": name,
                    "decision_id": d.id,
                    "session_id": d.session_id,
                    "action": d.action.value,
                    "kind": d.kind.value,
                    "tool": d.tool,
                    "rule_ids": [v.rule_id for v in d.violations],
                    "latency_ms": round(d.latency_ms, 2),
                    "shadow": shadow,
                },
            )
            if d.action == Action.ESCALATE:
                rec = audit.to_record(d)
                open_review(rec, _review_summary(rec))

        sup.add_listener(on_decision)
        if cfg.otel:
            from sopguard.observability import otel_listener

            sup.add_listener(otel_listener(tenant=name))
        if source:
            db.register_policy(name, pol.source_hash, pol.name, pol.version, len(pol.rules), source, fmt)
        return TenantRuntime(name, pol, source, fmt, path, sup, audit)

    # ---- load tenants
    if policies:
        for name, pol in policies.items():
            tenants[name] = build_runtime(name, pol, json.dumps(pol.model_dump(mode="json")), "json", None)
    elif cfg.policy_dir:
        pdir = Path(cfg.policy_dir)
        files = sorted(p for p in pdir.iterdir() if p.suffix.lower() in POLICY_SUFFIXES) if pdir.is_dir() else []
        if not files:
            raise RuntimeError(f"SOPGUARD_POLICY_DIR {pdir} has no policy files ({', '.join(POLICY_SUFFIXES)})")
        for f in files:
            name = f.stem.lower()
            if not re.match(TENANT_PATTERN, name):
                raise RuntimeError(f"policy file {f.name}: tenant name {name!r} must match {TENANT_PATTERN}")
            pol, text, fmt = _read_policy_file(f)
            tenants[name] = build_runtime(name, pol, text, fmt, f)
    else:
        if policy is not None:
            tenants[DEFAULT_TENANT] = build_runtime(
                DEFAULT_TENANT, policy, json.dumps(policy.model_dump(mode="json")), "json", None
            )
        else:
            pth = Path(cfg.policy_path)
            pol, text, fmt = _read_policy_file(pth)
            tenants[DEFAULT_TENANT] = build_runtime(DEFAULT_TENANT, pol, text, fmt, pth)
    multi = not (len(tenants) == 1 and DEFAULT_TENANT in tenants)
    default_tenant = cfg.default_tenant or (DEFAULT_TENANT if DEFAULT_TENANT in tenants else "")
    if len(tenants) == 1 and not default_tenant:
        default_tenant = next(iter(tenants))
    for key_tenant in set(cfg.tenant_keys.values()) - set(tenants):
        raise RuntimeError(f"SOPGUARD_TENANT_KEYS names tenant {key_tenant!r} which has no policy")

    metrics.gauge(
        "sopguard_sessions_active", lambda: sum(t.sup.active_sessions() for t in tenants.values()), "Sessions in memory"
    )
    metrics.gauge("sopguard_reviews_pending", lambda: db.count_reviews("pending"), "Escalations awaiting a human")
    metrics.gauge("sopguard_uptime_seconds", lambda: time.time() - metrics.started, "Seconds since start")
    metrics.gauge("sopguard_tenants", lambda: len(tenants), "Tenants with an active policy")
    if not auth.enabled:
        log.warning("no API keys configured: the API is unauthenticated (fine for local use, not production)")
    if db.path == ":memory:":
        log.info("SOPGUARD_DB not set: audit log, sessions and reviews are kept in memory and lost on restart")
    if shadow:
        log.warning("SOPGUARD_MODE=shadow: decisions are recorded but nothing is ever stopped")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):  # type: ignore[no-untyped-def]
        yield
        if own_client:
            if isinstance(client, httpx.AsyncClient):
                await client.aclose()
            else:
                client.close()
        if notifier is not None:
            notifier.close()
        if own_store:
            db.close()

    app = FastAPI(
        title="SOPGuard",
        version=__version__,
        description="Runtime supervisor for business AI agents",
        lifespan=lifespan,
    )
    app.state.tenants = tenants
    app.state.store = db
    app.state.settings = cfg
    app.state.metrics = metrics
    if DEFAULT_TENANT in tenants:
        app.state.supervisor = tenants[DEFAULT_TENANT].sup  # backwards compatible
    app.add_middleware(BodySizeLimit, max_bytes=cfg.max_body_bytes)

    @app.middleware("http")
    async def request_context(request: Request, call_next: Any) -> Response:
        rid = request.headers.get("x-request-id", "")
        rid = rid if _REQ_ID.match(rid) else uuid.uuid4().hex[:16]
        t0 = time.perf_counter()
        status = 500
        try:
            response: Response = await call_next(request)
            status = response.status_code
        finally:
            route = getattr(request.scope.get("route"), "path", "unmatched")
            ms = (time.perf_counter() - t0) * 1000
            metrics.inc(
                "sopguard_http_requests_total",
                {"method": request.method, "route": route, "status": str(status)},
                help="HTTP requests",
            )
            metrics.observe("sopguard_http_latency_ms", ms, {"route": route}, help="HTTP latency")
            if route not in ("/livez", "/readyz", "/health", "/healthz", "/metrics"):
                p = getattr(request.state, "principal", None)
                log.info(
                    "request",
                    extra={
                        "request_id": rid,
                        "method": request.method,
                        "route": route,
                        "status": status,
                        "ms": round(ms, 1),
                        "client": p.id if p else None,
                    },
                )
        response.headers["x-request-id"] = rid
        response.headers["x-content-type-options"] = "nosniff"
        return response

    # ------------------------------------------------------------------ auth + tenant helpers
    def _client_key(request: Request, p: Principal) -> str:
        return p.id if p.authenticated else (request.client.host if request.client else "unknown")

    def _admit(request: Request, p: Principal | None) -> Principal:
        if p is None:
            raise HTTPException(401, "missing or invalid API key", headers={"WWW-Authenticate": "Bearer"})
        wait = limiter.hit(_client_key(request, p))
        if wait:
            raise HTTPException(429, "rate limit exceeded", headers=retry_after_header(wait))
        request.state.principal = p
        return p

    def principal(request: Request) -> Principal:
        return _admit(request, auth.authenticate(request.headers))

    def reviewer(p: Annotated[Principal, Depends(principal)]) -> Principal:
        if not p.reviewer:
            raise HTTPException(403, "this action needs a reviewer key (SOPGUARD_REVIEWER_KEYS)")
        return p

    def resolve_tenant(request: Request, p: Principal) -> TenantRuntime:
        asked = request.headers.get("x-sopguard-tenant", "").strip().lower()
        if p.tenant:
            if asked and asked != p.tenant:
                raise HTTPException(403, "this API key is bound to another tenant")
            asked = p.tenant
        name = asked or default_tenant
        if not name:
            raise HTTPException(400, "send the x-sopguard-tenant header (multi-tenant mode)")
        rt = tenants.get(name)
        if rt is None:
            raise HTTPException(404, f"unknown tenant {name!r}")
        return rt

    def tenant_ctx(request: Request, p: Annotated[Principal, Depends(principal)]) -> TenantRuntime:
        return resolve_tenant(request, p)

    def reviewer_tenant_ctx(request: Request, p: Annotated[Principal, Depends(reviewer)]) -> TenantRuntime:
        return resolve_tenant(request, p)

    Caller = Annotated[Principal, Depends(principal)]
    Tenant = Annotated[TenantRuntime, Depends(tenant_ctx)]
    ReviewerTenant = Annotated[TenantRuntime, Depends(reviewer_tenant_ctx)]

    def _text(t: str) -> str:
        if len(t) > cfg.max_text_chars:
            raise HTTPException(422, f"text longer than {cfg.max_text_chars} characters")
        return t

    def _decision_out(rt: TenantRuntime, d: Decision) -> dict[str, Any]:
        out: dict[str, Any] = rt.audit.to_record(d)
        return out | {
            "feedback": "" if shadow else d.agent_feedback(),
            "allowed": True if shadow else d.allowed,
            "enforced": not shadow,
            "would_be_feedback": d.agent_feedback() if shadow else None,
        }

    # ------------------------------------------------------------------ operations
    @app.get("/livez", tags=["ops"])
    def livez() -> dict[str, Any]:
        return {"ok": True}

    def _ready() -> tuple[bool, dict[str, Any]]:
        checks: dict[str, Any] = {"policies": all(t.policy.rules for t in tenants.values())}
        try:
            checks["database"] = db.ping()
        except Exception as e:  # pragma: no cover - depends on disk
            checks["database"] = False
            checks["database_error"] = type(e).__name__
        return bool(checks["policies"] and checks["database"]), checks

    @app.get("/readyz", tags=["ops"])
    def readyz() -> JSONResponse:
        ok, checks = _ready()
        return JSONResponse({"ready": ok, "checks": checks}, status_code=200 if ok else 503)

    @app.get("/healthz", tags=["ops"])
    @app.get("/health", tags=["ops"])
    def healthz() -> JSONResponse:
        ok, checks = _ready()
        body: dict[str, Any] = {
            "ok": ok,
            "version": __version__,
            "mode": cfg.mode,
            "judge": judge_llm.describe(),
            "auth": auth.enabled,
            "tenants": len(tenants),
            "checks": checks,
        }
        if default_tenant:
            body |= {
                "policy": tenants[default_tenant].policy.name,
                "policy_hash": tenants[default_tenant].policy.source_hash,
            }
        return JSONResponse(body, status_code=200 if ok else 503)

    @app.get("/metrics", tags=["ops"], response_class=PlainTextResponse)
    def metrics_endpoint(request: Request) -> PlainTextResponse:
        if auth.enabled and not cfg.metrics_public:
            principal(request)
        return PlainTextResponse(metrics.render(), media_type="text/plain; version=0.0.4")

    @app.get("/ui", tags=["ops"], response_class=HTMLResponse, include_in_schema=False)
    @app.get("/", include_in_schema=False, response_class=HTMLResponse)
    def ui() -> HTMLResponse:
        return HTMLResponse(
            DASHBOARD.read_text(encoding="utf-8"),
            headers={
                "content-security-policy": "default-src 'self'; script-src 'unsafe-inline' 'self'; "
                "style-src 'unsafe-inline' 'self'; frame-ancestors 'none'",
                "x-frame-options": "DENY",
                "referrer-policy": "no-referrer",
            },
        )

    @app.get("/v1/tenants", tags=["policy"])
    def list_tenants(p: Caller) -> dict[str, Any]:
        names = [p.tenant] if p.tenant else sorted(tenants)
        return {
            "default": default_tenant or None,
            "multi_tenant": multi,
            "mode": cfg.mode,
            "tenants": [
                {"name": n, "policy": tenants[n].policy.name, "hash": tenants[n].policy.source_hash} for n in names
            ],
        }

    # ------------------------------------------------------------------ policy + versions
    @app.get("/v1/policy", tags=["policy"])
    def get_policy(rt: Tenant) -> dict[str, Any]:
        return {"tenant": rt.name, "summary": explain(rt.policy), "policy": rt.policy.model_dump(mode="json")}

    @app.get("/v1/policy/versions", tags=["policy"])
    def policy_versions(rt: Tenant) -> list[dict[str, Any]]:
        return db.policy_versions(rt.name)

    def _stored_policy(rt: TenantRuntime, hash_: str) -> tuple[Policy, dict[str, Any]]:
        if hash_ in ("", "current", "active"):
            return rt.policy, {"source": rt.source, "fmt": rt.fmt}
        v = db.policy_version(rt.name, hash_)
        if v is None:
            raise HTTPException(404, f"no stored policy version {hash_!r} for tenant {rt.name!r}")
        if v["fmt"] == "json":
            return Policy.model_validate(json.loads(v["source"])), v
        return compile_policy(v["source"], v["fmt"]), v

    @app.get("/v1/policy/diff", tags=["policy"])
    def policy_diff(
        rt: Tenant,
        base: Annotated[str, Query(max_length=64)],
        target: Annotated[str, Query(max_length=64)] = "current",
    ) -> dict[str, Any]:
        a, _ = _stored_policy(rt, base)
        b, _ = _stored_policy(rt, target)
        d = diff_policies(a, b)
        return d.to_dict() | {"text": d.render()}

    def _swap(rt: TenantRuntime, pol: Policy, source: str, fmt: str) -> dict[str, Any]:
        new = build_runtime(rt.name, pol, source, fmt, rt.path)
        with tenants_lock:
            tenants[rt.name] = new
        d = diff_policies(rt.policy, pol)
        log.warning("policy activated", extra={"tenant": rt.name, "from": rt.policy.source_hash, "to": pol.source_hash})
        return {"tenant": rt.name, "active": pol.source_hash, "previous": rt.policy.source_hash, "diff": d.render()}

    @app.post("/v1/policy/reload", tags=["policy"])
    def policy_reload(rt: ReviewerTenant) -> dict[str, Any]:
        if rt.path is None:
            raise HTTPException(409, "this tenant's policy was passed in code, not loaded from a file")
        try:
            pol, text, fmt = _read_policy_file(rt.path)
        except (PolicyError, OSError) as e:
            raise HTTPException(422, f"policy file does not compile; still running {rt.policy.source_hash}: {e}") from e
        return _swap(rt, pol, text, fmt)

    @app.post("/v1/policy/activate", tags=["policy"])
    def policy_activate(body: ActivateIn, rt: ReviewerTenant) -> dict[str, Any]:
        pol, v = _stored_policy(rt, body.hash)
        return _swap(rt, pol, v["source"], v["fmt"])

    # ------------------------------------------------------------------ supervision API
    @app.post("/v1/sessions/{sid}/user", tags=["supervision"])
    def user(sid: SessionId, body: UserIn, rt: Tenant) -> dict[str, Any]:
        rt.sup.session(rt.sid(sid)).record_user_message(_text(body.text))
        return {"ok": True}

    @app.post("/v1/sessions/{sid}/check/tool", tags=["supervision"])
    def check_tool(sid: SessionId, body: ToolIn, rt: Tenant) -> dict[str, Any]:
        return _decision_out(rt, rt.sup.session(rt.sid(sid)).check_tool_call(body.tool, body.args))

    @app.post("/v1/sessions/{sid}/tool_result", tags=["supervision"])
    def tool_result(sid: SessionId, body: ToolResultIn, rt: Tenant) -> dict[str, Any]:
        rt.sup.session(rt.sid(sid)).record_tool_result(body.tool, body.args, body.result)
        return {"ok": True}

    @app.post("/v1/sessions/{sid}/check/message", tags=["supervision"])
    def check_message(sid: SessionId, body: UserIn, rt: Tenant) -> dict[str, Any]:
        return _decision_out(rt, rt.sup.session(rt.sid(sid)).check_message(_text(body.text)))

    def _approve(rt: TenantRuntime, internal_sid: str, rule_ids: list[str], who: str) -> None:
        s = rt.sup.session(internal_sid)
        for rid in rule_ids:
            s.approve(rid, who)
        if not rule_ids:  # steer-budget escalation: just hand control back
            s.approve("manual-review", who)

    @app.post("/v1/sessions/{sid}/approve", tags=["review"])
    def approve(sid: SessionId, body: ApproveIn, rt: ReviewerTenant, request: Request) -> dict[str, Any]:
        p: Principal = request.state.principal
        who = body.approver or p.id
        if body.rule_id not in {r.id for r in rt.policy.rules}:
            raise HTTPException(404, f"unknown rule id {body.rule_id!r}")
        isid = rt.sid(sid)
        _approve(rt, isid, [body.rule_id], who)
        resolved = []
        for r in db.reviews("pending", session_id=isid, limit=100):
            if body.rule_id in r["rule_ids"] and db.resolve_review(r["id"], "approved", who, "approved via API"):
                resolved.append(r["id"])
        return {"ok": True, "resolved_reviews": resolved}

    @app.get("/v1/sessions/{sid}", tags=["supervision"])
    def get_session(sid: SessionId, rt: Tenant) -> dict[str, Any]:
        isid = rt.sid(sid)
        st = rt.sup.session(isid).state
        return {
            "session_id": sid,
            "tenant": rt.name,
            "steps": st.step_index,
            "escalated": st.escalated,
            "approvals": st.approvals,
            "tools_called": [t.name for t in st.tool_calls],
            "customer_messages": len(st.user_messages),
            "agent_messages": len(st.agent_messages),
            "judge_tokens": st.judge_tokens,
            "pending_reviews": [r["id"] for r in db.reviews("pending", session_id=isid)],
        }

    @app.delete("/v1/sessions/{sid}", tags=["supervision"])
    def delete_session(sid: SessionId, rt: ReviewerTenant) -> dict[str, Any]:
        rt.sup.drop(rt.sid(sid), forget=True)
        return {"ok": True, "note": "session state deleted; audit records are kept for their retention period"}

    @app.get("/v1/sessions/{sid}/audit", tags=["audit"])
    def session_audit(sid: SessionId, rt: Tenant) -> list[dict[str, Any]]:
        return rt.sup.audit.for_session(rt.sid(sid))

    @app.get("/v1/audit", tags=["audit"])
    def audit_query(
        rt: Tenant,
        session: Annotated[str | None, Query(max_length=128)] = None,
        action: Annotated[str | None, Query(pattern="^(allow|steer|block|escalate)$")] = None,
        rule: Annotated[str | None, Query(max_length=128)] = None,
        since: float | None = None,
        interventions: bool = False,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        newest_first: bool = True,
    ) -> list[dict[str, Any]]:
        return db.decisions(
            session_id=rt.sid(session) if session else None,
            action=action,
            rule_id=rule,
            since=since,
            interventions_only=interventions,
            limit=limit,
            newest_first=newest_first,
            tenant=rt.name,
        )

    @app.get("/v1/stats", tags=["audit"])
    def stats(rt: Tenant, since: float | None = None) -> dict[str, Any]:
        counts = db.decision_counts(since=since, tenant=rt.name)
        total = sum(counts.values())
        return {
            "tenant": rt.name,
            "mode": cfg.mode,
            "decisions": total,
            "actions": counts,
            "intervention_rate": round((total - counts.get("allow", 0)) / total, 4) if total else 0.0,
            "top_rules": db.rule_counts(since=since, tenant=rt.name),
            "pending_reviews": db.count_reviews("pending", tenant=rt.name),
            "policy": {"name": rt.policy.name, "hash": rt.policy.source_hash, "rules": len(rt.policy.rules)},
        }

    @app.get("/v1/decisions/{decision_id}", tags=["audit"])
    def get_decision(decision_id: Annotated[str, PathParam(max_length=64)], rt: Tenant) -> dict[str, Any]:
        d = db.decision(decision_id)
        if d is None or (d.get("tenant") or DEFAULT_TENANT) != rt.name:
            raise HTTPException(404, "decision not found")
        return d

    # ------------------------------------------------------------------ review queue
    @app.get("/v1/reviews", tags=["review"])
    def list_reviews(
        rt: Tenant,
        status: Annotated[str | None, Query(pattern="^(pending|approved|rejected|all)$")] = "pending",
        session: Annotated[str | None, Query(max_length=128)] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[dict[str, Any]]:
        return db.reviews(
            None if status == "all" else status,
            session_id=rt.sid(session) if session else None,
            limit=limit,
            tenant=rt.name,
        )

    def _get_review(rt: TenantRuntime, review_id: str) -> dict[str, Any]:
        r = db.review(review_id)
        if r is None or r.get("tenant", DEFAULT_TENANT) != rt.name:
            raise HTTPException(404, "review not found")
        return r

    @app.get("/v1/reviews/{review_id}", tags=["review"])
    def get_review(review_id: Annotated[str, PathParam(max_length=64)], rt: Tenant) -> dict[str, Any]:
        return _get_review(rt, review_id)

    def _resolve(rt: TenantRuntime, review_id: str, status: str, body: ResolveIn, p: Principal) -> dict[str, Any]:
        r = _get_review(rt, review_id)
        who = body.reviewer or p.id
        done = db.resolve_review(review_id, status, who, body.note)
        if done is None:
            raise HTTPException(409, f"review already {r['status']}")
        if status == "approved":
            _approve(rt, r["session_id"], r["rule_ids"], who)
        else:
            s = rt.sup.session(r["session_id"])
            with s._lock:
                s.state.events.append({"role": "supervisor", "text": f"{who} rejected {','.join(r['rule_ids'])}"})
                s._persist()
        log.info("review resolved", extra={"review_id": review_id, "status": status, "reviewer": who})
        return done

    @app.post("/v1/reviews/{review_id}/approve", tags=["review"])
    def approve_review(
        review_id: Annotated[str, PathParam(max_length=64)],
        rt: ReviewerTenant,
        request: Request,
        body: ResolveIn | None = None,
    ) -> dict[str, Any]:
        return _resolve(rt, review_id, "approved", body or ResolveIn(), request.state.principal)

    @app.post("/v1/reviews/{review_id}/reject", tags=["review"])
    def reject_review(
        review_id: Annotated[str, PathParam(max_length=64)],
        rt: ReviewerTenant,
        request: Request,
        body: ResolveIn | None = None,
    ) -> dict[str, Any]:
        return _resolve(rt, review_id, "rejected", body or ResolveIn(), request.state.principal)

    # ------------------------------------------------------------------ OpenAI-compatible proxy
    async def _post_upstream(payload: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        url = f"{upstream}/chat/completions"
        for attempt in range(cfg.upstream_retries + 1):
            last = attempt == cfg.upstream_retries
            try:
                if isinstance(client, httpx.AsyncClient):
                    r = await client.post(url, json=payload, headers=headers)
                else:
                    r = await run_in_threadpool(client.post, url, json=payload, headers=headers)
            except httpx.TimeoutException as e:
                if last:
                    raise HTTPException(504, "upstream model timed out") from e
                await asyncio.sleep(min(8.0, 0.5 * 2**attempt))
                continue
            except httpx.TransportError as e:
                if last:
                    raise HTTPException(502, f"upstream model unreachable ({type(e).__name__})") from e
                await asyncio.sleep(min(8.0, 0.5 * 2**attempt))
                continue
            if r.status_code in _RETRYABLE and not last:
                try:
                    wait = float(r.headers.get("retry-after", ""))
                except ValueError:
                    wait = 0.5 * 2**attempt
                metrics.inc("sopguard_upstream_retries_total", {"status": str(r.status_code)}, help="Upstream retries")
                await asyncio.sleep(min(10.0, max(0.0, wait)))
                continue
            return r
        raise HTTPException(502, "upstream retries exhausted")  # pragma: no cover

    @app.post("/v1/chat/completions", tags=["proxy"])
    async def chat_completions(request: Request) -> JSONResponse:
        p = _admit(request, auth.authenticate(request.headers, allow_bearer=bool(cfg.upstream_api_key)))
        rt = resolve_tenant(request, p)
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise HTTPException(400, "request body must be JSON") from e
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            raise HTTPException(422, "body must be an object with a 'messages' list")
        if body.get("stream"):
            raise HTTPException(400, "streaming is not supported by the SOPGuard proxy")
        messages: list[dict[str, Any]] = [m for m in body["messages"] if isinstance(m, dict)]
        sid = (
            request.headers.get("x-sopguard-session")
            or body.get("user")
            or ("px_" + hashlib.sha256(json.dumps(messages[:2], sort_keys=True).encode()).hexdigest()[:12])
        )
        if not re.match(SID_PATTERN, str(sid)):
            raise HTTPException(422, "invalid session id")
        if cfg.upstream_api_key:
            up_headers = {"Authorization": f"Bearer {cfg.upstream_api_key}"}
        else:
            auth_h = request.headers.get("authorization")
            up_headers = {"Authorization": auth_h} if auth_h else {}
        s: Session = await run_in_threadpool(_replay, rt.sup, rt.sid(sid), messages)
        decisions: list[Decision] = []
        worst = Action.ALLOW
        for _attempt in range(rt.policy.budgets.max_steers_per_step + 1):
            r = await _post_upstream({**body, "messages": messages}, up_headers)
            metrics.inc("sopguard_upstream_requests_total", {"status": str(r.status_code)}, help="Upstream calls")
            if r.status_code >= 400:
                ct = r.headers.get("content-type", "")
                return JSONResponse(r.json() if ct.startswith("application/json") else {"error": r.text}, r.status_code)
            try:
                data = r.json()
                msg = data["choices"][0]["message"]
            except (ValueError, KeyError, IndexError, TypeError) as e:
                raise HTTPException(502, "upstream returned a malformed chat completion") from e
            ds = await run_in_threadpool(_check_choice, s, msg)
            decisions += ds
            worst = max((d.action for d in ds), key=lambda a: a.rank, default=Action.ALLOW)
            if shadow or worst == Action.ALLOW:
                meta = {"session": sid, "action": worst.value, "decisions": [d.id for d in decisions]}
                hdrs = {"x-sopguard-action": "allow", "x-sopguard-session": sid}
                if shadow:
                    meta |= {"enforced": False, "citations": [c for d in ds for c in d.citations()]}
                    hdrs["x-sopguard-shadow-action"] = worst.value
                return JSONResponse(data | {"sopguard": meta}, headers=hdrs)
            if worst != Action.STEER:
                break
            feedback = "\n".join(d.agent_feedback() for d in ds if not d.allowed)
            messages = messages + [{"role": "system", "content": feedback}]
        final = decisions[-1] if decisions else None
        action = Action.ESCALATE if worst in (Action.STEER, Action.ESCALATE) else worst
        if worst == Action.STEER and final is not None:  # steer budget used up inside the proxy
            rec = rt.audit.to_record(final)
            summary = "proxy: agent kept breaking policy after steering; " + _review_summary(rec)
            await run_in_threadpool(open_review, rec, summary)
        content = (
            HANDOFF_TEXT if action == Action.ESCALATE else "I'm sorry, I can't help with that request under our policy."
        )
        out = {
            "id": "chatcmpl-sopguard-" + uuid.uuid4().hex[:10],
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body.get("model", ""),
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
            "sopguard": {
                "session": sid,
                "action": action.value,
                "citations": final.citations() if final else [],
                "decisions": [rt.audit.to_record(d) for d in decisions],
            },
        }
        return JSONResponse(out, headers={"x-sopguard-action": action.value, "x-sopguard-session": sid})

    return app


def attach_freshdesk_webhook(app: FastAPI) -> FastAPI:
    """Mount POST /freshdesk/webhook when domain + token are set (used by Docker and `sopguard serve`)."""
    if not (os.getenv("FRESHDESK_DOMAIN") and os.getenv("SOPGUARD_WEBHOOK_TOKEN")):
        return app
    from sopguard.integrations.freshdesk import FreshdeskClient
    from sopguard.integrations.freshdesk_agent import build_supervisor
    from sopguard.integrations.freshdesk_webhook import freshdesk_router

    llm = get_llm(os.getenv("SOPGUARD_AGENT_LLM", "gemini:gemma-4-26b-a4b-it"))
    sup = build_supervisor(judge_llm=llm, audit_path=os.getenv("SOPGUARD_AUDIT"))
    app.include_router(
        freshdesk_router(
            FreshdeskClient.from_env(),
            llm,
            sup,
            os.environ["SOPGUARD_WEBHOOK_TOKEN"],
            dry_run=os.getenv("SOPGUARD_DRY_RUN") == "1",
        )
    )
    return app


def app_from_env() -> FastAPI:  # uvicorn --factory sopguard.api:app_from_env
    return attach_freshdesk_webhook(create_app())
