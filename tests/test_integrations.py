"""One-line integrations: OpenAI client wrapper, tool-call runner, Gemini helpers, async tools, remote client."""

import asyncio
import json
from types import SimpleNamespace

import httpx
from conftest import pick
from fastapi.testclient import TestClient

from sopguard.adapters.gemini import check_reply, run_function_calls
from sopguard.adapters.openai import run_tool_calls
from sopguard.api import create_app
from sopguard.client import SOPGuardClient
from sopguard.sdk import Guard
from sopguard.server.settings import Settings


def tc(name, args, id_="c1"):
    return {"id": id_, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class FakeCompletions:
    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []

    def create(self, **kw):
        self.seen.append(kw)
        return {"choices": [{"index": 0, "finish_reason": "tool_calls", "message": self.replies.pop(0)}]}


def fake_client(replies):
    comp = FakeCompletions(replies)
    return SimpleNamespace(chat=SimpleNamespace(completions=comp)), comp


def test_wrap_openai_steers_then_allows(policy, shop):
    lo = pick(shop)
    client, comp = fake_client([
        {"role": "assistant", "content": None, "tool_calls": [tc("issue_refund", {"order_id": lo["order_id"], "amount": 5})]},
        {"role": "assistant", "content": "Could you confirm the email on the order and your ZIP?"},
    ])  # fmt: skip
    guard = Guard(policy)
    guard.wrap_openai(client)
    guard.wrap_openai(client)  # idempotent
    resp = client.chat.completions.create(
        model="m", messages=[{"role": "user", "content": f"refund {lo['order_id']}"}], sopguard_session="oa1"
    )
    assert resp["sopguard"]["action"] == "allow" and "ZIP" in resp["choices"][0]["message"]["content"]
    assert len(comp.seen) == 2 and comp.seen[1]["messages"][-1]["role"] == "system"
    assert "sopguard_session" not in comp.seen[0]


def test_wrap_openai_replaces_message_when_steering_fails(policy, shop):
    lo = pick(shop)
    bad = {
        "role": "assistant",
        "content": None,
        "tool_calls": [tc("issue_refund", {"order_id": lo["order_id"], "amount": 5})],
    }
    client, comp = fake_client([bad, bad, bad])
    Guard(policy).wrap_openai(client)
    resp = client.chat.completions.create(model="m", messages=[{"role": "user", "content": "refund now"}])
    msg = resp["choices"][0]["message"]
    assert resp["sopguard"]["action"] == "escalate" and msg["tool_calls"] is None and "specialist" in msg["content"]
    assert len(comp.seen) == 3


def test_wrap_async_openai(policy):
    class AComp:
        async def create(self, **kw):
            return {"choices": [{"message": {"role": "assistant", "content": "Hi there!"}}]}

    client = SimpleNamespace(chat=SimpleNamespace(completions=AComp()))
    Guard(policy).wrap_openai(client)
    resp = asyncio.run(client.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}]))
    assert resp["sopguard"]["action"] == "allow"


def test_run_tool_calls(policy, shop):
    lo = pick(shop)
    s = Guard(policy).session("rt")
    s.user(f"refund {lo['order_id']}")
    msg = {
        "tool_calls": [
            tc("lookup_order", {"order_id": lo["order_id"]}),
            tc("issue_refund", {"order_id": lo["order_id"], "amount": 5}, "c2"),
        ]
    }
    ran = []

    def lookup_order(order_id):
        ran.append("lookup")
        return shop.lookup_order(order_id)

    out = run_tool_calls(s, msg, {"lookup_order": lookup_order, "issue_refund": lambda **k: ran.append("refund")})
    assert ran == ["lookup"] and out[1]["tool_call_id"] == "c2" and "SUPERVISOR" in out[1]["content"]


