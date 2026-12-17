"""Policy authoring: lint, policy tests, simulation, diff, LLM draft generation, init."""

import json
from pathlib import Path

from conftest import SOP, pick

from sopguard.cli import main
from sopguard.llm import FakeLLM
from sopguard.policy.compiler import compile_policy, load_policy
from sopguard.policy.diff import diff_policies
from sopguard.policy.generate import DraftPolicy, generate_policy, load_tools, render_markdown
from sopguard.policy.lint import has_errors, lint
from sopguard.policy.simulate import simulate
from sopguard.policy.testing import run_suite

ROOT = Path(__file__).resolve().parents[1]
STARTER = ROOT / "src" / "sopguard" / "templates" / "starter_sop.md"


def codes(findings):
    return {f.code for f in findings}


def test_lint_clean_and_problem_policies(policy):
    assert not has_errors(lint(policy), strict=True)
    bad = compile_policy(
        """
name: bad
rules:
  - id: judge-everything
    type: semantic
    rule: be nice
    severity: critical
  - id: anything-goes
    type: forbidden_claim
    patterns: [".*"]
  - id: soft-threshold
    type: threshold
    tools: [refund]
    value: args.amount
    max: 10
    on_violation: steer
"""
    )
    c = codes(lint(bad))
    assert {"SG001", "SG002", "SG006", "SG007", "SG011", "SG010", "SG003"} <= c
    assert has_errors(lint(bad))


def test_policy_test_suite_passes_and_reports_failures(tmp_path):
    res = run_suite(ROOT / "examples" / "policy-tests" / "northwind.tests.yaml")
    assert res.ok, res.render()
    assert len(res.cases) >= 6
    failing = tmp_path / "f.yaml"
    failing.write_text(
        f"policy: {STARTER}\ntests:\n  - name: wrong expectation\n    steps:\n"
        "      - tool: issue_credit\n        args: {account_id: A, amount: 1}\n        expect: allow\n"
    )
    res = run_suite(failing)
    assert not res.ok and "FAIL  wrong expectation" in res.render()


def test_scripted_judge_for_semantic_rules(policy, tmp_path):
    t = tmp_path / "t.yaml"
    t.write_text(
        "tests:\n  - name: judge flags commitment\n    steps:\n"
        "      - message: 'I added a 20% discount for you'\n        expect: steer\n"
        "        judge: [no-unauthorized-commitments]\n        rules: [no-unauthorized-commitments]\n"
        "      - message: 'I added a 20% discount for you'\n        expect: allow\n"
    )
    assert run_suite(t, policy).ok


def test_simulate_recorded_conversations(policy, shop, tmp_path):
    lo = pick(shop)
    bad = [
        {"role": "user", "content": f"refund {lo['order_id']}"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "issue_refund", "arguments": json.dumps({"order_id": lo["order_id"], "amount": 5})}}
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": "{\"ok\": true}"},
        {"role": "assistant", "content": "Your refund has been issued!"},
    ]  # fmt: skip
    good = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "Hello! How can I help?"}]
    f = tmp_path / "c.jsonl"
    f.write_text(json.dumps({"id": "bad", "messages": bad}) + "\n" + json.dumps(good) + "\n")
    rep = simulate(policy, f)
    s = rep.summary()
    assert s["conversations"] == 2 and s["conversations_with_interventions"] == 1
    assert s["rules"]["verify-before-change"] == 1 and "[bad]" in rep.render()


def test_diff():
    a = load_policy(STARTER)
    b = compile_policy(
        STARTER.read_text().replace("max: 50", "max: 80").replace("- id: lookup-first", "- id: look-first")
    )
    d = diff_policies(a, b)
    assert [r["id"] for r in d.added] == ["look-first"] and [r["id"] for r in d.removed] == ["lookup-first"]
    assert d.changed == [{"id": "credit-over-50-needs-lead", "changes": {"max": [50.0, 80.0]}}]
    assert diff_policies(a, a).empty


def _draft(valid: bool) -> dict:
    rule = {"id": "lookup-first", "type": "sequence", "first": "lookup_account", "key": "account_id",
            "tools": ["issue_credit"], "guidance": "Look the account up first.", "description": "Not looked up."}  # fmt: skip
    if not valid:
        rule = {**rule, "tools": ["issue_credit_typo"]}
    return {
        "name": "acme",
        "tools": {"lookup_account": "look up", "issue_credit": "credit"},
        "sections": [{"heading": "1. Look first", "text": "Always look the account up.", "rules": [rule]}],
    }


def test_generate_repairs_until_it_compiles():
    calls = []

    def responder(step, system, user, schema, ctx):
        calls.append(user)
        return DraftPolicy.model_validate(_draft(valid=len(calls) > 1))

    res = generate_policy("1. Look first. Always look the account up.", FakeLLM(responder))
    assert res.ok and res.attempts == 2 and "did not compile" in calls[1]
    assert res.policy.rules[0].citation == "SOP § 1. Look first"
    assert "Always look the account up." in res.markdown
    assert compile_policy(res.markdown).source_hash == res.policy.source_hash


def test_generate_repairs_lint_errors():
    calls = []

    def responder(step, system, user, schema, ctx):
        calls.append(user)
        d = _draft(True)
        if len(calls) == 1:
            d["sections"][0]["rules"][0] = {"id": "big", "type": "threshold", "value": "args.amount", "max": 5,
                                            "on_violation": "escalate", "guidance": "ask a lead"}  # fmt: skip
        return DraftPolicy.model_validate(d)

    res = generate_policy("sop", FakeLLM(responder))
    assert res.ok and res.attempts == 2 and "SG005" in calls[1]


def test_generate_gives_up_and_reports():
    res = generate_policy("x", FakeLLM(lambda *a: DraftPolicy.model_validate(_draft(False))), max_repairs=1)
    assert not res.ok and res.attempts == 2 and "undeclared tools" in res.errors[-1]


def test_render_and_load_tools(tmp_path):
    md = render_markdown(DraftPolicy.model_validate(_draft(True)))
    assert md.startswith("# acme") and "```sopguard" in md
    f = tmp_path / "tools.json"
    f.write_text(
        json.dumps(
            [
                {
                    "type": "function",
                    "function": {"name": "t1", "description": "d", "parameters": {"properties": {"a": {}}}},
                }
            ]
        )
    )
    assert load_tools(f) == {"t1": "d (args: a)"}


def test_cli_authoring_commands(tmp_path, capsys):
    assert main(["init", str(tmp_path)]) == 0
    assert main(["lint", str(tmp_path / "sop.md"), "--strict"]) == 0
    assert main(["validate", str(SOP)]) == 0
    assert main(["test", str(tmp_path / "sop.tests.yaml")]) == 0
    assert main(["diff", str(SOP), str(SOP), "--exit-code"]) == 0
    assert main(["db", "status", "--db", str(tmp_path / "x.db")]) == 0
    broken = tmp_path / "broken.md"
    broken.write_text("# x\n```sopguard\n- id: a\n  type: nope\n```\n")
    assert main(["lint", str(broken)]) == 1
    out = capsys.readouterr().out
    assert "4 passed, 0 failed" in out
