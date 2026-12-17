"""Google Gemini (google-genai SDK) integration.

**Automatic function calling (one line).** Gemini calls plain Python functions for you; guard them first::

    from google import genai
    from google.genai import types
    from sopguard.sdk import Guard

    guard = Guard("support_sop.md")
    s = guard.session("ticket-123")
    s.user(customer_message)
    resp = genai.Client().models.generate_content(
        model="gemini-2.5-flash", contents=history,
        config=types.GenerateContentConfig(tools=s.wrap_tools([lookup_order, verify_identity, issue_refund])),
    )
    out = s.reply(resp.text)            # check the final answer before sending it

The wrapped functions keep their signatures and docstrings, so Gemini builds the same tool schemas. A stopped
call returns ``{"error": ..., "supervisor": <feedback with SOP citation>}`` to the model instead of running.

**Manual function calling.** Use :func:`run_function_calls` on a response; it returns the function-response
parts to send back (dicts in the google-genai ``Part`` shape).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sopguard.sdk import GuardedSession, ReplyCheck


def _calls(response_or_calls: Any) -> list[Any]:
    if isinstance(response_or_calls, list):
        return response_or_calls
    calls = getattr(response_or_calls, "function_calls", None)
    if calls is None and isinstance(response_or_calls, dict):
        calls = response_or_calls.get("function_calls")
    return list(calls or [])


def run_function_calls(
    session: GuardedSession, response_or_calls: Any, tools: dict[str, Callable[..., Any]]
) -> list[dict[str, Any]]:
    """Run Gemini function calls under supervision -> ``[{"function_response": {"name", "response"}}]`` parts."""
    parts = []
    for fc in _calls(response_or_calls):
        name = fc.get("name") if isinstance(fc, dict) else fc.name
        args = dict((fc.get("args") if isinstance(fc, dict) else fc.args) or {})
        impl = tools.get(name or "")
        result: Any = {"error": f"unknown tool {name!r}"} if impl is None else session.call(name or "", impl, args)
        if not isinstance(result, dict):
            result = {"result": result}
        parts.append({"function_response": {"name": name, "response": result}})
    return parts


def check_reply(session: GuardedSession, response: Any) -> ReplyCheck:
    """Check a Gemini response's text before it reaches the customer."""
    text = response if isinstance(response, str) else (getattr(response, "text", None) or "")
    return session.reply(text)
