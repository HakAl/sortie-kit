# sortie-kit

**Your coding agent says it's done. Is it?**

Sortie gives your code a second opinion from an agent that can actually run it. It exports your commit into a disposable scratch copy, checks the implementation against what you asked for, runs your tests and targeted edge-case checks, and can send blocking bugs back for bounded repair before re-checking the fix.

Works with Claude Code (`claude`), Codex (`codex`), and Antigravity (`agy`), using the local accounts you already have.

## What it catches

On an Open Library author-matching task, Sonnet wrote the implementation and 28 local tests. Every local test passed. The implementation queried a `surname` field that does not exist on real Open Library author records, and the generated tests conveniently supplied that nonexistent field.

> `[major] F1 (openlibrary/catalog/add_book/load_book.py:189-193)`: Open Library author records have no `'surname'` field: `author.type` does not contain it, and no non-test code writes it. The new tests only pass because they add a made-up `surname=` field to the records.

Both Opus and Gemini independently caught the nonexistent field in Sortie's scratch sandbox and verified the repair in one round:

| Approach | Hidden tests passed |
| --- | ---: |
| Sonnet + plain self-review | 7/8 |
| Sortie + Opus review and repair (1 round) | 8/8 |
| Sortie + Gemini review and repair (1 round) | 8/8 |

## Why not just ask your agent to check its work again?

Across 7 matched coding tasks (4 failing starting commits and 3 passing controls, scored offline against independent hidden test suites):

| Approach | Tasks passing | Failures rescued | Regressions | Mean wall time |
| --- | ---: | ---: | ---: | ---: |
| Sonnet (starting commit) | 3/7 | - | - | - |
| Sonnet + plain self-review | 4/7 | 1/4 | 0/3 | 1m 03s |
| Sortie + Opus (`high`) | 6/7 | 3/4 | 0/3 | 2m 09s |
| Sortie + Gemini (`medium`) | 6/7 | 3/4 | 0/3 | 3m 40s |

Scope and limits: 7 tasks completed cleanly across all four arms across two nearby revisions (an 8th failing task dropped on one arm due to a host disconnect; both completed arms scored 0 on it). Neither reviewer caused a regression on the 3 passing controls, and both shared 1 miss on a subtle cookie/flash-message bug. See [docs/measurements.md](docs/measurements.md) for full details.

## Requirements

- macOS or Linux, Python 3.11+, and `git`
- One or more agent CLIs installed and signed in (`claude`, `codex`, `agy`). Two CLIs from different model families are recommended for cross-family review; single-CLI setups work out of the box for `sortie review`.

## Install and Quickstart

```sh
uv tool install sortie-kit
# or: pip install sortie-kit
# or directly from GitHub: pip install git+https://github.com/HakAl/sortie-kit.git

# Check installed CLIs and sandbox isolation (--no-probe skips live probes)
sortie doctor
```

Work with your coding agent as you do today, commit the result, and write a short brief describing what the change should do (see [examples/brief.md](examples/brief.md)):

```sh
# 1. Review HEAD against HEAD~1 (read-only on your repo; works with one CLI)
sortie review --brief examples/brief.md

# 2. Review against main, run tests, and let Sortie repair blocking issues
sortie review --base main --brief examples/brief.md --fix --test-cmd 'pytest -q'

# 3. Or run a full build -> review -> repair loop from scratch
sortie run /path/to/repo examples/brief.md --builder codex --test-cmd 'pytest -q'
```

If repairs do not reach `ACCEPT`, Sortie restores your original commit when safe and keeps the unaccepted repair SHA in the report. Add `--allow-same-family` when using `--fix` or `sortie run` with only one installed CLI family. Pass `--verbose` for the full Markdown report and masked CLI command templates, or run `sortie report <run-dir>` to print a saved Markdown report.

Each run saves `report.md` (findings first) and `report.json` under `<git-common-dir>/sortie/runs/<run-id>` (or `--out`).

## Common Options

| Option | What it does |
| --- | --- |
| `--base REF` | Base commit to compare `HEAD` against in `sortie review` (default: `HEAD~1`) |
| `--fix` | Authorize bounded repair rounds in `sortie review` (default: review only; up to 2 repairs) |
| `--reviewer AGENT[:MODEL]` | Override auto-picked reviewer (order: `claude` `opus` high, `agy` `gemini-4-neon-medium`, `codex` `gpt-6.3-astra` medium) |
| `--setup-cmd` / `--test-cmd` | Prepare the clean scratch export and tell the reviewer how to run tests (`--test-cmd` is never run by the host) |
| `--verify-repair-cmd CMD` | Host-executed regression gate on `C0` and provisionally accepted repairs (restores `C0` on regression) |
| `--review-when always\|auto\|never` | In `sortie run`, review every commit (`always`), skip tiny clean diffs (`auto`), or build only (`never`) |
| `--repair-scope PATH` | Pin protected behaviors, file boundaries, and optional Linux behavioral compatibility checks |
| `--dry-run` / `--verbose` | Preview exact masked commands without running, or print full commands and Markdown report |

See [docs/options.md](docs/options.md) for full flag behavior, defaults, and exit codes.

## Exit Codes

- `0`: commit accepted, review cleanly skipped by `--review-when` policy (`accepted: false`, `review_skipped: true`), or `--dry-run` / `doctor` / `report` succeeded
- `1`: run ended without acceptance (findings and any `unaccepted_commit` SHA are recorded in `report.md` and `report.json`)
- `2`: invalid arguments, missing CLI, or preflight refusal

## Developing

```sh
python3 tests/check_harness.py              # Guardrails + fast unit suite (<15s)
python3 tests/run_suites.py                 # Pure unit tests only
python3 tests/run_suites.py --integration   # Real git / dir_fd / process-group tests
python3 tests/run_suites.py --all           # Both tiers
```

Sandboxed CLIs restrict writes and (by default) network, not host file reads. See [SECURITY.md](SECURITY.md), [docs/options.md](docs/options.md), [docs/architecture.md](docs/architecture.md), and [docs/measurements.md](docs/measurements.md) for full details and limits.
