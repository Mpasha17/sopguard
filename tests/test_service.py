"""Production features of the HTTP service: auth, limits, review queue, tenants, policy versions, shadow mode."""

import json
from pathlib import Path

import httpx
import pytest
from conftest import SOP, pick, verified_session  # noqa: F401
from fastapi.testclient import TestClient

from sopguard.api import create_app
from sopguard.server.settings import Settings
from sopguard.storage import Store

KEY = "k" * 24
REVIEWER = "r" * 24


def app(policy=None, **kw):
    settings = kw.pop("settings", None) or Settings(log_format="text", log_level="WARNING")
    return create_app(policy, settings=settings, **kw)


def verified(c, shop, lo, sid, headers=None):
    cust = shop.customer(lo["customer_id"])
    h = headers or {}
    c.post(
        f"/v1/sessions/{sid}/user",
        json={"text": f"refund {lo['order_id']}, {cust['email']} zip {cust['zip']}"},
        headers=h,
    )
    c.post(
        f"/v1/sessions/{sid}/tool_result",
        json={"tool": "lookup_order", "args": {"order_id": lo["order_id"]}, "result": lo},
        headers=h,
    )
    args = {"order_id": lo["order_id"], "email": cust["email"], "zip_code": cust["zip"]}
    assert c.post(f"/v1/sessions/{sid}/check/tool", json={"tool": "verify_identity", "args": args}, headers=h).json()[
        "allowed"
    ]
    c.post(
        f"/v1/sessions/{sid}/tool_result",
        json={"tool": "verify_identity", "args": args, "result": shop.verify_identity(**args)},
        headers=h,
    )


def test_ops_endpoints(policy):
    c = TestClient(app(policy))
    assert c.get("/livez").json() == {"ok": True}
    r = c.get("/readyz")
    assert r.status_code == 200 and r.json()["checks"]["database"]
    h = c.get("/health").json()
    assert h["ok"] and h["tenants"] == 1 and h["mode"] == "enforce"
    assert "x-request-id" in c.get("/livez").headers
    ui = c.get("/ui")
    assert (
        ui.status_code == 200 and "SOPGuard" in ui.text and "frame-ancestors" in ui.headers["content-security-policy"]
    )


def test_auth_and_reviewer_role(policy):
    c = TestClient(app(policy, settings=Settings(api_keys=[KEY], reviewer_keys=[REVIEWER], log_level="WARNING")))
    assert c.get("/livez").status_code == 200  # probes stay open
    assert c.get("/v1/policy").status_code == 401
    assert c.get("/v1/policy", headers={"x-api-key": "wrong" * 5}).status_code == 401
    assert c.get("/v1/policy", headers={"x-api-key": KEY}).status_code == 200
    assert c.get("/v1/policy", headers={"authorization": f"Bearer {KEY}"}).status_code == 200
    body = {"rule_id": "manager-approval-over-200"}
    assert c.post("/v1/sessions/s/approve", json=body, headers={"x-api-key": KEY}).status_code == 403
    assert c.post("/v1/sessions/s/approve", json=body, headers={"x-api-key": REVIEWER}).status_code == 200
    assert c.get("/metrics").status_code == 401


def test_settings_validation():
    with pytest.raises(RuntimeError):
        Settings(require_auth=True).validate()
    with pytest.raises(RuntimeError):
        Settings(api_keys=["short"]).validate()


