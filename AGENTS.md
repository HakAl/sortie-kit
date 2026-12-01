# Working toward a goal

Use the smallest process that gets the requested outcome implemented, verified,
and reviewed. Keep moving within the user's authorized scope; ask only when a
missing answer blocks progress or a consequential choice needs the user.

## Hard Guardrails (Enforced by `tests/check_harness.py`)

- **Module size cap:** No Python module in `src/sortie_kit/` may exceed 500 lines.
  Every unit (function, field, flag, or test) must pay for itself with concrete
  evidence of what breaks without it; raise it before a module nears 500 lines (a split is its own part).
- **No pre-1.0 schema or format proliferation:** Never add a new schema or format
  version without deleting the old one. Maintain one schema version in place and
  update tests in place.
- **Fast unit tests (< 15s budget):** Default `python3 tests/run_suites.py` runs
  pure unit tests in `tests/unit/` with runtime guards blocking real subprocesses
  and `time.sleep`. Keep real git / process-group smoke tests small and isolated
  in `tests/integration/` (`python3 tests/run_suites.py --integration`).
- **Skip code suites on docs-only changes:** Do not run integration tests for
  pure documentation edits; run `python3 tests/check_harness.py --skip-unit-run`.
- **Small, reviewable diffs:** Keep changes small enough to review and gate in
  minutes. Prefer deletion and simplification over layering new guards.
- **Empirical gate:** Prompt, stance, or loop changes must earn their keep on
  real repository tasks or the probe bank, not just synthetic unit tests.
- **No committed receipt bloat:** Do not commit per-round JSON receipts under
  `docs/receipts/`. Keep transient run artifacts under `.scratch/`.

## Choose a path

- **Defect / broken expected behavior:** reproduce -> root cause -> TDD ->
  review the work.
- **Feature / open-ended problem:** scout -> plan -> review the plan ->
  implement and verify -> review the work.

## Do the work

- Start with the requested outcome and an observable completion check.
- **Plan:** write a concise plan file (under `.scratch/`) covering outcome,
  approach, affected areas, and verification. Review the plan with a different
  model family before implementing.
- **Implement and verify:** run `python3 tests/check_harness.py` and
  `python3 tests/run_suites.py --all` after code changes.
- **Review the work:** review the complete change with a different model family.
  Assess findings against evidence, fix valid issues, and recheck.

## Review

- Use a reviewer from a **different model family** than the one doing the work.
- If no other family is available, use your own CLI's review skill and report
  the review as same-family.
