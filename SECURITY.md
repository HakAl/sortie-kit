# Security Policy

## Scope and Trust Model (v2 Alpha)

`sortie-kit` v2 runs local coding agent CLIs (`claude`, `codex`, `agy`) under the
developer's own OS account in a local Git repository:

- **Local unsigned admission:** `sortie run` prints the exact masked command
  templates (including any `--setup-cmd`) before execution and does not require
  cryptographic grant signing. The `Admission` interface is isolated so signing
  can be plugged back in if needed.
- **Reviewer sandbox reliance:** Executable review (`review-run` mode) exports
  the candidate commit via `dir_fd` into a short-path scratch copy under `/tmp`
  and relies on each reviewer CLI's own sandbox (`claude --settings sandbox`,
  `codex --sandbox workspace-write`). Host-side `HEAD` and `git status` checks
  are mutation detection, not OS-level containment.
- **Host Git hardening:** Host Git queries explicitly neutralize repo-local
  `core.fsmonitor`, `core.hooksPath`, `diff.external`, `textconv`,
  `log.showSignature`, replace refs (`GIT_NO_REPLACE_OBJECTS=1`), and
  `filter.<name>.*` clean/smudge/process commands. Because host Git reads real
  objects and ignores replace refs, on a repository with content-changing
  replace refs the host's diff and status can differ from what a replace-aware
  Git shows.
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
