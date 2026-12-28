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

# Check installed CLIs and probe sandbox local-socket and outbound isolation
.venv/bin/sortie doctor

# Fast inventory only (no live sandbox probe)
.venv/bin/sortie doctor --no-probe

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
- `1`: run ended without acceptance (e.g. `max_repairs_exhausted`, `no_commit`, `review_timeout`, `review_blocked`, or repair-authorization stops `repair_auth_missing`, `repair_auth_stale`, `repair_auth_contradictory`, `repair_scope_unresolvable`, `repair_test_boundary_violation`, `repair_protected_path_dirty`, `repair_protected_path_unverified`, `repair_compatibility_mismatch`, `repair_compatibility_unverified`; structured findings are kept in `report.json` and `report.md`, and `--review-existing` restores the operator's starting commit on non-acceptance when safe)
- `2`: invalid arguments, missing CLI, or preflight refusal

## Options

### Builder effort and sandbox local sockets

The shipped `claude` and `codex` builder profiles pass explicit reasoning effort `high`, and `agy` carries effort in the model name (`gemini-4-neon-xhigh` default builder, `gemini-4-neon-high` default reviewer), so reports always record builder effort instead of `not set`.

Use `--local-sockets` or `--no-local-sockets` on `sortie run` to control whether sandboxed seats allow `127.0.0.1` bind/listen/connect and `AF_UNIX` sockets inside the working directory (profile defaults: `claude` on, `codex` off; `--local-sockets` is refused when it targets a sandboxed `agy` seat because no setting exists):

- **Localhost reachability:** with local binding allowed, a sandboxed command can reach any service already listening on the host's loopback interface (both `127.0.0.1` and IPv6 `::1` under Seatbelt, though the kit's probe checks `127.0.0.1`), including local control APIs such as Docker TCP, databases, dev servers, or local MCP/agent servers. If a host-local forward/SOCKS proxy or VPN agent listens on loopback, a command can also reach the outbound network through it even when direct outbound is denied.
- **Claude (default: on):** sets `sandbox.network.allowLocalBinding: true` (macOS) and `sandbox.network.allowUnixSockets: [<abs cwd>]` inside `--settings` at run time (never `allowAllUnixSockets`, which would open DNS via `mDNSResponder`). Pass `--no-local-sockets` to leave Claude's sandbox closed.
- **Codex (default: off):** by default, a Codex seat runs closed (exact stock `--sandbox workspace-write` plus explicit effort, with no run-start probe). With `--local-sockets`, `sortie` passes `sandbox_workspace_write.network_access=true` paired with Codex's experimental `features.network_proxy` (widening keys pinned closed, `unix_sockets` scoped to `<abs cwd>`, pinned to tested version `0.172.0`) and runs a no-model `codex sandbox` probe (assuming `codex sandbox` and `codex exec` build the same policy from the same settings, pinned to `tested_versions`). A Codex seat with `--local-sockets` is **not** claimed offline: direct outbound TCP was denied in the probe, while domains allowed by user, project, system (`/etc/codex`), or managed/MDM Codex configuration stay reachable through the proxy and are not audited by the kit (system and managed files are the administrator's policy; `$CODEX_HOME/config.toml` and `<repo>/.codex/config.toml` are checked as a courtesy fallback). If the feature is missing, the version is untested, or direct/proxy outbound is reachable or inconclusive, `sortie` falls back to the closed sandbox.
- **agy (1.5.26):** its terminal sandbox allows local bind and listen but denies connect (`EPERM`) for both `127.0.0.1` and `AF_UNIX` in the working directory, with no known setting to allow local connect (so tests that open a local socket cannot run under `agy` review, and `--local-sockets` is refused when it targets a sandboxed `agy` seat); its builder profile (`headless_argv`) does not run inside `--sandbox`.
- Run `sortie doctor` (optionally `--profile NAME`, `--role builder|review-run|both`, `--local-sockets`, or `--no-probe`) to probe each selected profile's sandbox directly; reachable outbound is reported as an error.

### Reviewer

Without `--reviewer`, `sortie run` picks an installed CLI from a different model family than the builder, or the same family if no other is installed and you pass `--allow-same-family`. With a non-Claude builder model (such as `codex` or an `agy` Gemini model), that is Claude when installed. With a Claude builder model, it is `codex` when installed. An `agy` reviewer can search the web, so text from the repository can leave the machine; `agy` is picked automatically only when neither `claude` nor `codex` can review. The Claude default uses the `opus` alias so it follows new Opus versions automatically. Opus is the default because it caught more defects than Sonnet in our measurements, at higher cost. See [docs/measurements.md](docs/measurements.md) for the comparison and its limits.

