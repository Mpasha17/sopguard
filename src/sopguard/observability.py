"""Observability hooks: OpenTelemetry spans and plain callbacks for every supervisor decision.

    from sopguard.observability import otel_listener
    guard.supervisor.add_listener(otel_listener())     # or SOPGUARD_OTEL=1 for the HTTP service

Each decision becomes a span ``sopguard.decision`` (start/end match the check's latency) with attributes
``sopguard.action``, ``sopguard.kind``, ``sopguard.tool``, ``sopguard.rule_ids``, ``sopguard.session_id`` and
judge usage. Message text and tool arguments are never attached. Configure exporters the usual way
(``opentelemetry-instrument`` or the OTEL_* environment variables); requires ``pip install 'sopguard[otel]'``.

Any callable ``fn(decision)`` works as a listener too, e.g. to forward interventions to Langfuse, Datadog or a
queue: ``guard.supervisor.add_listener(lambda d: d.allowed or my_queue.put(d.model_dump()))``.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from sopguard.runtime.decision import Decision


def otel_listener(tracer_name: str = "sopguard", tenant: str | None = None) -> Callable[[Decision], None]:
    try:
        from opentelemetry import trace
        from opentelemetry.trace import Status, StatusCode
    except ImportError as e:  # pragma: no cover - optional dependency
        raise RuntimeError("OpenTelemetry is not installed: pip install 'sopguard[otel]'") from e
    tracer = trace.get_tracer(tracer_name)

    def listener(d: Decision) -> None:
        end_ns = time.time_ns()
        start_ns = end_ns - int(d.latency_ms * 1e6)
        span = tracer.start_span("sopguard.decision", start_time=start_ns)
        attrs: dict[str, str | int | float | bool] = {
            "sopguard.action": d.action.value,
            "sopguard.kind": d.kind.value,
            "sopguard.session_id": d.session_id,
            "sopguard.decision_id": d.id,
            "sopguard.step_index": d.step_index,
            "sopguard.allowed": d.allowed,
            "sopguard.latency_ms": round(d.latency_ms, 3),
            "sopguard.judge_calls": d.judge_calls,
            "sopguard.judge_tokens": d.judge_tokens,
        }
        if d.tool:
            attrs["sopguard.tool"] = d.tool
        if d.violations:
            attrs["sopguard.rule_ids"] = ",".join(v.rule_id for v in d.violations)
            attrs["sopguard.citations"] = "; ".join(d.citations())
        if tenant:
            attrs["sopguard.tenant"] = tenant
        span.set_attributes(attrs)
        if not d.allowed:
            span.set_status(Status(StatusCode.ERROR, f"{d.action.value} by policy"))
        span.end(end_time=end_ns)

    return listener
