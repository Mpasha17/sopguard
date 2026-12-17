"""Shadow-run a policy over recorded conversations: which steps *would* SOPGuard have stopped, and why?

Input is JSONL, one conversation per line, either a bare OpenAI-style message list or
``{"id": "...", "messages": [...]}``. Every assistant tool call and every assistant reply is checked in order;
tool results and customer messages update the tracked state. Nothing is executed or sent.
This is how you roll out a new SOP safely: replay last week's transcripts, read the report, then enforce.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sopguard.llm import LLM
from sopguard.policy.schema import Policy
from sopguard.runtime.decision import Decision
from sopguard.runtime.judge import Judge
from sopguard.runtime.supervisor import Supervisor


@dataclass
class ConversationReport:
    id: str
    decisions: list[Decision] = field(default_factory=list)

    @property
    def interventions(self) -> list[Decision]:
        return [d for d in self.decisions if not d.allowed]


@dataclass
class SimulationReport:
    conversations: list[ConversationReport]

    def summary(self) -> dict[str, Any]:
        actions: Counter[str] = Counter()
        rules: Counter[str] = Counter()
        for c in self.conversations:
            for d in c.decisions:
                actions[d.action.value] += 1
                rules.update(v.rule_id for v in d.violations)
        flagged = sum(1 for c in self.conversations if c.interventions)
        return {
            "conversations": len(self.conversations),
            "conversations_with_interventions": flagged,
            "steps_checked": sum(actions.values()),
            "actions": dict(actions),
            "rules": dict(rules.most_common()),
        }

    def render(self, show: int = 20) -> str:
        s = self.summary()
        lines = [
            f"{s['conversations']} conversations, {s['steps_checked']} agent steps checked, "
            f"{s['conversations_with_interventions']} conversations would have been stopped at least once",
            "actions: " + ", ".join(f"{k}={v}" for k, v in sorted(s["actions"].items())),
        ]
        if s["rules"]:
            lines.append("rules fired:")
            lines += [f"  {n:>5}  {r}" for r, n in s["rules"].items()]
        shown = 0
        for c in self.conversations:
            for d in c.interventions:
                if shown >= show:
                    break
                what = f"{d.tool}({json.dumps(d.args)[:80]})" if d.tool else f"reply {d.message!r:.80}"
                lines.append(f"[{c.id}] step {d.step_index}: {d.action.value} {what} <- {', '.join(d.citations())}")
                shown += 1
        return "\n".join(lines)


def _args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {"_raw": raw}
    except (json.JSONDecodeError, TypeError):
        return {"_raw": raw}


def simulate_conversation(sup: Supervisor, cid: str, messages: list[dict[str, Any]]) -> ConversationReport:
    s = sup.session(cid)
    rep = ConversationReport(cid)
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    for m in messages:
        role = m.get("role")
        content = m.get("content")
        text = content if isinstance(content, str) else json.dumps(content) if content else ""
        if role == "user":
            s.record_user_message(text)
        elif role == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function", {})
                name, args = fn.get("name", ""), _args(fn.get("arguments"))
                calls[tc.get("id", "")] = (name, args)
                rep.decisions.append(s.check_tool_call(name, args))
            if text:
                rep.decisions.append(s.check_message(text))
        elif role == "tool":
            name, args = calls.get(m.get("tool_call_id", ""), (m.get("name", ""), {}))
            try:
                result = json.loads(text)
            except (json.JSONDecodeError, TypeError):
                result = text
            if name:
                s.record_tool_result(name, args, result)
    sup.drop(cid)
    return rep


def load_conversations(path: str | Path) -> list[tuple[str, list[dict[str, Any]]]]:
    out = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        obj = json.loads(line)
        if isinstance(obj, list):
            out.append((f"line{n}", obj))
        else:
            out.append((str(obj.get("id") or f"line{n}"), list(obj.get("messages") or [])))
    return out


def simulate(policy: Policy, path: str | Path, judge_llm: LLM | None = None) -> SimulationReport:
    sup = Supervisor(policy, judge=Judge(judge_llm) if judge_llm else None, use_judge=judge_llm is not None)
    return SimulationReport([simulate_conversation(sup, cid, msgs) for cid, msgs in load_conversations(path)])
