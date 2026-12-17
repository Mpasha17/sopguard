# Integrations

SOPGuard checks two kinds of agent step: a **tool call** before it runs, and an **outgoing message** before it is
sent. Every integration below does the same three things: record what the customer said, check each planned tool
call (and record its result if it ran), and check the reply. Pick the one that matches how your agent is built.

| Your agent | Use | Where SOPGuard runs |
|---|---|---|
| Python, any framework | `Guard` + `@s.tool` / `s.reply()` | in your process |
| OpenAI SDK (or any OpenAI-compatible SDK: Groq, Together, vLLM, ...) | `guard.wrap_openai(client)` | in your process |
| Google Gemini (`google-genai`) | `s.wrap_tools([...])` | in your process |
| LangGraph | `SupervisedToolNode`, `ReplyGuardNode` | in your process |
| Several services, one audit log and review queue | `SOPGuardClient` | a SOPGuard service |
| Any language, no code change | the OpenAI-compatible proxy | a SOPGuard service |
| Any language, explicit calls | the HTTP session API | a SOPGuard service |

## Python SDK

```python
from sopguard.sdk import Guard

guard = Guard(
    "support_sop.md",
    judge_llm=None,            # or sopguard.llm.make_llm("gemini") for semantic rules
    db="sopguard.db",          # optional: persist audit + session state (survives restarts)
    redact=True,               # redact card numbers, emails and phones in stored records
    on_decision=print,         # optional callback for every decision (metrics, tracing)
)
s = guard.session("ticket-123")

@s.tool
def issue_refund(order_id: str, amount: float) -> dict: ...

s.user("Please refund NW-10001")
issue_refund("NW-10001", 40)      # stopped: returns {"error": ..., "supervisor": "<feedback with SOP citation>"}
out = s.reply("Your refund has been issued!")
out.allowed, out.action, out.feedback
```

* `on_intervention="raise"` raises `SupervisorIntervention` (`Steered`, `Blocked`, `Escalated`) instead of returning the error dict.
* `s.wrap_tools([f, g])` wraps several functions at once (sync or `async def`), keeping signatures and docstrings.
* `s.call(name, fn, args)` / `await s.acall(...)` check and run a single call without a decorator.
* `s.record(tool, args, result)` records a tool that ran outside SOPGuard so state stays correct.
* `s.approve(rule_id)` records a human approval for a parked (escalated) action.

## OpenAI SDK, one line

```python
from openai import OpenAI
client = guard.wrap_openai(OpenAI())   # AsyncOpenAI works the same way; wrapping twice is a no-op

resp = client.chat.completions.create(
    model="gpt-4.1-mini", messages=messages, tools=tools,
    sopguard_session="ticket-123",     # optional; otherwise derived from the first user message
)
resp.sopguard   # {"session": ..., "action": "allow" | "escalate" | "block", "decisions": [...], "citations": [...]}
```

For every response, the wrapper rebuilds the task state from `messages` (the same stateless replay the proxy
uses), checks each returned tool call and the reply, and on a **steer** calls the model again with the
supervisor's feedback appended (up to the policy's steer budget). If the step is still not allowed, the tool
calls are removed and the message content is replaced with a hand-off or refusal, so your tool loop cannot run
them. Then run the allowed calls in your loop as usual, or let SOPGuard do it:

```python
from sopguard.adapters.openai import run_tool_calls
s = guard.session("ticket-123")
messages += run_tool_calls(s, resp.choices[0].message, {"lookup_order": lookup_order, "issue_refund": issue_refund})
```

`run_tool_calls` executes allowed calls, records their results, and returns the supervisor's feedback as the
tool result for stopped ones. That is how the model learns what to do instead.

## Google Gemini

With automatic function calling, Gemini calls your Python functions itself. Wrap them first:

```python
from google import genai
from google.genai import types

s = guard.session("ticket-123")
s.user(customer_message)
resp = genai.Client().models.generate_content(
    model="gemini-2.5-flash", contents=history,
    config=types.GenerateContentConfig(tools=s.wrap_tools([lookup_order, verify_identity, issue_refund])),
)
out = s.reply(resp.text)
```

A stopped call returns `{"error": ..., "supervisor": ...}` to the model instead of running. With manual
function calling, `sopguard.adapters.gemini.run_function_calls(s, resp, tools)` returns the function-response
parts to send back, and `check_reply(s, resp)` checks the text.

## LangGraph

```python
from sopguard.adapters.langgraph import SupervisedToolNode, ReplyGuardNode, route_after_guard

graph.add_node("tools", SupervisedToolNode(tools, guard))   # or guard.langgraph_tools(tools)
graph.add_node("guard", ReplyGuardNode(guard))
graph.add_conditional_edges("guard", route_after_guard, {"agent": "agent", "end": END})
```

Install with `pip install "sopguard[langgraph]"`.

## HTTP client (remote supervisor)

Run one SOPGuard service and point every agent at it, so there is one audit log, one review queue and one
place to update policies:

```python
from sopguard.client import SOPGuardClient

sg = SOPGuardClient("https://sopguard.internal", api_key=os.environ["SOPGUARD_API_KEY"],
                    tenant="acme", retries=2, fail_mode="closed")
s = sg.session("ticket-123")
s.user(customer_message)

@s.tool
def issue_refund(order_id: str, amount: float): ...

out = s.reply(draft)
```

`fail_mode="closed"` (default) treats the step as escalated when the service can't be reached after retries, so
nothing irreversible happens unsupervised. `"open"` lets it through and logs a warning. Use open only for
steps that are safe to take unchecked.

## OpenAI-compatible proxy

```bash
SOPGUARD_UPSTREAM=https://api.groq.com/openai/v1 SOPGUARD_API_KEYS=... sopguard serve --db sopguard.db
```

Point the agent's `base_url` at `http://<host>:8080/v1`, send `x-sopguard-session: <conversation id>` and
`x-sopguard-key: <key>` (your provider key stays in `Authorization` and is forwarded). The response carries a
`sopguard` field and an `x-sopguard-action` header. Escalations open a review in the queue. Streaming is not
supported.

## HTTP session API

```
POST /v1/sessions/{id}/user           {"text": "..."}
POST /v1/sessions/{id}/check/tool     {"tool": "issue_refund", "args": {...}}      -> decision
POST /v1/sessions/{id}/tool_result    {"tool": ..., "args": {...}, "result": {...}}
POST /v1/sessions/{id}/check/message  {"text": "..."}                               -> decision
GET  /v1/sessions/{id}                 tracked state
GET  /v1/sessions/{id}/audit           decisions for this session
DELETE /v1/sessions/{id}               forget the session state (audit stays)
```

A decision has `action` (`allow`, `steer`, `block`, `escalate`), `allowed`, `violations` (rule id, SOP
citation, guidance) and `feedback`, a ready-to-send message for the agent. The full OpenAPI schema is at
`/docs` on a running service.
