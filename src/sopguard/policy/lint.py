"""Policy linter: things that compile but are probably wrong, slow or hard to audit.

sopguard lint support_sop.md          # exit 1 on errors, 0 otherwise (add --strict to fail on warnings)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from sopguard.policy import expr
from sopguard.policy.schema import (
    ConditionRule,
    ForbiddenClaimRule,
    Policy,
    SemanticRule,
    SequenceRule,
    ThresholdRule,
)
from sopguard.runtime.decision import Action

Level = Literal["error", "warning", "info"]


@dataclass
class Finding:
    level: Level
    code: str
    message: str
    rule_id: str = ""

    def __str__(self) -> str:
        where = f" [{self.rule_id}]" if self.rule_id else ""
        return f"{self.level.upper():<7} {self.code}{where}: {self.message}"


def lint(policy: Policy) -> list[Finding]:
    out: list[Finding] = []
    add = out.append
    if not policy.tools:
        add(
            Finding(
                "warning", "SG001", "no `tools` catalogue declared, so tool names in rules are not checked for typos"
            )
        )
    guarded: set[str] = set()
    uses_verified = False
    for r in policy.rules:
        guarded.update(r.tools)
        if isinstance(r, SequenceRule):
            guarded.add(r.first)
        exprs = " ".join(r.expressions())
        uses_verified |= "verified(" in exprs
        if r.citation in ("", "SOP"):
            add(Finding("warning", "SG002", "rule is not under a Markdown heading, so decisions cite only 'SOP'", r.id))
        if r.on_violation == Action.STEER and not r.guidance:
            add(
                Finding(
                    "warning",
                    "SG003",
                    "steer rule has no `guidance`; the agent is told what is wrong but not what to do instead",
                    r.id,
                )
            )
        if not r.description and not isinstance(r, SemanticRule):
            add(Finding("info", "SG004", "no `description`; violation messages fall back to the raw expression", r.id))
        if r.target == "tool_call" and not r.tools and not isinstance(r, SemanticRule):
            add(Finding("error", "SG005", "tool-call rule lists no `tools`, so it never runs", r.id))
        if isinstance(r, SemanticRule):
            if not r.triggers:
                add(
                    Finding(
                        "warning",
                        "SG006",
                        "semantic rule has no `triggers`, so the LLM judge runs on every step (cost and latency)",
                        r.id,
                    )
                )
            if r.severity == "critical" and r.fail_mode == "open":
                add(
                    Finding(
                        "warning",
                        "SG007",
                        "critical semantic rule fails open: a judge timeout or outage lets the step through",
                        r.id,
                    )
                )
            if not r.violation_examples:
                add(Finding("info", "SG008", "semantic rule has no `violation_examples` to calibrate the judge", r.id))
            for t in r.triggers:
                try:
                    re.compile(t)
                except re.error as e:
                    add(Finding("error", "SG009", f"trigger {t!r} is not a valid regex: {e}", r.id))
        if r.target == "message":
            for ex in r.expressions():
                if "args" in expr.names(ex):
                    add(
                        Finding(
                            "error",
                            "SG016",
                            f"message rule uses `args` in {ex!r}, but replies have no tool arguments "
                            "(use lets/last_result or called(...) instead)",
                            r.id,
                        )
                    )
                    break
        if isinstance(r, ThresholdRule) and r.on_violation != Action.ESCALATE:
            add(
                Finding(
                    "warning",
                    "SG010",
                    f"threshold rule uses on_violation={r.on_violation.value}; only `escalate` parks the action "
                    "for a human approval",
                    r.id,
                )
            )
        if isinstance(r, ForbiddenClaimRule):
            for p in r.patterns:
                if re.search(p, "", re.I) or re.fullmatch(r"\.\*|\.\+|\\w\+", p):
                    add(Finding("error", "SG011", f"pattern {p!r} matches (almost) everything", r.id))
        if isinstance(r, ConditionRule):
            try:
                expr.parse(r.require)
            except expr.ExprError as e:  # pragma: no cover - the compiler already rejects this
                add(Finding("error", "SG012", str(e), r.id))
    if policy.tools:
        for t in sorted(set(policy.tools) - guarded - {policy.identity.tool}):
            add(Finding("info", "SG013", f"tool {t!r} is declared but no rule covers it (fine for read-only tools)"))
        if uses_verified and policy.identity.tool not in policy.tools:
            add(
                Finding(
                    "error",
                    "SG014",
                    f"rules use verified(...) but the identity tool {policy.identity.tool!r} is not declared, "
                    "so nobody can ever be verified",
                )
            )
    if policy.budgets.judge_timeout_ms > 15_000:
        add(Finding("warning", "SG015", "judge_timeout_ms above 15 s makes customers wait on every judged step"))
    return out


def has_errors(findings: list[Finding], strict: bool = False) -> bool:
    return any(f.level == "error" or (strict and f.level == "warning") for f in findings)
