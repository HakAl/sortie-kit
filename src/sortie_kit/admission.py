"""Default local admission rendering and audit record construction."""
from __future__ import annotations

from dataclasses import dataclass, field
import shlex
import sys
from typing import TYPE_CHECKING, Any, TextIO

if TYPE_CHECKING:
    from .models import RunConfig


@dataclass
class LocalAdmission:
    """Default local admission: prints seat/command summary before execution."""
    stream: TextIO = field(default_factory=lambda: sys.stderr)
    verbose: bool = True

    def authorize(self, config: RunConfig) -> dict[str, Any]:
        from .mask import mask_line
        from .models import format_duration
        show_argv = bool(self.verbose or config.dry_run)
        b_seat = config.builder
        b_cmd = mask_line(b_seat.display_argv()) if b_seat is not None else None
        r_cmd = mask_line(config.reviewer.display_argv())
        res_method = mask_line(config.reviewer.model_resolution, max_len=160) if config.reviewer.model_resolution else None
        res_label = res_method or "not recorded"
        b_effort = b_seat.effort if b_seat is not None else None
        r_effort = config.reviewer.effort
        header = "sortie-kit (local unsigned admission)" if show_argv else "sortie-kit"
        lines = [
            header,
            f"  repo:      {mask_line(str(config.repo), max_len=240)}",
            f"  direction: {mask_line(str(config.direction_path), max_len=240)}",
        ]
        if b_seat is not None:
            b_net = ", network=on" if b_seat.network_enabled else ""
            b_ls = f", local_sockets={'on' if b_seat.local_sockets_enabled else 'off'}" if b_seat.local_sockets_enabled is not None else ""
            lines.append(f"  builder:   {b_seat.agent}:{b_seat.model}, effort={b_effort}{b_net}{b_ls} ({b_seat.family})")
            if show_argv:
                lines.append(f"             {b_cmd}")
        else:
            lines.append("  builder:   none (review-only; commit author unknown, same-family check not applicable)")
        r_ls = f", local_sockets={'on' if config.reviewer.local_sockets_enabled else 'off'}" if config.reviewer.local_sockets_enabled is not None else ""
        lines.append(
            f"  reviewer:  provider={config.reviewer.agent}, model={config.reviewer.model}, "
            f"effort={r_effort}, resolution={res_label}{r_ls} ({config.reviewer.family}, {config.reviewer.mode})"
        )
        if show_argv:
            lines.append(f"             {r_cmd}")
        lines.append(
            f"  budget:    {format_duration(config.duration_seconds)} total, "
            f"{format_duration(config.review_limit_seconds)}/review, max_repairs={config.max_repairs}"
        )
        if config.review_existing_base is not None:
            raw_b = config.review_existing_base
            base_disp = raw_b[:12] if (len(raw_b) == 40 and all(c in "0123456789abcdef" for c in raw_b)) else mask_line(raw_b, max_len=120)
            mode_tail = "round 0 supplied, review-only" if b_seat is None else "round 0 supplied, builder runs only on repair"
            lines.append(f"  mode:      review-existing (base={base_disp}, candidate=HEAD; {mode_tail})")
        if config.review_when != "always":
            from . import review_gate as review_gate_mod
            rw_mode, rw_lines, rw_bytes, rw_files = review_gate_mod.validate_review_policy(config)
            if rw_mode == "auto":
                v_req = "; skip requires verify_repair_cmd pass on C0" if config.verify_repair_cmd else ""
                lines.append(f"  review_when: auto (min_lines={rw_lines}, min_bytes={rw_bytes}, max_skip_files={rw_files}{v_req})")
            else:
                lines.append("  review_when: never (review and repair skipped after round 0 build)")
        scope_obj = config.repair_scope
        scope_masked = mask_line(str(config.repair_scope_path), max_len=240) if config.repair_scope_path is not None else None
        if scope_obj is not None:
            s_path = mask_line(str(scope_obj.path), max_len=240)
            statuses = getattr(scope_obj, "path_classifications", ()) or ()
            res_n = sum(1 for item in statuses if item.get("status") in ("reserved_future", "provisional_absent"))
            res_part = f", reserved_or_provisional={res_n}" if res_n else ""
            lines.append(
                f"  repair_scope: {s_path} (sha256={scope_obj.scope_sha256[:12]}, "
                f"protected_behaviors={len(scope_obj.protected_behaviors)}, protected_paths={len(scope_obj.protected_paths)}{res_part})"
            )
            for item in statuses:
                if isinstance(item, dict):
                    lines.append(f"  protected_path: {mask_line(str(item.get('path') or ''), max_len=200)} ({mask_line(str(item.get('status') or ''), max_len=40)})")
            compat_obj = getattr(scope_obj, "compatibility", None)
            if compat_obj is not None:
                iso_note = ", live_isolation=untested" if config.dry_run else ""
                lines.append(
                    f"  compat:    probe={mask_line(str(compat_obj.probe_path), max_len=160)} "
                    f"(probe_sha256={compat_obj.probe_sha256[:12]}, expected_stdout={compat_obj.expected_stdout_sha256[:12]}, "
                    f"runtime={compat_obj.runtime_sha256[:12]}{iso_note})"
                )
        elif scope_masked:
            lines.append(f"  repair_scope: {scope_masked}")
        active_pairs = (("builder", b_seat), ("reviewer", config.reviewer)) if b_seat is not None else (("reviewer", config.reviewer),)
        active_seats = tuple(s for _, s in active_pairs)
        for label, seat in active_pairs:
            if seat.local_sockets_note:
                lines.append(f"  sandbox:   {label} ({seat.agent}): {mask_line(seat.local_sockets_note, max_len=360)}")
            if seat.env:
                lines.append(f"  env_keys:  {label} ({seat.agent}): {', '.join(k for k, _ in seat.env)}")
        from . import seat_env as seat_env_mod
        clean_pass = seat_env_mod.validate_pass_env(config.pass_env)
        seat_env_mod.validate_pass_env_against_seats(clean_pass, active_seats)
        if clean_pass:
            lines.append(f"  pass_env:  {', '.join(clean_pass)}")
        is_exec = config.reviewer.mode == "review-run"
        drop_passable, drop_reserved, drop_other = seat_env_mod.dropped_known_env(
            active_seats, pass_env=clean_pass,
        )
        if drop_passable:
            drop_targets = "seats/setup_cmd/verify_repair_cmd" if config.verify_repair_cmd else "seats/setup_cmd"
            lines.append(f"  env_drop:  {', '.join(drop_passable)} (not passed to {drop_targets})")
            lines.append("             pass explicit names with --pass-env NAME")
        if drop_reserved:
            lines.append(f"  env_drop:  {', '.join(drop_reserved)} (reserved or credential-bearing proxy; cannot be passed via --pass-env)")
        if drop_other:
            lines.append(f"  env_drop:  {drop_other} other caller variable(s) not passed (names omitted)")
        if config.same_family_review:
            lines.append("  warning:   same-family review (builder and reviewer share model family)")
        if is_exec:
            lines.append("  isolation: reviewer runs inside a disposable scratch copy under its CLI sandbox")
        if config.reviewer.agent == "agy":
            lines.append("  note:      agy built-in web search runs outside the sandbox; reviewed text can leave the machine in a query")
        setup_masked = mask_line(config.setup_cmd) if config.setup_cmd else None
        verify_masked = mask_line(config.verify_repair_cmd) if config.verify_repair_cmd else None
        review_active = config.review_when != "never"
        if setup_masked:
            if not review_active:
                setup_note = "ignored (--review-when never)"
            elif is_exec:
                setup_note = "would run on host in candidate/" if config.dry_run else "runs on host in candidate/"
            elif verify_masked:
                setup_note = (
                    "would run on host in candidate/ for --verify-repair-cmd only; ignored in read-only review"
                    if config.dry_run
                    else "runs on host in candidate/ for --verify-repair-cmd only; ignored in read-only review"
                )
            else:
                setup_note = "ignored in read-only review"
            lines.append(f"  setup_cmd: /bin/sh -c {shlex.quote(setup_masked)} ({setup_note})")
        test_masked = mask_line(config.test_cmd) if config.test_cmd and config.test_cmd.strip() else None
        if test_masked:
            if not review_active:
                test_note = "ignored (--review-when never)"
            elif is_exec:
                test_note = "would be stated in REVIEW.md; not run by host" if config.dry_run else "stated in REVIEW.md; not run by host"
            else:
                test_note = "ignored in read-only review"
            lines.append(f"  test_cmd:  {test_masked} ({test_note})")
        if verify_masked:
            v_timeout = 300 if config.verify_timeout_seconds is None else int(config.verify_timeout_seconds)
            v_verb = "would run" if config.dry_run else "runs"
            lines.append(f"  verify_cmd: /bin/sh -c {shlex.quote(verify_masked)} ({v_verb} on host in disposable candidate/, timeout={format_duration(v_timeout)})")
        self.stream.write("\n".join(lines) + "\n")
        self.stream.flush()
        out: dict[str, Any] = {
            "kind": "local-unsigned", "builder_cmd": b_cmd, "reviewer_cmd": r_cmd,
            "builder_effort": b_effort,
            "reviewer_provider": config.reviewer.agent, "reviewer_model": config.reviewer.model,
            "reviewer_effort": r_effort,
        }
        if res_method is not None:
            out["reviewer_model_resolution"] = res_method
        if config.review_existing_base is not None:
            raw_b = config.review_existing_base
            out["review_existing_base"] = raw_b if (len(raw_b) == 40 and all(c in "0123456789abcdef" for c in raw_b)) else mask_line(raw_b, max_len=120)
        if setup_masked and review_active and (is_exec or verify_masked):
            out["setup_cmd"] = setup_masked
        if test_masked and is_exec and review_active:
            out["test_cmd"] = test_masked
        if verify_masked:
            out["verify_repair_cmd"] = verify_masked
            out["verify_timeout_seconds"] = 300 if config.verify_timeout_seconds is None else int(config.verify_timeout_seconds)
        if b_seat is not None and b_seat.env:
            out["builder_env_keys"] = [k for k, _ in b_seat.env]
        if config.reviewer.env:
            out["reviewer_env_keys"] = [k for k, _ in config.reviewer.env]
        if clean_pass:
            out["pass_env"] = list(clean_pass)
        if scope_obj is not None:
            out["repair_scope"] = scope_obj.to_report_dict()
        elif scope_masked:
            out["repair_scope_path"] = scope_masked
        if config.review_when != "always":
            from . import review_gate as review_gate_mod
            rw_mode, rw_lines, rw_bytes, rw_files = review_gate_mod.validate_review_policy(config)
            out["review_when"] = rw_mode
            if rw_mode == "auto":
                out["review_min_lines"] = rw_lines
                out["review_min_bytes"] = rw_bytes
                out["review_max_skip_files"] = rw_files
        return out
