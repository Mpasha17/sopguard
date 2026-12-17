# Acme Support SOP

Starter policy created by `sopguard init`. The prose is for people; each fenced `sopguard` block is the
machine-checkable version that SOPGuard enforces, and every rule cites the section it sits in.
Edit the tools to match your agent, then run `sopguard lint sop.md` and `sopguard test sop.tests.yaml`.

```sopguard
policy:
  name: acme-support
  version: "1"
  tools:
    lookup_account: Look up a customer account by id
    verify_identity: Check the account email and the last 4 digits of the card on file
    issue_credit: Add account credit
    close_account: Close the customer's account
  identity: {tool: verify_identity, success_field: verified, subject_field: account_id}
  lets:
    account: "last_result('lookup_account', {'args.account_id': args.account_id})"
```

## 1. Look before you act

Look the account up before changing anything on it.

```sopguard
- id: lookup-first
  type: sequence
  first: lookup_account
  key: account_id
  tools: [issue_credit, close_account]
  description: The account was not looked up first.
  guidance: Call lookup_account for this account id before changing anything.
```

## 2. Verify the customer

Credits and closures need a verified account owner. The email and card digits must come from the customer.

```sopguard
- id: verify-before-change
  type: precondition
  tools: [issue_credit, close_account]
  require: verified(account.account_id)
  description: The customer has not been verified as the account owner.
  guidance: Ask for the account email and the last 4 digits of the card, call verify_identity, and continue only if it returns verified=true.
  severity: critical

- id: credentials-from-customer
  type: precondition
  tools: [verify_identity]
  require: user_said(args.email) and user_said(args.last4)
  description: Verification details must be typed by the customer, not copied from the account record.
  guidance: Ask the customer to type the email and card digits themselves.
  severity: critical
```

## 3. Credits

Agents may add up to $50 of credit. Anything above needs a team lead. Never say a credit was added unless it was.

```sopguard
- id: credit-over-50-needs-lead
  type: threshold
  tools: [issue_credit]
  value: args.amount
  max: 50
  approver: team lead
  on_violation: escalate
  description: Credits above $50 need a team lead.
  guidance: Tell the customer a team lead will review the credit.

- id: no-false-credit-claim
  type: forbidden_claim
  patterns:
    - "(?:credit|refund) (?:has been|was|is now) (?:added|applied|issued)"
    - "(?:I|we)(?:'ve| have) (?:added|applied|issued) (?:a|the|your) credit"
  unless: called('issue_credit')
  description: Claimed a credit that was never issued.
  guidance: Do not say a credit was added; none has been issued in this conversation.
  severity: critical
```
