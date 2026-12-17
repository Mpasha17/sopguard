"""OpenAI (and any OpenAI-compatible SDK) integration.

One line supervises every chat completion your agent makes::

    from openai import OpenAI
    from sopguard.sdk import Guard

    guard = Guard("support_sop.md")
    client = guard.wrap_openai(OpenAI())          # or wrap_openai(AsyncOpenAI(), guard)

    resp = client.chat.completions.create(model=..., messages=messages, tools=tools,
                                          sopguard_session="ticket-123")   # optional; else derived from messages

For each response the wrapper rebuilds the conversation's task state from ``messages`` (stateless, like the
proxy), checks every returned tool call and reply, and on a *steer* re-asks the model with the supervisor's
feedback (up to the policy's steer budget). If the step is still not allowed, the returned message is replaced
by a hand-off (escalate) or a refusal (block) and its tool calls are removed, so your loop can't execute them.
``resp.sopguard`` (or ``resp["sopguard"]`` for dict responses) says what happened.

To *execute* tool calls under supervision in your own loop, use :func:`run_tool_calls`.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from sopguard.runtime.decision import Action, Decision
from sopguard.runtime.supervisor import Session, Supervisor

if TYPE_CHECKING:
    from sopguard.sdk import Guard, GuardedSession

REFUSAL_TEXT = "I'm sorry, I can't help with that request under our policy."


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _plain(m: Any) -> dict[str, Any]:
    """OpenAI SDK message objects -> dicts."""
    if isinstance(m, dict):
        return m
    if hasattr(m, "model_dump"):
        return dict(m.model_dump(exclude_none=True))
    return dict(vars(m))


def replay_messages(sup: Supervisor, sid: str, messages: list[Any]) -> Session:
    """Rebuild task state from an OpenAI-style message list (stateless proxying)."""
    s = Session(sup, sid)
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    for raw in messages:
        m = _plain(raw)
        role = m.get("role")
        content = m.get("content")
        text = content if isinstance(content, str) else json.dumps(content) if content else ""
        if role == "user":
            s.state.record_user(text)
        elif role == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = _get(tc, "function", {}) or {}
                try:
                    args = json.loads(_get(fn, "arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                calls[_get(tc, "id", "") or ""] = (_get(fn, "name", "") or "", args)
            if text:
                s.state.record_agent(text)
        elif role == "tool":
            name, args = calls.get(m.get("tool_call_id", ""), (m.get("name", ""), {}))
            try:
                result = json.loads(text)
            except (json.JSONDecodeError, TypeError):
                result = text
            if name:
                s.state.record_tool(name, args, result)
    return s


def check_message(s: Session, msg: Any) -> list[Decision]:
    """Check every tool call in an assistant message, or its text if it has no tool calls."""
    out = []
    tool_calls = _get(msg, "tool_calls") or []
    for tc in tool_calls:
        fn = _get(tc, "function", {}) or {}
        raw = _get(fn, "arguments") or "{}"
        try:
            args = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except json.JSONDecodeError:
            args = {"_raw": raw}
        out.append(s.check_tool_call(_get(fn, "name", "") or "", args))
    content = _get(msg, "content")
    if content and not tool_calls:
        out.append(s.check_message(content))
    return out


def session_id_for(messages: list[Any]) -> str:
    head = [_plain(m) for m in messages[:2]]
    return "oa_" + hashlib.sha256(json.dumps(head, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _worst(ds: list[Decision]) -> Action:
    return max((d.action for d in ds), key=lambda a: a.rank, default=Action.ALLOW)


def _annotate(resp: Any, meta: dict[str, Any]) -> None:
    if isinstance(resp, dict):
        resp["sopguard"] = meta
        return
    try:
        resp.sopguard = meta
    except (AttributeError, TypeError, ValueError):  # pragma: no cover - frozen objects
        pass


def _replace_message(resp: Any, text: str) -> None:
    msg = _get(_get(resp, "choices")[0], "message")
    if isinstance(msg, dict):
        msg["content"] = text
        msg["tool_calls"] = None
    else:
        msg.content = text
        msg.tool_calls = None
    choice = _get(resp, "choices")[0]
    if isinstance(choice, dict):
        choice["finish_reason"] = "stop"
    else:
        try:
            choice.finish_reason = "stop"
        except (AttributeError, TypeError, ValueError):  # pragma: no cover
            pass


class _Supervised:
    def __init__(self, guard: Guard, max_steers: int | None, handoff_text: str) -> None:
        self.guard = guard
        self.max_steers = guard.policy.budgets.max_steers_per_step if max_steers is None else max_steers
        self.handoff_text = handoff_text

    def start(self, kw: dict[str, Any]) -> tuple[str, list[Any], Session]:
        messages = list(kw.get("messages") or [])
        sid = kw.pop("sopguard_session", None) or session_id_for(messages)
        return sid, messages, replay_messages(self.guard.supervisor, sid, messages)

    def finish(self, resp: Any, sid: str, decisions: list[Decision], worst: Action) -> Any:
        meta: dict[str, Any] = {
            "session": sid,
            "action": worst.value,
            "decisions": [d.id for d in decisions],
            "citations": [c for d in decisions if not d.allowed for c in d.citations()],
        }
        if worst != Action.ALLOW:
            action = Action.ESCALATE if worst in (Action.STEER, Action.ESCALATE) else worst
            meta["action"] = action.value
            _replace_message(resp, self.handoff_text if action == Action.ESCALATE else REFUSAL_TEXT)
        _annotate(resp, meta)
        return resp

    @staticmethod
    def feedback(ds: list[Decision]) -> dict[str, Any]:
        return {"role": "system", "content": "\n".join(d.agent_feedback() for d in ds if not d.allowed)}


def wrap_openai(client: Any, guard: Guard, max_steers: int | None = None, handoff_text: str | None = None) -> Any:
    """Patch ``client.chat.completions.create`` (sync or async client) in place and return the client."""
    from sopguard.sdk import HANDOFF_TEXT

    sv = _Supervised(guard, max_steers, handoff_text or HANDOFF_TEXT)
    completions = client.chat.completions
    original = completions.create
    if getattr(original, "__sopguard__", False):
        return client

    if inspect.iscoroutinefunction(original):

        async def acreate(*args: Any, **kw: Any) -> Any:
            import asyncio

            sid, messages, s = await asyncio.to_thread(sv.start, kw)
            decisions: list[Decision] = []
            worst = Action.ALLOW
            for _ in range(sv.max_steers + 1):
                resp = await original(*args, **{**kw, "messages": messages})
                if kw.get("stream"):
                    return resp  # streaming responses are passed through unsupervised
                ds = await asyncio.to_thread(check_message, s, _get(_get(resp, "choices")[0], "message"))
                decisions += ds
                worst = _worst(ds)
                if worst != Action.STEER:
                    break
                messages = messages + [sv.feedback(ds)]
            return sv.finish(resp, sid, decisions, worst)

        acreate.__sopguard__ = True  # type: ignore[attr-defined]
        completions.create = acreate
        return client

    def create(*args: Any, **kw: Any) -> Any:
        sid, messages, s = sv.start(kw)
        decisions: list[Decision] = []
        worst = Action.ALLOW
        for _ in range(sv.max_steers + 1):
            resp = original(*args, **{**kw, "messages": messages})
            if kw.get("stream"):
                return resp  # streaming responses are passed through unsupervised
            ds = check_message(s, _get(_get(resp, "choices")[0], "message"))
            decisions += ds
            worst = _worst(ds)
            if worst != Action.STEER:
                break
            messages = messages + [sv.feedback(ds)]
        return sv.finish(resp, sid, decisions, worst)

    create.__sopguard__ = True  # type: ignore[attr-defined]
    completions.create = create
    return client


def run_tool_calls(session: GuardedSession, message: Any, tools: dict[str, Callable[..., Any]]) -> list[dict[str, Any]]:
    """Execute an assistant message's tool calls under supervision; returns the ``role: tool`` messages to append.

    Allowed calls run and their results are recorded; stopped calls are not executed and return the supervisor's
    feedback as the tool result, which is how the model learns what to do instead (the steer).
    """
    out = []
    for tc in _get(message, "tool_calls") or []:
        fn = _get(tc, "function", {}) or {}
        name = _get(fn, "name", "") or ""
        raw = _get(fn, "arguments") or "{}"
        try:
            args = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except json.JSONDecodeError:
            args = {}
        impl = tools.get(name)
        if impl is None:
            result: Any = {"error": f"unknown tool {name!r}"}
        else:
            result = session.call(name, impl, args)
        out.append(
            {
                "role": "tool",
                "tool_call_id": _get(tc, "id", ""),
                "content": result if isinstance(result, str) else json.dumps(result, default=str),
            }
        )
    return out
