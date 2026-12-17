"""HTTP client for a running SOPGuard service, with the same shape as the in-process SDK.

    from sopguard.client import SOPGuardClient

    sg = SOPGuardClient("https://sopguard.internal", api_key=os.environ["SOPGUARD_API_KEY"], fail_mode="closed")
    s = sg.session("ticket-123")
    s.user(customer_message)

    @s.tool
    def issue_refund(order_id: str, amount: float): ...

    out = s.reply(draft)

Use it when several services share one supervisor (one audit log, one review queue, central policy updates).
``fail_mode`` decides what happens if the service is unreachable after retries: ``"closed"`` (default) treats
the step as escalated, so nothing irreversible happens unsupervised; ``"open"`` lets it through and logs a warning.
"""

from __future__ import annotations

import functools
import inspect
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any, Literal, TypeVar

import httpx

from sopguard.runtime.decision import Action, Decision, StepKind, Violation
from sopguard.sdk import HANDOFF_TEXT, ReplyCheck

F = TypeVar("F", bound=Callable[..., Any])
log = logging.getLogger("sopguard.client")


class SOPGuardUnavailable(RuntimeError):
    pass


class SOPGuardClient:
    def __init__(
        self,
        base_url: str = "http://localhost:8080",
        api_key: str | None = None,
        tenant: str | None = None,
        timeout: float = 15.0,
        retries: int = 2,
        fail_mode: Literal["open", "closed"] = "closed",
        http: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.retries = retries
        self.fail_mode = fail_mode
        headers = {"user-agent": "sopguard-client"}
        if api_key:
            headers["x-api-key"] = api_key
        if tenant:
            headers["x-sopguard-tenant"] = tenant
        self.http = http or httpx.Client(timeout=timeout)
        self.headers = headers

    def request(self, method: str, path: str, json: Any = None, params: dict[str, Any] | None = None) -> Any:
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                r = self.http.request(method, self.base_url + path, json=json, params=params, headers=self.headers)
            except httpx.TransportError as e:
                last = e
            else:
                if r.status_code < 400:
                    return r.json()
                if r.status_code not in (429, 500, 502, 503, 504):
                    detail = r.json().get("detail") if "json" in r.headers.get("content-type", "") else r.text
                    raise httpx.HTTPStatusError(f"{r.status_code}: {detail}", request=r.request, response=r)
                last = RuntimeError(f"HTTP {r.status_code}")
                ra = r.headers.get("retry-after", "")
                if ra.isdigit() and attempt < self.retries:
                    time.sleep(min(10, int(ra)))
                    continue
            if attempt < self.retries:
                time.sleep(min(5.0, 0.3 * 2**attempt))
        raise SOPGuardUnavailable(f"SOPGuard at {self.base_url} unavailable: {last!r}")

    def session(self, session_id: str) -> RemoteSession:
        return RemoteSession(self, session_id)

    # admin helpers
    def health(self) -> dict[str, Any]:
        return dict(self.request("GET", "/health"))

    def reviews(self, status: str = "pending") -> list[dict[str, Any]]:
        return list(self.request("GET", "/v1/reviews", params={"status": status}))

    def approve_review(self, review_id: str, note: str = "") -> dict[str, Any]:
        return dict(self.request("POST", f"/v1/reviews/{review_id}/approve", json={"note": note}))

    def reject_review(self, review_id: str, note: str = "") -> dict[str, Any]:
        return dict(self.request("POST", f"/v1/reviews/{review_id}/reject", json={"note": note}))


def _unavailable_decision(sid: str, kind: StepKind, fail_mode: str, why: str, **step: Any) -> Decision:
    action = Action.ALLOW if fail_mode == "open" else Action.ESCALATE
    violations = []
    if action != Action.ALLOW:
        violations.append(
            Violation(
                rule_id="sopguard-unavailable",
                rule_type="availability",
                action=action,
                message=f"supervisor unavailable ({why}); failing closed",
                source="budget",
            )
        )
    else:
        log.warning("SOPGuard unavailable, failing open: %s", why)
    return Decision(
        id="dec_local_" + uuid.uuid4().hex[:8],
        session_id=sid,
        step_index=-1,
        kind=kind,
        action=action,
        violations=violations,
        note=f"supervisor unavailable: {why}",
        **step,
    )


class RemoteSession:
    def __init__(self, client: SOPGuardClient, session_id: str) -> None:
        self.client = client
        self.id = session_id
        self._base = f"/v1/sessions/{session_id}"

    def user(self, text: str) -> None:
        self.client.request("POST", self._base + "/user", json={"text": text})

    def record(self, name: str, args: dict[str, Any], result: Any) -> None:
        self.client.request("POST", self._base + "/tool_result", json={"tool": name, "args": args, "result": result})

    def check_tool(self, name: str, args: dict[str, Any]) -> Decision:
        try:
            d = self.client.request("POST", self._base + "/check/tool", json={"tool": name, "args": args})
        except SOPGuardUnavailable as e:
            return _unavailable_decision(self.id, StepKind.TOOL_CALL, self.client.fail_mode, str(e), tool=name)
        dec = Decision.model_validate(d)
        if d.get("enforced") is False:  # service runs in shadow mode
            dec.action = Action.ALLOW
        return dec

    def call(self, name: str, fn: Callable[..., Any], args: dict[str, Any]) -> Any:
        d = self.check_tool(name, args)
        if not d.allowed:
            return {
                "error": f"not executed: {d.action.value} by supervisor",
                "supervisor": d.agent_feedback(),
                "decision_id": d.id,
            }
        result = fn(**args)
        try:
            self.record(name, args, result)
        except SOPGuardUnavailable as e:
            log.warning("could not record tool result: %s", e)
        return result

    def tool(self, fn: F | None = None, *, name: str | None = None) -> Any:
        def wrap(f: F) -> F:
            tool_name = name or f.__name__
            sig = inspect.signature(f)

            @functools.wraps(f)
            def inner(*a: Any, **kw: Any) -> Any:
                bound = sig.bind(*a, **kw)
                bound.apply_defaults()
                return self.call(tool_name, lambda **k: f(**k), dict(bound.arguments))

            return inner  # type: ignore[return-value]

        return wrap(fn) if fn is not None else wrap

    def reply(self, text: str) -> ReplyCheck:
        try:
            d = self.client.request("POST", self._base + "/check/message", json={"text": text})
            dec = Decision.model_validate(d)
            if d.get("enforced") is False:
                dec.action = Action.ALLOW
        except SOPGuardUnavailable as e:
            dec = _unavailable_decision(self.id, StepKind.MESSAGE, self.client.fail_mode, str(e), message=text)
        if dec.allowed:
            return ReplyCheck(True, text, "", dec)
        return ReplyCheck(False, HANDOFF_TEXT if dec.action == Action.ESCALATE else "", dec.agent_feedback(), dec)

    def approve(self, rule_id: str, approver: str = "") -> dict[str, Any]:
        return dict(
            self.client.request("POST", self._base + "/approve", json={"rule_id": rule_id, "approver": approver})
        )

    def audit(self) -> list[dict[str, Any]]:
        return list(self.client.request("GET", self._base + "/audit"))
