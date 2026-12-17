# Contributing

Thanks for helping. Bug reports, policy examples for new domains and integrations are all welcome.

## Setup

```bash
git clone https://github.com/Mpasha17/sopguard && cd sopguard
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev,demo]"
pre-commit install            # optional: ruff + SOP lint/tests on commit
```

No API keys are needed for any test.

## Before you open a PR

```bash
ruff check . && ruff format --check .
mypy
pytest -q
sopguard lint --strict src/sopguard/demo/northwind_sop.md
sopguard test examples/policy-tests/northwind.tests.yaml
python -m evals.run --llm fake --out /tmp/eval_fake --fresh && python -m evals.gate /tmp/eval_fake --max-violation 0 --min-legit-success 0.95
```

CI runs the same on Python 3.11 to 3.13, plus a wheel install test and a Docker smoke test.

## Guidelines

* **Fail closed.** Missing state, evaluation errors and unreachable services must not let a step through
  silently. If you add an option that fails open, make it explicit and document it.
* **Deterministic first.** Anything that can be checked exactly belongs in a deterministic rule type, not the
  LLM judge.
* **Honest numbers.** Don't change README results without the run directory that produces them
  (`python -m evals.report <dir>` must regenerate them).
* **Tests with behaviour changes.** A new rule type or check needs a unit test and, ideally, a policy test.
* **Never commit secrets.** `.env` is gitignored; use `.env.example` for new variables.
* Add a line to `CHANGELOG.md` under `[Unreleased]`.

## Layout

See the "Layout" section of the README. The service is `src/sopguard/api.py` plus `src/sopguard/server/`;
storage is `src/sopguard/storage.py` (add a new entry to `MIGRATIONS` for schema changes, never edit old ones).
