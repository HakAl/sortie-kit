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
  --reviewer claude:claude-opus-5-5 \
  --duration 30m \
  --review-limit 10m \
  --max-repairs 2
```

When the builder is not Claude, `sortie run` defaults to the Claude reviewer using its `opus` alias (resolved by the Claude CLI with `--effort xhigh` and no extra probe at admission; when the CLI emits the concrete model id in its stream, `report.json` and `report.md` record it alongside the alias, and otherwise report `alias opus, id not observed`). Opus is the default because it caught far more accepted-and-failing work in measurement on concrete ids `claude-opus-5-5` vs `claude-sonnet-5-5` (one builder family, tasks from one benchmark plus four of the maintainer's own, on development sets; the first 10-task set below had been run before and was no longer held out): in review-only replays of 7 accepted-and-failing states (four reviews each), Opus fully caught the defect in 23 of 28 reviews and partly in 4 more (Sonnet: 5 of 28, all full); in full runs on 21 failing first commits, Opus ended with 17 passing commits (Sonnet: 10, plain builder: 2), 3 accepted and failing (Sonnet: 10), 5 not accepted and passing with repairs exhausted, and 0 commits where Sonnet ended passing and Opus did not; on that earlier 10-task set, Opus had 9 of 10 clean passes (Sonnet: 10 of 10); across those 71 full-run reviews there were 0 invalid, 0 unverified, and 1 timeout. On a separate set of 10 fresh held-out tasks, the builder's first commit already passed on all 10, so the review could not add a pass there; Opus had 9 of 10 accepted and passing, with all 10 final commits passing and the other one not accepted with repairs exhausted, while Sonnet accepted all 10 at the first review with zero blocking findings (so that set does not show Sonnet judging well, only that it did not object). Opus costs about three to four times as much in reviewer spend per run (~3.2x on the earlier sets, ~4.1x on the held-out set), takes about half again as long (~1.5x to 1.7x wall time), asks for changes more often (including on work that already passes its tests), and can end a run not accepted with repairs exhausted. A smaller model as reviewer is not recommended, though `--reviewer AGENT:MODEL` still accepts any listed model.

Default reviewer model selection depends on what each CLI supports: `claude` uses `alias` (`opus`), while `codex` (`gpt-6.1-sol`) and `agy` (`gemini-4-hydrogen-high`) use a profile `pin`. A pinned id (or alias) can go stale or be unavailable on your account; `sortie-kit` never silently switches models or guesses model families (family conflicts, unmapped models, `--family` overrides contradicting a known family including `unlisted_family`, and `--family reviewer=FAMILY` without an explicit `--reviewer` are refused). Every admission summary, `report.json`, and `report.md` reports facts only for the reviewer: `provider`, requested `model` or alias, `resolution` (`explicit`, `alias`, or `pin`), `effort` (`--effort` value or `not set`), and observed concrete model id(s) per round (or `id not observed` / `alias <name>, id not observed`). When a review round fails, the round's stop reason and fixed host error string record what happened (without embedding raw CLI text in the report), and whenever a round where reviewer launch was attempted fails with no observed model id the report adds `pass --reviewer AGENT:MODEL to override` (for example `--reviewer claude:claude-opus-5-5` or `--reviewer codex:gpt-6.1-sol`) along with the paths to that round's `round-<n>-review.stdout.log` and `round-<n>-review.stderr.log` files.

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