def test_gemini_helpers_and_wrap_tools(policy, shop):
    lo = pick(shop)
    s = Guard(policy).session("gm")

    def lookup_order(order_id: str) -> dict:
        """Look up an order."""
        return shop.lookup_order(order_id)

    def issue_refund(order_id: str, amount: float) -> dict:
        return {"ok": True}

    wrapped = s.wrap_tools([lookup_order, issue_refund])
    assert wrapped[0].__doc__ == "Look up an order." and wrapped[0].__name__ == "lookup_order"
    assert wrapped[0](lo["order_id"])["order_id"] == lo["order_id"]
    calls = SimpleNamespace(
        function_calls=[SimpleNamespace(name="issue_refund", args={"order_id": lo["order_id"], "amount": 5})]
    )
    parts = run_function_calls(s, calls, {"issue_refund": issue_refund})
    assert "supervisor" in parts[0]["function_response"]["response"]
    assert not check_reply(s, SimpleNamespace(text="Your refund has been issued!")).allowed


def test_async_tool_decorator(policy):
    s = Guard(policy).session("as")

    @s.tool
    async def issue_refund(order_id: str, amount: float):
        return {"ok": True}

    out = asyncio.run(issue_refund("NW-1", 5))
    assert "supervisor" in out


def test_guard_persists_and_calls_hook(policy, tmp_path):
    seen = []
    g = Guard(policy, db=tmp_path / "g.db", redact=True, on_decision=seen.append)
    g.session("h").reply("email me at a@b.co")
    assert len(seen) == 1 and g.audit.for_session("h")[0]["redacted"]
    g2 = Guard(policy, db=tmp_path / "g.db")
    assert g2.session("h").session.state.step_index == 1


def test_remote_client_against_service(policy, shop):
    app = create_app(policy, settings=Settings(api_keys=["k" * 20], log_level="WARNING"))
    sg = SOPGuardClient("http://testserver", api_key="k" * 20, http=TestClient(app))
    s = sg.session("remote")
    lo = pick(shop)
    s.user(f"refund {lo['order_id']}")

    @s.tool
    def issue_refund(order_id: str, amount: float):
        raise AssertionError("must not run")

    assert "verify" in issue_refund(lo["order_id"], 5)["supervisor"]
    assert not s.reply("Your refund has been issued").allowed
    assert len(s.audit()) == 2 and sg.health()["ok"]


def test_remote_client_fails_closed_or_open():
    def down(req):
        raise httpx.ConnectError("down")

    http = httpx.Client(transport=httpx.MockTransport(down))
    closed = SOPGuardClient("http://x", retries=0, http=http).session("s")
    d = closed.check_tool("issue_refund", {})
    assert d.action.value == "escalate" and d.violations[0].rule_id == "sopguard-unavailable"
    opened = SOPGuardClient("http://x", retries=0, fail_mode="open", http=http).session("s")
    assert opened.check_tool("issue_refund", {}).allowed


def test_otel_listener_exports_spans(policy):
    import pytest

    sdk = pytest.importorskip("opentelemetry.sdk.trace")
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from sopguard.observability import otel_listener

    exporter = InMemorySpanExporter()
    provider = sdk.TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    import opentelemetry.trace as trace

    tracer = provider.get_tracer("t")
    orig = trace.get_tracer
    trace.get_tracer = lambda *a, **k: tracer
    try:
        g = Guard(policy, on_decision=otel_listener())
    finally:
        trace.get_tracer = orig
    g.session("o").reply("Your refund has been issued!")
    span = exporter.get_finished_spans()[0]
    assert span.name == "sopguard.decision" and span.attributes["sopguard.action"] == "steer"
    assert "no-false-refund-claim" in span.attributes["sopguard.rule_ids"]


def test_session_ttl_and_lru(policy):
    from sopguard.runtime.supervisor import Supervisor

    sup = Supervisor(policy, max_sessions=2, session_ttl_s=1000)
    for sid in ("a", "b", "c"):
        sup.session(sid).record_user_message("hi")
    assert sup.active_sessions() == 2
    assert sup.session("a").state.user_messages == []  # evicted, fresh state
    sup2 = Supervisor(policy, session_ttl_s=0.0001)
    sup2.session("x").record_user_message("hi")
    import time

    time.sleep(0.01)
    assert sup2.session("x").state.user_messages == []
