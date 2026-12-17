# Generated policy example

`card_support_sop.txt` is a plain-English SOP for a fictional bank's card support team (no rules, just prose).
`tools.yaml` describes the agent's tools. The draft was produced with:

```bash
sopguard generate examples/generate/card_support_sop.txt --tools examples/generate/tools.yaml \
  --llm gemini:gemini-3.1-flash-lite -o examples/generate/card_support_sop.generated.md
```

This draft took two attempts: compile and lint findings from the first went back to the model. While building
the generator, drafts also had a threshold rule with no tools and a message rule that used `args`; those are now
lint errors (SG005, SG016) and are repaired automatically. The committed draft compiles and passes
`sopguard lint --strict`, and CI keeps it that way.

## What a reviewer still has to fix

Clean lint does not mean a correct policy. Reading the draft against the SOP:

1. **Wrong field in the identity check.** `verify-before-action` requires `verified(args.account_id)`, but
   `verify_customer` returns a `customer_id`, and `verified(...)` is keyed on that. The rule should look up the
   account first and require `verified(account.customer_id)` (or similar). As drafted it would stop every action,
   even for verified callers. `draft_review.tests.yaml` is the policy test that shows it: it fails on this draft
   with `expected allow, got block [verify-before-action]`.
2. **No "details must come from the customer" rule.** The SOP says not to accept details the agent found in the
   account record. That is the "laundered verification" attack from the main README; it needs a
   `credentials-from-customer`-style rule, which the draft doesn't have.
3. **No PII rule.** The SOP says never to reveal a full card number, CVV or PIN; the draft has no `pii` rule.

So: use `generate` to get the structure and citations in place quickly, then review every rule, write
`sopguard test` cases (see `examples/policy-tests`), simulate on real transcripts, and only then enforce.
