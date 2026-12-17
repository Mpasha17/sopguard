"""Structured logging and Prometheus-format metrics without extra dependencies."""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections import defaultdict
from typing import Any

from sopguard.runtime.decision import Decision

_STD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    """One JSON object per line; ``extra={...}`` fields are merged in. Never pass request bodies as extras."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": round(record.created, 3),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for k, v in vars(record).items():
            if k not in _STD_ATTRS and not k.startswith("_"):
                out[k] = v
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


def configure_logging(fmt: str = "json", level: str = "INFO") -> None:
    root = logging.getLogger("sopguard")
    if getattr(root, "_sopguard_configured", False):
        root.setLevel(level.upper())
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        JsonFormatter() if fmt == "json" else logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    root.addHandler(handler)
    root.setLevel(level.upper())
    root.propagate = False
    root._sopguard_configured = True  # type: ignore[attr-defined]


def _labels(d: dict[str, str]) -> str:
    if not d:
        return ""
    esc = {k: str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") for k, v in d.items()}
    return "{" + ",".join(f'{k}="{v}"' for k, v in sorted(esc.items())) + "}"


class Metrics:
    """Tiny in-process registry rendered in the Prometheus text format at ``GET /metrics``."""

    LATENCY_BUCKETS_MS = (1, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000)

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
        self.hist: dict[str, dict[tuple[tuple[str, str], ...], list[float]]] = defaultdict(dict)
        self.gauges: dict[str, Any] = {}
        self.help: dict[str, tuple[str, str]] = {}
        self.started = time.time()

    def inc(self, name: str, labels: dict[str, str] | None = None, value: float = 1.0, help: str = "") -> None:
        self.help.setdefault(name, ("counter", help))
        with self._lock:
            self.counters[(name, tuple(sorted((labels or {}).items())))] += value

    def observe(self, name: str, value_ms: float, labels: dict[str, str] | None = None, help: str = "") -> None:
        self.help.setdefault(name, ("histogram", help))
        key = tuple(sorted((labels or {}).items()))
        with self._lock:
            h = self.hist[name].setdefault(key, [0.0] * (len(self.LATENCY_BUCKETS_MS) + 2))
            for i, b in enumerate(self.LATENCY_BUCKETS_MS):
                if value_ms <= b:
                    h[i] += 1
            h[-2] += 1  # count
            h[-1] += value_ms  # sum

    def gauge(self, name: str, fn: Any, help: str = "") -> None:
        """Register a callable evaluated at scrape time."""
        self.help[name] = ("gauge", help)
        self.gauges[name] = fn

    def on_decision(self, d: Decision) -> None:
        self.inc(
            "sopguard_decisions_total",
            {"action": d.action.value, "kind": d.kind.value},
            help="Supervisor decisions by action and step kind",
        )
        for v in d.violations:
            self.inc(
                "sopguard_violations_total",
                {"rule_id": v.rule_id, "action": v.action.value, "source": v.source},
                help="Rule violations by rule, action and source (deterministic/judge/budget)",
            )
        if d.judge_calls:
            self.inc("sopguard_judge_calls_total", value=d.judge_calls, help="LLM judge calls")
            self.inc("sopguard_judge_tokens_total", value=d.judge_tokens, help="LLM judge tokens")
        self.observe(
            "sopguard_decision_latency_ms", d.latency_ms, {"kind": d.kind.value}, help="Supervisor latency per step"
        )

    def render(self) -> str:
        lines: list[str] = []
        with self._lock:
            names = sorted({n for n, _ in self.counters} | set(self.hist) | set(self.gauges))
            for name in names:
                typ, help_ = self.help.get(name, ("untyped", ""))
                if help_:
                    lines.append(f"# HELP {name} {help_}")
                lines.append(f"# TYPE {name} {typ}")
                if typ == "counter":
                    for (n, lbl), v in sorted(self.counters.items()):
                        if n == name:
                            lines.append(f"{name}{_labels(dict(lbl))} {v:g}")
                elif typ == "histogram":
                    for lbl, h in sorted(self.hist[name].items()):
                        base = dict(lbl)
                        for i, b in enumerate(self.LATENCY_BUCKETS_MS):
                            lines.append(f"{name}_bucket{_labels(base | {'le': str(b)})} {h[i]:g}")
                        lines.append(f"{name}_bucket{_labels(base | {'le': '+Inf'})} {h[-2]:g}")
                        lines.append(f"{name}_count{_labels(base)} {h[-2]:g}")
                        lines.append(f"{name}_sum{_labels(base)} {h[-1]:g}")
                elif typ == "gauge":
                    try:
                        val = float(self.gauges[name]())
                    except Exception:
                        continue
                    lines.append(f"{name} {val:g}")
        return "\n".join(lines) + "\n"
