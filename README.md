# sortie-kit (v2)

**A lean build + executable-review + bounded-repair loop for local coding agent CLIs.**

`sortie-kit` runs a builder CLI against your local Git repository and exports each candidate commit into a disposable scratch copy under `/tmp/sortie-XXXXXXXX`. A cross-family reviewer CLI checks that copy, running your project's tests and targeted counterexamples, and feeds structured findings back to the builder for bounded repair rounds. If repairs do not reach `ACCEPT`, `sortie` restores the round 0 commit when safe.

## Requirements

- macOS or Linux, Python 3.11+, and `git`
- One or more agent CLIs installed and signed in (`claude`, `codex`, `agy`). Two CLIs from different model families are recommended for cross-family review.

## Quickstart

Write a `direction.md` describing the behavior you want, the cases that matter, and how to test it. Then run from a clone of this repository:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .

# Check installed CLIs and probe sandbox isolation (--no-probe skips live probes)
.venv/bin/sortie doctor

# Preview exact command lines without running anything
.venv/bin/sortie run /path/to/repo direction.md --builder codex:gpt-6.1-sol --dry-run

# Run build -> executable review -> bounded repair
.venv/bin/sortie run /path/to/repo direction.md \
  --builder codex:gpt-6.1-sol \
  --reviewer claude:opus \
  --setup-cmd 'ln -s /path/to/prepared/.venv .venv' \
  --test-cmd '.venv/bin/pytest -q' \
  --duration 30m \
  --review-limit 15m \
  --max-repairs 2
```

Each run writes `report.md` and `report.json` under `<git-common-dir>/sortie/runs/<run-id>` (or `--out`).

## Common Options

| Option | What it does |
| --- | --- |
| `--reviewer AGENT:MODEL` | Override auto-picked cross-family reviewer (order: `claude` `opus` high, `agy` `gemini-4-neon-medium`, `codex` `gpt-6.3-astra` medium) |
| `--setup-cmd` / `--test-cmd` | Prepare the clean scratch export and tell the reviewer how to run tests (`--test-cmd` is never run by the host) |
| `--review-when always\|auto\|never` | Review every commit (`always`, default), skip small clean diffs without altered tests/fixtures (`auto`), or build only (`never`) |
| `--review-existing BASE` | Review an existing `HEAD` commit against `BASE` without running a round-0 build |
| `--verify-repair-cmd CMD` | Host-executed regression gate on `C0` and provisionally accepted repairs (restores `C0` on regression) |
| `--repair-scope PATH` | Pin protected behaviors, file boundaries, and optional Linux behavioral compatibility checks |
| `--local-sockets` / `--no-local-sockets` | Allow or block loopback and cwd `AF_UNIX` sockets in sandboxed seats (`claude` on, `codex` off by default) |
| `--pass-env NAME` | Explicitly forward a caller env var through the closed per-seat allowlist (shared with all seats) |

See [docs/options.md](docs/options.md) for full flag behavior, defaults, and security caveats.

## Exit Codes

- `0`: commit accepted, review cleanly skipped by `--review-when` policy (`accepted: false`, `review_skipped: true`), or `--dry-run` / `doctor` / `report` succeeded
- `1`: run ended without acceptance (findings and any `unaccepted_commit` SHA are recorded in `report.json` and `report.md`)
- `2`: invalid arguments, missing CLI, or preflight refusal

## Developing

```sh
python3 tests/check_harness.py          # Guardrails + fast unit suite (<15s)
python3 tests/run_suites.py             # Pure unit tests only
python3 tests/run_suites.py --integration  # Real git / dir_fd / process-group tests
python3 tests/run_suites.py --all       # Both tiers
```

The sandboxed CLIs restrict writes and (by default) network, not host file reads. See [docs/options.md](docs/options.md), [docs/architecture.md](docs/architecture.md), and [docs/measurements.md](docs/measurements.md) for full details, safety guarantees, and measurements.
