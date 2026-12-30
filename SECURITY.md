# Security Policy

## Scope and Trust Model

`sortie-kit` runs local coding agent CLIs (`claude`, `codex`, `agy`) under the
developer's own OS account in a local Git repository:

- **Local unsigned admission:** `sortie review` and `sortie run` print a
  pre-run summary covering seats, sandbox/network/local-socket settings,
  dropped environment variables, and masked host commands (`--setup-cmd`,
  `--test-cmd`, `--verify-repair-cmd`); `--dry-run` and `--verbose` also print
  the full masked CLI command templates, and `report.json` always records them.
  Sortie does not require cryptographic grant signing. Note that `--test-cmd` is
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
  workspace-write`, `agy --sandbox --settings`). Because `agy` defines
  `review_run_argv` and auto-pick order is `claude`, `agy`, `codex`, `sortie review`
  and `sortie run` auto-select `agy` for executable review without `--reviewer` whenever `claude`
  is unavailable or shares the builder's model family (for example, any Claude
  builder when `agy` is installed); pass `--reviewer codex` to avoid `agy`'s
  built-in web search. For `claude`, web tools are explicitly denied
  (`--disallowedTools Agent WebFetch WebSearch`) and the CLI sandbox blocks
  host-repo writes and outbound network while allowing writes to system
  temporary directories (such as `/tmp`). For `codex`, `--sandbox
  workspace-write` blocks host-repo writes and shell outbound network while
  allowing writes to system temporary directories, and `--sandbox read-only`
  blocks writes and shell outbound network; `codex.json` does not pass an
  explicit Codex web-search override, so Codex's own default web-search
  configuration applies. For `agy`, probes showed the
  shell sandbox blocks host-repo writes and shell outbound network,
  `allowNonWorkspaceAccess: false` blocks native `write_file` outside `cwd`, and
  `permissions.deny` blocks `read_url(*)`, `execute_url(*)`, `download_url(*)`,
  `mcp(*)`, and `unsandboxed(*)` (plus `command(*)` and `write_file(*)` in
  read-only review, blocking both file creation and edits to existing files),
  while shell writes to system temporary directories and
  common build caches remain allowed (accepted limit). With `agy` as reviewer,
  the model's built-in web search (`search_web`) runs outside the shell sandbox
  and no documented CLI flag or permission rule disables it, so text from the
  reviewed repository can leave the machine in a search query. Whether user `permissions.allow`
  rules in `~/.gemini/antigravity-cli/settings.json` survive `--settings` with
  `"allow": []` is not proven because `agy` has no alternate config-home option
  that works with existing credentials. User hooks
  (`~/.gemini/config/hooks.json`), global rules, and MCP server startup
  (`~/.gemini/config/mcp_config.json`) are not isolated by `agy` (no CLI flag
  exists), and `agy` has no fail-closed startup flag if a host lacks an OS
  terminal sandbox. Git run by the reviewer inside those throwaway repositories
  reads the user's own global Git configuration, as any Git the reviewer CLI
  runs already did; the host's own `git init` does not. Host-side `HEAD` and
  `git status` checks are mutation detection, not OS-level containment.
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
