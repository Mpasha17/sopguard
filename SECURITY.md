# Security policy

## Reporting a vulnerability

Please report security problems privately through GitHub's "Report a vulnerability" (Security tab, private
vulnerability reporting) rather than a public issue. Include the version, a description and, if you can, a
reproduction. You should get a first answer within a week.

Policy bypasses count as security issues too: a way to get a tool call or message past a rule that should have
stopped it (for example a crafted expression, argument or message that evaluates as allowed).

## Supported versions

The latest release and `main`.

## Deployment checklist

* Set `SOPGUARD_API_KEYS` (16+ random characters each) and `SOPGUARD_REQUIRE_AUTH=1`. Without keys, the API,
  including approvals, is open to anyone who can reach it.
* Use separate `SOPGUARD_REVIEWER_KEYS` for the people who approve escalations and change policies.
* Keep `SOPGUARD_REDACT_PII=1` (default) unless you have a reason to store raw card numbers, emails and phones.
* Serve it behind TLS (a reverse proxy or your platform's load balancer).
* Treat the SQLite file as sensitive: it holds conversation state and the audit trail. Set a retention period
  (`sopguard db purge --days N`).
* SOPGuard supervises the steps that pass through it. Make sure the agent can't reach the same tools another way.

See [docs/OPERATIONS.md](docs/OPERATIONS.md) and the threat model in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
