"""Service configuration, read from environment variables (12-factor). See docs/OPERATIONS.md for the full table."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_POLICY = Path(__file__).resolve().parents[1] / "demo" / "northwind_sop.md"


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    v = os.getenv(name, "").strip()
    return int(v) if v else default


def _float(name: str, default: float) -> float:
    v = os.getenv(name, "").strip()
    return float(v) if v else default


def _list(name: str) -> list[str]:
    return [x.strip() for x in os.getenv(name, "").split(",") if x.strip()]


def _tenant_keys(raw: str) -> dict[str, str]:
    """``acme=KEY1,globex=KEY2`` -> {KEY1: acme, KEY2: globex}."""
    out: dict[str, str] = {}
    for part in raw.split(","):
        if part.strip():
            tenant, sep, key = part.strip().partition("=")
            if not sep or not tenant or not key:
                raise RuntimeError("SOPGUARD_TENANT_KEYS must look like tenant=key,tenant2=key2")
            out[key.strip()] = tenant.strip()
    return out


@dataclass
class Settings:
    policy_path: str = str(DEFAULT_POLICY)
    policy_dir: str = ""  # multi-tenant: one policy file per tenant (<tenant>.md|.yaml), tenant = file stem
    default_tenant: str = ""  # tenant used when a request names none (multi-tenant mode)
    tenant_keys: dict[str, str] = field(default_factory=dict)  # api key -> the only tenant it may use
    mode: str = "enforce"  # enforce | shadow (decide and audit, but never stop anything)
    judge_llm: str = "fake"
    upstream_url: str = "https://api.groq.com/openai/v1"
    upstream_api_key: str = ""  # if set, the proxy uses it upstream and ignores the caller's Authorization header
    upstream_timeout_s: float = 60.0
    upstream_retries: int = 2
    audit_path: str | None = None  # optional JSONL mirror of the audit log
    db_url: str = ":memory:"  # SQLite file for audit, sessions and reviews (":memory:" = lost on restart)
    api_keys: list[str] = field(default_factory=list)
    reviewer_keys: list[str] = field(default_factory=list)
    require_auth: bool = False
    rate_limit_per_minute: int = 600  # per API key (or client IP when auth is off); 0 disables
    max_body_bytes: int = 1_000_000
    max_text_chars: int = 32_000
    session_ttl_s: float = 86_400.0
    max_sessions: int = 10_000
    redact_pii: bool = True
    log_format: str = "json"  # json | text
    log_level: str = "INFO"
    escalation_webhook: str = ""
    escalation_webhook_format: str = "json"  # json | slack
    public_url: str = ""  # used in notification links, e.g. https://sopguard.example.com
    otel: bool = False
    metrics_public: bool = False

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            policy_path=os.getenv("SOPGUARD_POLICY") or str(DEFAULT_POLICY),
            policy_dir=os.getenv("SOPGUARD_POLICY_DIR", ""),
            default_tenant=os.getenv("SOPGUARD_DEFAULT_TENANT", ""),
            tenant_keys=_tenant_keys(os.getenv("SOPGUARD_TENANT_KEYS", "")),
            mode=os.getenv("SOPGUARD_MODE", "enforce").strip().lower() or "enforce",
            judge_llm=os.getenv("SOPGUARD_JUDGE_LLM") or "fake",
            upstream_url=os.getenv("SOPGUARD_UPSTREAM") or "https://api.groq.com/openai/v1",
            upstream_api_key=os.getenv("SOPGUARD_UPSTREAM_API_KEY", ""),
            upstream_timeout_s=_float("SOPGUARD_UPSTREAM_TIMEOUT_S", 60.0),
            upstream_retries=_int("SOPGUARD_UPSTREAM_RETRIES", 2),
            audit_path=os.getenv("SOPGUARD_AUDIT") or None,
            db_url=os.getenv("SOPGUARD_DB") or ":memory:",
            api_keys=_list("SOPGUARD_API_KEYS"),
            reviewer_keys=_list("SOPGUARD_REVIEWER_KEYS"),
            require_auth=_bool("SOPGUARD_REQUIRE_AUTH", False),
            rate_limit_per_minute=_int("SOPGUARD_RATE_LIMIT_PER_MINUTE", 600),
            max_body_bytes=_int("SOPGUARD_MAX_BODY_BYTES", 1_000_000),
            max_text_chars=_int("SOPGUARD_MAX_TEXT_CHARS", 32_000),
            session_ttl_s=_float("SOPGUARD_SESSION_TTL_S", 86_400.0),
            max_sessions=_int("SOPGUARD_MAX_SESSIONS", 10_000),
            redact_pii=_bool("SOPGUARD_REDACT_PII", True),
            log_format=os.getenv("SOPGUARD_LOG_FORMAT", "json"),
            log_level=os.getenv("SOPGUARD_LOG_LEVEL", "INFO"),
            escalation_webhook=os.getenv("SOPGUARD_ESCALATION_WEBHOOK", ""),
            escalation_webhook_format=os.getenv("SOPGUARD_ESCALATION_WEBHOOK_FORMAT", "json"),
            public_url=os.getenv("SOPGUARD_PUBLIC_URL", "").rstrip("/"),
            otel=_bool("SOPGUARD_OTEL", False),
            metrics_public=_bool("SOPGUARD_METRICS_PUBLIC", False),
        )

    def validate(self) -> None:
        if self.require_auth and not self.auth_enabled:
            raise RuntimeError("SOPGUARD_REQUIRE_AUTH=1 but SOPGUARD_API_KEYS is empty; refusing to start")
        if self.mode not in ("enforce", "shadow"):
            raise RuntimeError("SOPGUARD_MODE must be enforce or shadow")
        for k in self.api_keys + self.reviewer_keys + list(self.tenant_keys):
            if len(k) < 16:
                raise RuntimeError("API keys must be at least 16 characters (use: openssl rand -hex 24)")
        if self.log_format not in ("json", "text"):
            raise RuntimeError("SOPGUARD_LOG_FORMAT must be json or text")
        if self.escalation_webhook_format not in ("json", "slack"):
            raise RuntimeError("SOPGUARD_ESCALATION_WEBHOOK_FORMAT must be json or slack")

    @property
    def auth_enabled(self) -> bool:
        return bool(self.api_keys or self.reviewer_keys or self.tenant_keys)
