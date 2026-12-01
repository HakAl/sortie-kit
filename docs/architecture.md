# sortie-kit v2 Architecture

## Core Loop

```text
direction.md -> Builder CLI (live repo, makes commit C)
                     |
                     v
            Export commit C via dir_fd into /tmp/sortie-XXXXXXXX/candidate/
                     |
                     v
            Executable Reviewer CLI (sandboxed, runs tests & checks in scratch copy)
                     |
          +----------+----------+
          | ACCEPT / UNVERIFIED | CHANGES (round < max_repairs)
          v                     v
    report.json/md        Repair prompt (masked findings) -> Builder CLI
```

## Modules (`src/sortie_kit/`, each capped at 500 lines)

- `models.py`: single schema IDs (`sortie.review.v1`, `sortie.report.v1`), duration parsing, dataclasses (with masked `Seat.to_dict()`), and the pluggable `Admission` hook (`LocalAdmission` prints masked commands and any `--setup-cmd` or `--test-cmd` before execution).
- `agents.py`: built-in profiles (`claude`, `codex`, `agy`) and optional user profiles (`~/.config/sortie-kit/agents/`), cross-family reviewer auto-pick, whole-argument placeholder expansion. Packaged Claude reviewer profiles pin `--effort xhigh` (builder forms and other profiles are unpinned). Executable review fails closed if a profile has no `review_run_argv`.
- `mask.py`: shape-based credential masking before truncation, covering assignments, headers, Bearer/Basic, URLs, known token prefixes, long non-word runs, space-separated secret flags (`--password`, `--api-key`, `--token`, `--secret`), and control/unseen character multi-reading.
- `usage.py`: zero-I/O strict JSON unwrapping for `claude-stream`, `codex-jsonl`, `agy-json`, and `codex-text` fallback.
- `runner.py`: `process_group=0` child execution with bounded capture, wall-clock timeout, independent post-exit pipe-drain grace, and `stop_group` reaping.
- `temp_dir.py`: trusted short-path temporary root (`/tmp/sortie-XXXXXXXX`, enforcing base <= 64 bytes so paths stay under macOS's 103-byte `AF_UNIX` limit) with `dir_fd` identity checks and bounded `dir_fd` removal.
- `git_ops.py`: hardened host Git queries disabling repo-local `core.fsmonitor`, `core.hooksPath`, `diff.external`, `textconv`, `log.showSignature`, replace refs (`GIT_NO_REPLACE_OBJECTS=1`), legacy grafts files (`GIT_GRAFT_FILE=/dev/null`), and configured `filter.<name>.*` clean/smudge/process filters; also initializes empty throwaway repositories (`repos/r1` to `repos/r3`) for executable review.
- `export.py`: `git ls-tree` + `git cat-file --batch` blob export via `dir_fd` (`O_DIRECTORY | O_NOFOLLOW`, `O_EXCL`), rejecting case-insensitive `.git` entries and escaping symlinks, with deadline-aware pipe reads and `unreplaced()` pre-launch verification.
- `review.py`: calibrated `review-commit.md` prompt rendering (including review time-limit guidance, optional `--test-cmd` stated in executable prompts without host execution, and in repair rounds, a prior finding counts as resolved when the evidence it cited no longer fails and a related case that still fails is filed as a new finding judged on its own), unique nonce marker extraction, strict `sortie.review.v1` validation (`ACCEPT`, `CHANGES`, and executable-only `UNVERIFIED`; a blocking finding referencing a `met` requirement flips it to `not_met` with `status_by_host: true`), and masking of all review text fields including `runs[].command`, `runs[].summary`, and `runs[].why`.
- `report.py`: symlink-safe `OutDir` writer (`dir_fd` + `O_NOFOLLOW`, `0700` for created dirs, `0600` for files) and compact `report.md` renderer highlighting any `not_checked` or `disclosed` requirements.
- `review_phase.py`: single-round review phase (staging, optional `--setup-cmd`, three empty host-made `repos/r1` to `repos/r3` repositories beside `candidate/` for run-capable reviewers needing a real Git repository without any of the builder's history, noted as unavailable in `evidence/HOST.md` if creation fails, reviewer run, mutation check, evaluation, and scratch cleanup).
- `loop.py`: injectable build -> review -> repair coordinator (preflight, builder turns, review-phase delegation, stop rules, finding carry, repair prompts) writing default runs to `<git-common-dir>/sortie/runs/<run_id>` (outside the live working tree), enforcing one wall-clock deadline, and finalizing `report.json` + `report.md`.
- `cli.py`: `sortie run`, `sortie doctor`, and `sortie report`.

## Explicit Limits

- **Sandbox confinement and mutation detection:** executable reviewer isolation relies on the reviewer CLI's own sandbox (`claude --settings sandbox`, `codex --sandbox workspace-write`). Host `HEAD` + `git status --porcelain --ignore-submodules=dirty` checks detect new/changed paths and fail closed if status output truncates, but do not detect re-edits to already-dirty files, dirty submodule trees, or modifications to gitignored/`.git` files.
- **Raw run logs:** `report.json`, `report.md`, repair prompts, `evidence/builder-claim.md`, admission output, and CLI refusals are masked. Raw `.stdout.log` and `.stderr.log` files in the `0700` run directory are kept verbatim (mode `0600`) for local debugging.
- **Process groups:** `process_group=0` signals inherited descendants together, but cannot contain a child that deliberately calls `setsid()` or `setpgid()`.
- **Unsigned local admission:** `LocalAdmission` prints masked commands without cryptographic signing. Implement `Admission` in one isolated module if a workflow requires signed scope proofs.
