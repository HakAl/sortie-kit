# Security Policy

## Scope and Trust Model (v2 Alpha)

`sortie-kit` v2 runs local coding agent CLIs (`claude`, `codex`, `agy`) under the
developer's own OS account in a local Git repository:

- **Local unsigned admission:** `sortie run` prints the exact masked command
  templates (including any `--setup-cmd` or `--test-cmd`) before execution and
  does not require cryptographic grant signing. Note that `--test-cmd` is
  written verbatim and unmasked into `REVIEW.md` and sent to the reviewer model
  (it is masked only in the admission summary and `report.json`), so it must
  not contain secrets. The `Admission` interface is isolated so signing can be
  plugged back in if needed.
- **Reviewer sandbox reliance:** Executable review (`review-run` mode) exports
  the candidate commit via `dir_fd` into a short-path scratch copy under `/tmp`
  (plus three empty host-made `repos/r1` to `repos/r3` repositories beside
  `candidate/` holding none of the builder's history, noted as unavailable in
  `evidence/HOST.md` if they could not be created) and relies on each reviewer
  CLI's own sandbox (`claude --settings sandbox`, `codex --sandbox
  workspace-write`). Git run by the reviewer inside those throwaway
  repositories reads the user's own global Git configuration, as any Git the
  reviewer CLI runs already did; the host's own `git init` does not. Host-side
  `HEAD` and `git status` checks are mutation detection, not OS-level
  containment.
- **Host Git hardening:** Host Git queries explicitly neutralize repo-local
  `core.fsmonitor`, `core.hooksPath`, `diff.external`, `textconv`,
  `log.showSignature`, replace refs (`GIT_NO_REPLACE_OBJECTS=1`), legacy grafts
  files (`GIT_GRAFT_FILE=/dev/null`), and `filter.<name>.*` clean/smudge/process
  commands. Because host Git reads real objects and ignores replace refs, on a
  repository with content-changing replace refs the host's diff and status can
  differ from what a replace-aware Git shows.
- **Private raw logs vs masked outputs:** `report.json`, `report.md`, repair
  prompts, `evidence/builder-claim.md`, admission banners, and CLI refusals
  pass through shape-based secret masking (`mask.py`). Raw `.stdout.log` and
  `.stderr.log` files are stored verbatim with mode `0600` inside newly created
  mode `0700` run directories (`<git-common-dir>/sortie/runs/<run_id>` by
  default; pre-existing explicit `--out` directories retain their existing
  directory permissions) for local debugging; do not share raw logs without
  reviewing them first.
- **Process-group bounds:** Children run in `process_group=0` and are signaled
  and reaped together on timeout or stop, but a process group cannot contain a
  descendant that deliberately calls `setsid()` or `setpgid()`.

## Reporting a Vulnerability

Please report security issues privately using GitHub Security Advisories on
`https://github.com/HakAl/sortie-kit/security/advisories/new` instead of opening
a public issue.

Good reports include:
- A concrete bypass of `dir_fd` export/symlink containment, host Git filter/hook
  isolation, `OutDir` symlink safety, or secret masking in masked sinks.
- Minimal reproduction steps and the commit SHA tested.

See [docs/architecture.md](docs/architecture.md) for module boundaries and
explicit limits.