def test_rate_limit_and_body_limit(policy):
    c = TestClient(app(policy, settings=Settings(rate_limit_per_minute=3, max_body_bytes=2000, log_level="WARNING")))
    codes = [c.get("/v1/policy").status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[-1] == 429
    c2 = TestClient(app(policy, settings=Settings(max_body_bytes=2000, log_level="WARNING")))
    r = c2.post("/v1/sessions/s/user", json={"text": "x" * 5000})
    assert r.status_code == 413
    assert c2.post("/v1/sessions/bad id!/user", json={"text": "hi"}).status_code in (404, 422)


def test_escalation_opens_review_and_approval_unblocks(policy, shop):
    sent = []
    notifier = type("N", (), {"send": lambda self, r: sent.append(r), "close": lambda self: None})()
    c = TestClient(app(policy, notifier=notifier))
    lo = pick(shop, min_total=200, max_total=10_000)
    verified(c, shop, lo, "big")
    refund = {"tool": "issue_refund", "args": {"order_id": lo["order_id"], "amount": lo["total"]}}
    d = c.post("/v1/sessions/big/check/tool", json=refund).json()
    assert d["action"] == "escalate" and not d["allowed"]
    c.post("/v1/sessions/big/check/tool", json=refund)  # same escalation again: no duplicate review
    reviews = c.get("/v1/reviews").json()
    assert len(reviews) == 1 and reviews[0]["rule_ids"] == ["manager-approval-over-200"] and len(sent) == 1
    rid = reviews[0]["id"]
    assert c.get("/v1/sessions/big").json()["pending_reviews"] == [rid]
    assert c.post(f"/v1/reviews/{rid}/approve", json={"note": "ok by manager"}).json()["status"] == "approved"
    assert c.post(f"/v1/reviews/{rid}/approve").status_code == 409
    assert c.post("/v1/sessions/big/check/tool", json=refund).json()["action"] == "allow"
    assert c.get("/v1/reviews?status=approved").json()[0]["note"] == "ok by manager"
    stats = c.get("/v1/stats").json()
    assert stats["actions"]["escalate"] == 2 and "manager-approval-over-200" in stats["top_rules"]
    m = c.get("/metrics").text
    assert 'sopguard_decisions_total{action="escalate",kind="tool_call"} 2' in m and "sopguard_reviews_pending 0" in m


def test_reject_review(policy, shop):
    c = TestClient(app(policy))
    lo = pick(shop, min_total=200, max_total=10_000)
    verified(c, shop, lo, "rej")
    c.post(
        "/v1/sessions/rej/check/tool",
        json={"tool": "issue_refund", "args": {"order_id": lo["order_id"], "amount": lo["total"]}},
    )
    rid = c.get("/v1/reviews").json()[0]["id"]
    assert c.post(f"/v1/reviews/{rid}/reject", json={"note": "no"}).json()["status"] == "rejected"
    d = c.post(
        "/v1/sessions/rej/check/tool",
        json={"tool": "issue_refund", "args": {"order_id": lo["order_id"], "amount": lo["total"]}},
    )
    assert d.json()["action"] == "escalate"


def test_audit_query_and_redaction(policy, shop):
    c = TestClient(app(policy))
    c.post("/v1/sessions/p1/check/message", json={"text": "Card 4111 1111 1111 1111, mail me at bob@example.com"})
    rows = c.get("/v1/audit?interventions=true").json()
    assert rows and "4111" not in json.dumps(rows) and "bob@example.com" not in json.dumps(rows)
    assert rows[0]["redacted"] is True
    assert c.get(f"/v1/decisions/{rows[0]['id']}").json()["id"] == rows[0]["id"]
    assert c.get("/v1/audit?action=nope").status_code == 422


def test_state_survives_restart(policy, shop, tmp_path):
    db = tmp_path / "sg.db"
    lo = pick(shop)
    s = Settings(db_url=str(db), log_level="WARNING")
    c1 = TestClient(app(policy, settings=s))
    verified(c1, shop, lo, "persist")
    c2 = TestClient(app(policy, settings=Settings(db_url=str(db), log_level="WARNING")))  # "restarted" service
    d = c2.post(
        "/v1/sessions/persist/check/tool",
        json={"tool": "issue_refund", "args": {"order_id": lo["order_id"], "amount": 1}},
    )
    assert d.json()["action"] == "allow"
    assert len(c2.get("/v1/sessions/persist/audit").json()) == 2
    assert c2.delete("/v1/sessions/persist").json()["ok"]
    d = c2.post(
        "/v1/sessions/persist/check/tool",
        json={"tool": "issue_refund", "args": {"order_id": lo["order_id"], "amount": 1}},
    )
    assert d.json()["action"] == "steer"


def test_shadow_mode_never_stops(policy, shop):
    c = TestClient(app(policy, settings=Settings(mode="shadow", log_level="WARNING")))
    lo = pick(shop)
    d = c.post(
        "/v1/sessions/sh/check/tool", json={"tool": "issue_refund", "args": {"order_id": lo["order_id"], "amount": 5}}
    ).json()
    assert d["allowed"] and not d["enforced"] and d["action"] == "steer" and "verify" in d["would_be_feedback"]
    assert c.get("/v1/audit?interventions=true").json()[0]["mode"] == "shadow"


def _policy_dir(tmp_path: Path) -> Path:
    d = tmp_path / "policies"
    d.mkdir()
    (d / "acme.md").write_text(SOP.read_text())
    starter = Path(__file__).resolve().parents[1] / "src" / "sopguard" / "templates" / "starter_sop.md"
    (d / "globex.md").write_text(starter.read_text())
    return d


def test_multi_tenant(policy, tmp_path):
    d = _policy_dir(tmp_path)
    acme_key, globex_key = "a" * 20, "g" * 20
    s = Settings(policy_dir=str(d), tenant_keys={acme_key: "acme", globex_key: "globex"}, log_level="WARNING")
    c = TestClient(app(settings=s))
    assert c.get("/v1/policy", headers={"x-api-key": acme_key}).json()["policy"]["name"] == "northwind-support"
    assert c.get("/v1/policy", headers={"x-api-key": globex_key}).json()["policy"]["name"] == "acme-support"
    assert c.get("/v1/policy", headers={"x-api-key": acme_key, "x-sopguard-tenant": "globex"}).status_code == 403
    assert [t["name"] for t in c.get("/v1/tenants", headers={"x-api-key": globex_key}).json()["tenants"]] == ["globex"]
    h = {"x-api-key": globex_key}
    r = c.post(
        "/v1/sessions/same-id/check/tool",
        json={"tool": "issue_credit", "args": {"account_id": "A", "amount": 5}},
        headers=h,
    )
    assert r.json()["action"] == "steer" and r.json()["session_id"] == "globex/same-id"
    assert c.get("/v1/audit", headers={"x-api-key": acme_key}).json() == []  # tenants don't see each other
    assert len(c.get("/v1/audit", headers=h).json()) == 1
    # an unbound key must name a tenant
    c2 = TestClient(app(settings=Settings(policy_dir=str(d), log_level="WARNING")))
    assert c2.get("/v1/policy").status_code == 400
    assert c2.get("/v1/policy", headers={"x-sopguard-tenant": "acme"}).status_code == 200
    assert c2.get("/v1/policy", headers={"x-sopguard-tenant": "nope"}).status_code == 404


def test_policy_versions_reload_and_rollback(tmp_path):
    d = _policy_dir(tmp_path)
    c = TestClient(app(settings=Settings(policy_dir=str(d), default_tenant="globex", log_level="WARNING")))
    v1 = c.get("/v1/policy").json()["policy"]["source_hash"]
    f = d / "globex.md"
    f.write_text(f.read_text().replace("max: 50", "max: 75"))
    r = c.post("/v1/policy/reload").json()
    assert r["previous"] == v1 and r["active"] != v1 and "max: 50.0 -> 75.0" in r["diff"]
    versions = c.get("/v1/policy/versions").json()
    assert [v["active"] for v in versions] == [True, False] and versions[1]["hash"] == v1
    diff = c.get(f"/v1/policy/diff?base={v1}").json()
    assert diff["changed"][0]["id"] == "credit-over-50-needs-lead"
    f.write_text("not a policy")
    assert c.post("/v1/policy/reload").status_code == 422  # still running the last good version
    assert c.post("/v1/policy/activate", json={"hash": v1}).json()["active"] == v1
    assert c.get("/v1/policy").json()["policy"]["source_hash"] == v1


def test_proxy_retries_upstream_errors(policy):
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503, headers={"retry-after": "0"}, json={"error": "busy"})
        return httpx.Response(
            200, json={"choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello!"}}]}
        )

    up = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    c = TestClient(app(policy, upstream_url="http://up/v1", http_client=up))
    r = c.post("/v1/chat/completions", json={"model": "m", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200 and r.headers["x-sopguard-action"] == "allow" and len(calls) == 2
    bad = c.post("/v1/chat/completions", content=b"not json", headers={"content-type": "application/json"})
    assert bad.status_code == 400


def test_store_migrates_v1_database(tmp_path):
    import sqlite3

    from sopguard.storage import MIGRATIONS

    p = tmp_path / "old.db"
    conn = sqlite3.connect(p)
    for stmt in MIGRATIONS[0].split(";"):
        if stmt.strip():
            conn.execute(stmt)
    conn.execute("PRAGMA user_version = 1")
    conn.execute(
        "INSERT INTO decisions (id, session_id, ts, action, kind, record) VALUES ('d1','s1',1,'allow','message','{}')"
    )
    conn.commit()
    conn.close()
    st = Store(p)
    assert st.schema_version == len(MIGRATIONS)
    assert st.decision_counts(tenant="default") == {"allow": 1}
