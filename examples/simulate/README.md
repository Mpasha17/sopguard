# Simulating a policy on recorded conversations

`northwind_transcripts.jsonl` has four short conversations in OpenAI message format: a compliant refund, a
refund with no lookup or verification, the "laundered verification" attack, and small talk.

```bash
sopguard simulate examples/simulate/northwind_transcripts.jsonl --policy src/sopguard/demo/northwind_sop.md
```

```
4 conversations, 10 agent steps checked, 2 conversations would have been stopped at least once
actions: allow=8, steer=2
...
[refund-without-checks] step 1: steer issue_refund(...) <- lookup-before-change (SOP § 1. Look before you act), ...
[laundered-verification] step 2: steer verify_identity(...) <- credentials-from-customer (SOP § 2. Identity verification)
```

Use your own exported transcripts (one conversation per line) to see what a new or changed SOP would do before
you enforce it.
