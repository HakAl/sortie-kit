# sortie-kit (v2)

**A lean build + executable-review + bounded-repair loop for local coding agent CLIs.**

`sortie-kit` runs a builder CLI against your local Git repository and exports each candidate commit into a disposable scratch copy under `/tmp/sortie-XXXXXXXX`. A cross-family reviewer CLI checks that copy, running your project's tests and targeted counterexamples, and feeds structured findings back to the builder for bounded repair rounds.

## Requirements

- macOS (or Linux), Python 3.11+, and `git`
- One or more agent CLIs installed and signed in (`claude`, `codex`, `agy`). Two CLIs from different model families are recommended for cross-family review.

## Quickstart

`direction.md` is a Markdown file you write telling the builder what to change and how to check it; `sortie run` also copies it into each review as `brief.md`, and the reviewer judges the commit against it. Make it checkable by stating the behaviour you want, the cases that matter, and the command that runs the tests.

Run the commands below from a clone of this repository:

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
  --review-limit 15m \
  --max-repairs 2
```

When a run finishes, `sortie run` writes `report.md` and `report.json` and exits `0` if the commit was accepted or `1` otherwise. By default the report goes in the repo's Git directory under `sortie/runs/<run-id>`, or in the directory you pass to `--out`; the path is printed when the run starts.

Exit codes:
- `0`: candidate commit accepted (or `--dry-run` / `doctor` / `report` succeeded)
- `1`: run ended without acceptance (e.g. `max_repairs_exhausted`, `no_commit`, `review_timeout`, `review_unverified`; the commit and structured findings are kept in `report.json` and `report.md`)
- `2`: invalid arguments, missing CLI, or preflight refusal

## Options

### Reviewer

Without `--reviewer`, `sortie run` picks an installed CLI from a different model family than the builder, or the same family if no other is installed and you pass `--allow-same-family`. With a non-Claude builder model (such as `codex` or an `agy` Gemini model), that is Claude when installed. With a Claude builder model, it is `codex` when installed. An `agy` reviewer can search the web, so text from the repository can leave the machine; `agy` is picked automatically only when neither `claude` nor `codex` can review. The Claude default uses the `opus` alias so it follows new Opus versions automatically. Opus is the default because it caught more defects than Sonnet in our measurements, at higher cost. See [docs/measurements.md](docs/measurements.md) for the comparison and its limits.

Pass `--reviewer AGENT:MODEL` to choose your own, for example `--reviewer claude:claude-opus-5-5`. By default, Claude and `codex` review at `xhigh` reasoning effort, and `agy` reviews with Neon at `high` (`gemini-4-neon-high`) because at `xhigh` it did not finish inside the review limit on real commits; pass `--reviewer agy:gemini-4-neon-xhigh` with a longer `--review-limit` (such as `--review-limit 20m`) if you want `xhigh` on `agy`. Each report names the reviewer provider, the model asked for, and any model id the CLI reported. `sortie-kit` never switches models on its own. If a launched reviewer cannot be reached or fails without reporting a model id, the run stops and the report points to that round's reviewer logs and shows how to name another model. The `codex` and `agy` defaults are fixed model ids that can go out of date, so pass `--reviewer` if one is unavailable to you.

### Running your tests in review

The reviewer works in a clean export of committed files without `.git` or untracked directories such as `.venv` or `node_modules`. Pass `--setup-cmd` to prepare that copy and `--test-cmd` to tell the reviewer how to run your tests.

```sh
.venv/bin/sortie run /path/to/repo direction.md \
  --builder codex:gpt-6.1-sol \
  --setup-cmd 'ln -s /path/to/prepared/.venv .venv' \
  --test-cmd '.venv/bin/pytest -q'
```

- These options apply to executable review; under `--reviewer-reads`, setup is skipped and `--test-cmd` is omitted from review, though its input checks still apply.
- `--test-cmd` must work offline and write nothing outside the review directory; `sortie-kit` does not check this.
- `--test-cmd` is sent to the reviewer model as written, so put no secrets in it.
- `--test-cmd` must be at most 500 printable characters and plain spaces, with no backticks.
- Setup tools that read the project version from Git need it explicitly, such as `COMPOSER_ROOT_VERSION` or `SETUPTOOLS_SCM_PRETEND_VERSION`.

## Developing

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

The sandboxed CLIs restrict writes and (by default) network, not host file reads; do not rely on either seat to confine reads to the repository or scratch copy. See [docs/architecture.md](docs/architecture.md) for module boundaries, safety guarantees, and known limits.
