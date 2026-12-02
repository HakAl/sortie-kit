# sortie-kit (v2)

**A lean build + executable-review + bounded-repair loop for local coding agent CLIs.**

`sortie-kit` runs a builder CLI against your local Git repository, exports each candidate commit into a disposable short-path scratch copy (`/tmp/sortie-XXXXXXXX`), runs a cross-family reviewer CLI that can execute the project's tests and targeted counterexamples inside that scratch copy, and feeds structured findings back to the builder for bounded repair rounds.

No driver seat, no plan review, no multi-version schema history.

## Requirements

- macOS (or Linux), Python 3.11+, and `git`
- One or more agent CLIs installed and signed in (`claude`, `codex`, `agy`). Two CLIs from different model families are recommended for cross-family review.

## Quickstart

`direction.md` is a Markdown file you write telling the builder what to change and how to check it; `sortie run` also copies it into each review as `brief.md`, and the reviewer judges the commit against it. Make it checkable by stating the behaviour you want, the cases that matter, and the command that runs the tests.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .

# Check installed CLIs and executable-review capability
.venv/bin/sortie doctor

# Preview exact command lines without running anything
.venv/bin/sortie run /path/to/repo direction.md --builder codex:gpt-6.1-sol --dry-run

# Run build -> executable review -> bounded repair
.venv/bin/sortie run /path/to/repo direction.md \
  --builder codex:gpt-6.1-sol \
  --reviewer claude:claude-sonnet-5-5 \
  --duration 30m \
  --review-limit 10m \
  --max-repairs 2
```

Executable review judges best when the project's tests can run inside `candidate/`. Because `candidate/` is an export of committed files without untracked directories such as `.venv` or `node_modules` (and without `.git`), use `--setup-cmd` to prepare it and `--test-cmd` to tell the reviewer how to run the tests (the host states `--test-cmd` in `REVIEW.md` and does not run it). `--test-cmd` must be at most 500 characters of printable text and plain spaces, with no backticks. It is written into `REVIEW.md` verbatim, unmasked, and sent to the reviewer model (it is masked only in the printed admission summary and in `report.json`), so do not put secrets in it. Because the reviewer runs the command inside its own sandbox, pass a command that works there (offline, with no writes outside the review directory); `sortie-kit` does not check that it does:

```sh
.venv/bin/sortie run /path/to/repo direction.md \
  --builder codex:gpt-6.1-sol \
  --setup-cmd 'ln -s /path/to/prepared/.venv .venv' \
  --test-cmd '.venv/bin/pytest -q'
```

Any `--setup-cmd` whose tool reads the project version from Git must supply it explicitly (for example `COMPOSER_ROOT_VERSION` or `SETUPTOOLS_SCM_PRETEND_VERSION`).

Exit codes:
- `0`: candidate commit accepted (or `--dry-run` / `doctor` / `report` succeeded)
- `1`: run ended without acceptance (e.g. `max_repairs_exhausted`, `no_commit`, `review_timeout`, `review_unverified`; the commit and structured findings are kept in `report.json` and `report.md`)
- `2`: invalid arguments, missing CLI, or preflight refusal

## Testing and Guardrails

```sh
# Architectural guardrails + fast pure unit suite (<15s budget)
python3 tests/check_harness.py

# Fast pure unit tests only (runtime-guarded against subprocesses and time.sleep)
python3 tests/run_suites.py

# Real git / dir_fd / AF_UNIX / process-group integration smoke tests
python3 tests/run_suites.py --integration

# Both tiers
python3 tests/run_suites.py --all
```

See [docs/architecture.md](docs/architecture.md) for module boundaries, safety guarantees, and known limits.