Pass `--reviewer AGENT:MODEL` to choose your own, for example `--reviewer claude:claude-opus-5-5`. By default, Claude and `codex` review at `xhigh` reasoning effort, and `agy` reviews with Neon at `high` (`gemini-4-neon-high`) because at `xhigh` it did not finish inside the review limit on real commits; pass `--reviewer agy:gemini-4-neon-xhigh` with a longer `--review-limit` (such as `--review-limit 20m`) if you want `xhigh` on `agy`. Each report names the reviewer provider, the model asked for, and any model id the CLI reported. `sortie-kit` never switches models on its own. If a launched reviewer cannot be reached or fails without reporting a model id, the run stops and the report points to that round's reviewer logs and shows how to name another model. The `codex` and `agy` defaults are fixed model ids that can go out of date, so pass `--reviewer` if one is unavailable to you.

### Reviewing an existing commit (`--review-existing`)

Pass `--review-existing BASE` to `sortie run` when your candidate work is already committed at `HEAD` and you want `sortie` to start directly at round 0 review against `BASE` (skipping the round 0 build). With `--review-existing`, `--max-repairs` defaults to `0` (review-only); pass `--max-repairs N` explicitly to authorize repair rounds after `CHANGES`. `--builder` is still required, and `sortie` refuses if `HEAD` equals `BASE`, `BASE` is not an ancestor of `HEAD`, or the working tree is dirty. `report.json` and `report.md` record round 0 as supplied with no builder run or builder tokens and state that who built the first commit is unknown to the kit; `--dry-run` shows the mode and checks the repository before exiting. If repair rounds do not reach `ACCEPT` (and process cleanup is confirmed with no external repo mutation or branch switch), `sortie` restores `HEAD` and tracked files back to the original supplied commit without touching untracked or gitignored files, recording the unaccepted repair SHA in `report.json` and `report.md`.

### Repair authorization and file-boundary guard (`--repair-scope`)

Automatic repair stops fail-closed before launching the builder (`repair_scope_unresolvable`) whenever a `CHANGES` review contains any `disclosed` requirement conflict (even without `--repair-scope`), keeping the raw review untouched and preserving the starting commit on `--review-existing`.

Optionally pass `--repair-scope PATH` pointing to a regular `sortie.repair_scope.v1` JSON file (<= 64 KiB, strictly outside the target repository, bound to the raw SHA-256 of `direction.md` and the resolved `base_commit`) declaring `protected_behaviors` and exact repo-relative `protected_paths`:

- Invalid, missing, symlinked, in-repo, or stale scopes fail closed before any sandbox probe or model call (`--dry-run` exits `2`; normal runs finalize `report.json` + `report.md` with `repair_auth_missing`, `repair_auth_stale`, or `repair_auth_contradictory` and exit `1`, except that an unsafe `--out` overlapping declared `protected_paths` or pointing inside the repository when `--repair-scope` cannot be parsed is refused before opening `--out` and exits `2`).
- `protected_behaviors` are forwarded with explicit operator precedence into every `REVIEW.md` (including `--setup-cmd` refreshes) and every repair prompt across all rounds.
- After each build or repair commit, the host validates `protected_paths` against the candidate and base trees (refusing directories, gitlinks, obstructed ancestors, and wrong-case paths with `repair_auth_contradictory` on preflight or round 0, and reporting absent reserved paths separately). On repair rounds (`prior_commit..head_cur`), the host also runs a strictly file-boundary check (`git diff --no-renames --name-status -z`) and stops immediately with `repair_test_boundary_violation` on any edit, deletion, addition, or structural invalidation of a listed path before the next review.
- Before every review (including supplied round 0), before repair dispatch, immediately before accepting a provisional reviewer `ACCEPT` (when not already stopped by a higher-priority preflight, live-repo mutation, or cleanup refusal), and independently before any commit restore, the host compares every protected path across the pinned commit tree, raw Git index (`git ls-files --stage -v -z`), and live filesystem (`dir_fd` exact component spelling, file type, executable bit, and exact committed blob bytes). Uncommitted edits, staged changes, ignored additions, `assume-unchanged` edits, or unverifiable sparse entries stop with `repair_protected_path_dirty` or `repair_protected_path_unverified` and veto destructive `git reset --hard` so local bytes and staged work survive untouched.
- Optionally include a `"compatibility"` object inside `sortie.repair_scope.v1` (`probe_path`, `probe_sha256`, `expected_stdout_sha256`, `runtime_sha256`) to gate provisional reviewer `ACCEPT` on an independent behavioral probe executed inside a Linux Bubblewrap + delegated cgroup v2 (`pids` + `memory`) sandbox against an administrator-provisioned read-only runtime (`/opt/sortie/compat/<runtime_sha256>/rootfs`, `SORTIE-COMPAT-ROOTFS-V2`). Compatibility checks are incompatible with `--reviewer-reads`, run an inert-control preflight before seat probes or model calls (on `--dry-run`, validate static capabilities only and report `live_isolation=untested`), record digests only (never raw stdout/stderr), and fail closed with `repair_compatibility_mismatch` (safe to restore on `--review-existing`) or `repair_compatibility_unverified` (restoration vetoed whenever cleanup/removal/interrupt state is unconfirmed). Note: the packaged `LinuxBwrapCompatRunner` is ported from the qualified standalone provider and requires a Linux worker re-qualification pass before live production claims.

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
- Setup tools that read the project version from Git need it explicitly, such as `COMPOSER_ROOT_VERSION` or `SETUPTOOLS_SCM_PRETEND_VERSION`. Because `sortie` runs seats and `--setup-cmd` with a closed environment allowlist by default, pass those names with `--pass-env COMPOSER_ROOT_VERSION` or `--pass-env SETUPTOOLS_SCM_PRETEND_VERSION` (or set them inline inside `--setup-cmd`).

