# Writing and testing policies

An SOP stays a Markdown document people read. Under each section you add a fenced `sopguard` block with the
rules that section implies; each rule cites its section. `sopguard init` gives you a working starter
(`sop.md` with five rules and `sop.tests.yaml` with four passing tests).

The workflow:

```
generate (optional) -> lint -> test -> simulate on real transcripts -> diff -> shadow mode -> enforce
```

## `sopguard lint` / `sopguard validate`

`validate` compiles the SOP (tool names, expression syntax, names in expressions). `lint` also looks for rules
that compile but are probably wrong, slow or hard to audit. It exits 1 on errors; `--strict` also fails on
warnings, which is what CI should use.

| Code | Level | Finding |
|---|---|---|
| SG001 | warning | No `tools` catalogue, so tool names in rules aren't checked for typos |
| SG002 | warning | Rule isn't under a Markdown heading, so decisions cite only "SOP" |
| SG003 | warning | Steer rule without `guidance`: the agent is told what is wrong but not what to do |
| SG004 | info | No `description` |
| SG005 | error | Tool-call rule lists no `tools`, so it never runs |
| SG006 | warning | Semantic rule without `triggers`: the LLM judge runs on every step |
| SG007 | warning | Critical semantic rule fails open: a judge outage lets the step through |
| SG008 | info | Semantic rule without `violation_examples` |
| SG009 | error | Trigger isn't a valid regex |
| SG010 | warning | Threshold rule that doesn't escalate, so nothing is parked for approval |
| SG011 | error | Pattern matches (almost) everything |
| SG012 | error | `require` expression doesn't parse |
| SG013 | info | Declared tool no rule covers (fine for read-only tools) |
| SG014 | error | Rules use `verified(...)` but the identity tool isn't declared |
| SG015 | warning | `judge_timeout_ms` above 15 s |
| SG016 | error | Message rule uses `args`, which replies don't have |

`--json` prints machine-readable findings; `-v` shows info-level ones.

## `sopguard test`: policy tests as code

A test is a short scripted conversation plus the decisions you expect. Nothing calls an LLM unless you pass
`--judge-llm`; for semantic rules, list the rule ids the judge should flag on a step with `judge: [rule-id]`.

```yaml
policy: sop.md            # relative to this file, or pass --policy
tests:
  - name: big credit escalates until a lead approves
    steps:
      - user: "Add $80 credit to A-1. Email sam@example.com, card ending 4242"
      - tool: lookup_account
        args: {account_id: A-1}
        result: {account_id: A-1, email: sam@example.com, last4: "4242"}
      - tool: verify_identity
        args: {account_id: A-1, email: sam@example.com, last4: "4242"}
        result: {verified: true, account_id: A-1}
      - tool: issue_credit
        args: {account_id: A-1, amount: 80}
        expect: escalate
        rules: [credit-over-50-needs-lead]
      - approve: credit-over-50-needs-lead
      - tool: issue_credit
        args: {account_id: A-1, amount: 80}
        expect: allow
      - message: "Done, the $80 credit is on your account."
        expect: allow
```

Steps: `user`, `tool` (checked; add `result` to record what it returned if allowed), `tool_result` (recorded
without a check, for tools that ran earlier), `approve`, and `message`. `expect` is `allow`, `steer`, `block`,
`escalate` or `stopped` (anything but allow). `rules` must all be among the violations. `-k text` runs matching
tests only. See [examples/policy-tests/northwind.tests.yaml](../examples/policy-tests/northwind.tests.yaml) for
nine tests covering the demo SOP, including the "laundered verification" attack.

## `sopguard simulate`: replay recorded conversations

```bash
sopguard simulate examples/simulate/northwind_transcripts.jsonl --policy src/sopguard/demo/northwind_sop.md
```

Input is JSONL, one conversation per line: an OpenAI-style message list, or `{"id": ..., "messages": [...]}`.
Every assistant tool call and reply is checked in order; customer messages and tool results update the state.
Nothing is executed. The report lists how many conversations would have been stopped, which rules fired, and
each intervention with its citation. `--fail-on-intervention` makes it a CI gate, `--json` makes it a feed.
Since the conversations really happened, recorded tool results are kept even after a step "would have been"
stopped, so later steps are judged on what actually happened.

## `sopguard diff`

```bash
sopguard diff old_sop.md new_sop.md        # added, removed and changed rules, field by field
sopguard diff --exit-code a.md b.md        # exit 1 if they differ (CI)
```

The running service keeps every version too: `GET /v1/policy/diff?base=<hash>` and the "Policy versions" tab.

## `sopguard generate`: draft rules from a plain SOP

```bash
pip install "sopguard[pdf]"     # for PDF input
sopguard generate refund_sop.pdf --tools tools.yaml --llm gemini -o support_sop.md
```

The model gets the SOP, your tool catalogue (`{name: description}` YAML or OpenAI tools JSON) and a reference of
rule types. Its draft is compiled and linted; compiler errors and lint errors go back to the model for repair
(`--max-repairs`, default 2). The output keeps the SOP's own text with a `sopguard` block under each section.

**A draft is a starting point, not a policy.** Read every rule, check the field names against what your tools
really return, and write `sopguard test` cases before enforcing it. The example in
[examples/generate](../examples/generate/README.md) shows what a reviewer still had to catch.

## Rolling out a change

1. Edit the SOP, run `sopguard lint --strict` and `sopguard test` (CI does this on every PR).
2. `sopguard simulate` last week's transcripts with the new policy, and `sopguard diff` against the old one.
3. Deploy, then `POST /v1/policy/reload` (it refuses a policy that doesn't compile). For a big change, run a
   second instance with `SOPGUARD_MODE=shadow` first.
4. If something is wrong, `POST /v1/policy/activate {"hash": "<previous>"}` rolls back.
