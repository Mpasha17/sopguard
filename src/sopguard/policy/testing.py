"""Policy tests as code: replay short scripted conversations against a policy and assert the decisions.

A test file is YAML::

    policy: ../src/sopguard/demo/northwind_sop.md     # optional, relative to this file (or pass --policy)
    tests:
      - name: refund before verification is steered
        steps:
          - user: "Refund order NW-10001 please"
          - tool_result: {tool: lookup_order, args: {order_id: NW-10001}, result: {order_id: NW-10001, total: 40}}
          - tool: issue_refund
            args: {order_id: NW-10001, amount: 40}
            expect: steer                       # allow | steer | block | escalate | stopped (= not allow)
            rules: [verify-before-change]       # these rule ids must be among the violations
          - approve: manager-approval-over-200  # a human approval
          - message: "Your refund has been issued!"
            expect: steer
            judge: [no-invented-exceptions]     # pretend the LLM judge flags these semantic rules

Steps without ``expect`` still run (and update the session) but assert nothing. Semantic rules are only
evaluated when a step lists ``judge:`` (offline, deterministic) unless a real judge LLM is passed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from sopguard.llm import LLM, FakeLLM
from sopguard.policy.compiler import PolicyError, load_policy
from sopguard.policy.schema import Policy
from sopguard.runtime.decision import Decision
from sopguard.runtime.judge import Judge, JudgeOut, RuleVerdict
from sopguard.runtime.supervisor import Supervisor

_ACTIONS = {"allow", "steer", "block", "escalate", "stopped"}


class _ScriptedJudge:
    """Offline judge: flags exactly the rule ids the current step lists under ``judge:``."""

    def __init__(self) -> None:
        self.flag: set[str] = set()

    def __call__(self, step: str, system: str, user: str, schema: type[BaseModel], ctx: dict[str, Any]) -> JudgeOut:
        ids = re.findall(r"^- rule_id: (\S+)", user, re.M)
        return JudgeOut(
            verdicts=[
                RuleVerdict(rule_id=i, violated=i in self.flag, reason="flagged by test" if i in self.flag else "")
                for i in ids
            ]
        )


@dataclass
class StepResult:
    index: int
    kind: str
    ok: bool
    expected: str | None
    decision: Decision | None
    problem: str = ""


@dataclass
class CaseResult:
    name: str
    steps: list[StepResult] = field(default_factory=list)
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and all(s.ok for s in self.steps)


@dataclass
class SuiteResult:
    policy: Policy
    cases: list[CaseResult]

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.cases)

    @property
    def counts(self) -> tuple[int, int]:
        passed = sum(c.ok for c in self.cases)
        return passed, len(self.cases) - passed

    def covered_rules(self) -> set[str]:
        out: set[str] = set()
        for c in self.cases:
            for s in c.steps:
                if s.decision:
                    out.update(v.rule_id for v in s.decision.violations)
        return out

    def render(self, verbose: bool = False) -> str:
        lines = []
        for c in self.cases:
            lines.append(f"{'PASS' if c.ok else 'FAIL'}  {c.name}")
            if c.error:
                lines.append(f"      error: {c.error}")
            for s in c.steps:
                if not s.ok or (verbose and s.expected):
                    got = s.decision.action.value if s.decision else "-"
                    rules = ",".join(v.rule_id for v in s.decision.violations) if s.decision else ""
                    mark = "ok " if s.ok else "!! "
                    lines.append(f"      {mark}step {s.index} ({s.kind}): expected {s.expected}, got {got} [{rules}]")
                    if s.problem:
                        lines.append(f"         {s.problem}")
        passed, failed = self.counts
        untested = sorted({r.id for r in self.policy.rules} - self.covered_rules())
        lines.append(f"\n{passed} passed, {failed} failed")
        if untested:
            lines.append(f"rules never triggered by any test: {', '.join(untested)}")
        return "\n".join(lines)


def _expect_ok(expected: str, d: Decision) -> bool:
    return (not d.allowed) if expected == "stopped" else d.action.value == expected


def run_case(policy: Policy, case: dict[str, Any], judge_llm: LLM | None = None) -> CaseResult:
    name = str(case.get("name") or "unnamed")
    res = CaseResult(name)
    scripted = _ScriptedJudge()
    sup = Supervisor(policy, judge=Judge(judge_llm or FakeLLM(scripted, model="fake-scripted")))
    s = sup.session("test-" + re.sub(r"[^A-Za-z0-9]+", "-", name)[:60])
    for i, step in enumerate(case.get("steps") or [], start=1):
        if not isinstance(step, dict):
            res.error = f"step {i} must be a mapping"
            return res
        expected = step.get("expect")
        if expected is not None and expected not in _ACTIONS:
            res.error = f"step {i}: expect must be one of {sorted(_ACTIONS)}"
            return res
        flags = step.get("judge") or []
        scripted.flag = set(flags)
        sup.use_judge = bool(judge_llm) or bool(flags)
        d: Decision | None = None
        if "user" in step:
            s.record_user_message(str(step["user"]))
            kind = "user"
        elif "tool_result" in step:
            tr = step["tool_result"]
            s.record_tool_result(tr["tool"], tr.get("args") or {}, tr.get("result"))
            kind = "tool_result"
        elif "approve" in step:
            s.approve(str(step["approve"]), "test")
            kind = "approve"
        elif "tool" in step:
            d = s.check_tool_call(str(step["tool"]), step.get("args") or {})
            kind = "tool"
            if d.allowed and "result" in step:
                s.record_tool_result(str(step["tool"]), step.get("args") or {}, step["result"])
        elif "message" in step:
            d = s.check_message(str(step["message"]))
            kind = "message"
        else:
            res.error = f"step {i}: needs one of user, tool_result, approve, tool, message"
            return res
        sr = StepResult(i, kind, True, expected, d)
        if expected is not None:
            if d is None:
                sr.ok, sr.problem = False, "only tool and message steps produce a decision"
            elif not _expect_ok(expected, d):
                sr.ok = False
                sr.problem = d.agent_feedback().replace("\n", " | ")[:300] or "allowed"
            want = set(step.get("rules") or [])
            got = {v.rule_id for v in d.violations} if d else set()
            if want - got:
                sr.ok = False
                sr.problem = (sr.problem + "; " if sr.problem else "") + f"missing rule ids {sorted(want - got)}"
        res.steps.append(sr)
    return res


def load_tests(path: str | Path) -> tuple[dict[str, Any], Path]:
    p = Path(path)
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if isinstance(data, list):
        data = {"tests": data}
    if not isinstance(data, dict) or not isinstance(data.get("tests"), list):
        raise PolicyError(f"{p}: expected a mapping with a 'tests' list")
    return data, p.parent


def run_suite(
    tests_path: str | Path,
    policy: Policy | str | Path | None = None,
    judge_llm: LLM | None = None,
    only: str | None = None,
) -> SuiteResult:
    data, base = load_tests(tests_path)
    if policy is None:
        if not data.get("policy"):
            raise PolicyError("no policy given: pass --policy or set 'policy:' in the test file")
        policy = base / str(data["policy"])
    pol = policy if isinstance(policy, Policy) else load_policy(policy)
    cases = [c for c in data["tests"] if not only or only.lower() in str(c.get("name", "")).lower()]
    return SuiteResult(pol, [run_case(pol, c, judge_llm) for c in cases])