### Environment isolation (`--pass-env` and `SORTIE_TEMP_DIR`)

Every builder, repair, reviewer, sandbox probe, and `--setup-cmd` subprocess starts with a closed allowlisted environment rather than inheriting the caller's full shell environment:

- Each seat receives common runtime/locale/toolchain/CA variables, credential-free proxy URLs, and only its own CLI's direct provider variables (`claude`: `ANTHROPIC_*`/`CLAUDE_*` with `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`; `codex`: `OPENAI_*`/`CODEX_*`; `agy`: `AGY_*`/`GEMINI_*` and `GOOGLE_API_KEY`). Cross-family keys, host credentials (`AWS_*`, `GH_TOKEN`, `SSH_AUTH_SOCK`, etc.), proxy URLs with embedded credentials or query/fragment tokens, and cloud-hosted provider selectors (`CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, `CLAUDE_CODE_USE_FOUNDRY`, `ANTHROPIC_VERTEX_PROJECT_ID`, and companions) are dropped by default so providers are never half-passed.
- By default, `--setup-cmd` receives zero provider, cloud, or host credentials and no `GIT_*` variables (`GIT_TERMINAL_PROMPT=0` is pinned); variables explicitly named with `--pass-env` are forwarded to `--setup-cmd` as well as every seat.
- Pass repeatable `--pass-env NAME` (exact variable names, case kept, no patterns or prefixes) to `sortie run` or `sortie doctor` to forward specific caller variables (such as `SETUPTOOLS_SCM_PRETEND_VERSION`, `JAVA_HOME`, `PIP_INDEX_URL`, or a full Bedrock/Vertex/Azure variable set). **Caution:** every variable passed with `--pass-env` reaches EVERY seat (including a reviewer of another model family) and `--setup-cmd`, so any secret passed this way is shared with all of them. Kit-reserved names (`PATH`, `HOME`, `TMPDIR`, `GIT_*`, `LD_*`, `DYLD_*`, `XDG_*`, standard proxy URLs, `NODE_OPTIONS`, `SORTIE_TEMP_DIR`, `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`, etc.), any name colliding (case-insensitively) with a profile `env` key pinned by any seat in the run (profile pins win), and any name containing `PROXY` (case-insensitively) whose value carries userinfo, a query, or a fragment are refused.
- At admission, `sortie` prints the names (never values) of `--pass-env` variables, any profile `env` keys, and any dropped caller variables matching its listed kinds (version, toolchain, cloud provider, and credential/query-bearing proxy variables). Any other caller variable is dropped without being named, and admission prints a line with the count of those other caller variables that were not passed (a number only, no names or values).
- Set `SORTIE_TEMP_DIR` to relocate disposable review scratch directories from `/tmp/sortie-XXXXXXXX` to an explicit absolute, private (`0700`) or root-owned sticky (`1777`), anchored directory at most 64 bytes long outside the target repository and any Git checkout (fails closed if invalid; never falls back to `/tmp`).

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
