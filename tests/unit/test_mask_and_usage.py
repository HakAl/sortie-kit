"""Unit tests for credential masking (mask.py) and CLI output unwrapping (usage.py)."""
from __future__ import annotations

import json
import unittest

from sortie_kit import mask, usage

MIXED = "A1b2C3d4E5f6G7h8J9k0"
PAT = "gh" + "p_" + MIXED
KEYLIKE = "s" + "k-" + "proj" + MIXED
LEFT = mask.LEFT_OUT


class MaskTests(unittest.TestCase):
    def test_masks_assignments_headers_urls_known_prefixes_and_long_runs(self) -> None:
        cases = [
            (f"api_key={MIXED} refused", f"api_key={LEFT} refused"),
            (f"Authorization: Bearer {MIXED}", f"Authorization: Bearer {LEFT}"),
            ("Set-Cookie: session=abc; HttpOnly", f"Set-Cookie: {LEFT}"),
            ("fetch https://alice:s3cr3tpass@example.invalid/x", f"fetch https://{LEFT}@example.invalid/x"),
            (f"token {PAT} expired", f"token {LEFT} expired"),
            (f"key {KEYLIKE} bad", f"key {LEFT} bad"),
            ("blob " + (MIXED + "+") * 2 + "==", f"blob {LEFT}"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(mask.mask_line(raw), expected)

    def test_masks_space_separated_secret_cli_flags(self) -> None:
        cases = [
            ("curl --password hunter2secret https://example.invalid", f"curl --password {LEFT} https://example.invalid"),
            ("tool --password alpha,SECRETTAIL99 --ok", f"tool --password {LEFT} --ok"),
            ("tool --api-key 'my secret val' --verbose", f"tool --api-key '{LEFT}' --verbose"),
            ("cli --auth-token tok123456789 --json", f"cli --auth-token {LEFT} --json"),
            ("app --client-secret=topsecret123", f"app --client-secret={LEFT}"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(mask.mask_line(raw), expected)

    def test_control_and_unseen_chars_inside_secret_drop_entire_line(self) -> None:
        # Splitting a known prefix with replacement char or ANSI escape yields differing readings -> LEFT_OUT
        self.assertEqual(mask.mask_line("key s" + "k-ab\ufffd1234567890 failed"), LEFT)
        self.assertEqual(mask.mask_line("key s" + "k-ab\x1b[31m1234567890 failed"), LEFT)
        self.assertEqual(mask.mask_line("key s" + "k-ab\u034f1234567890 failed"), LEFT)

    def test_masking_runs_before_truncation_and_tail_drops_cut_first_line(self) -> None:
        long_secret = "prefix " + "x" * 180 + " password=" + MIXED + " end"
        got = mask.mask_line(long_secret, max_len=210)
        self.assertNotIn(MIXED, got)
        raw = b"api_key=" + (MIXED * 500).encode() + b"\nreal error\n"
        self.assertEqual(mask.mask_tail(raw), ["real error"])
        self.assertEqual(mask.mask_lines("a\nb", max_lines=0), [])
        eight = [f"line {i}" for i in range(8)]
        self.assertEqual(mask.mask_lines("\n".join(eight), max_lines=None), eight)
        self.assertEqual(mask.mask_lines("abc\ndef", tail_chars=7), ["abc", "def"])
        self.assertEqual(mask.mask_lines("abc\ndef", tail_chars=6), ["def"])
        self.assertEqual(mask.mask_lines("abc\ndef", tail_chars=0), [])
        self.assertEqual(mask.mask_lines("abc\ndef", tail_chars=-2), [])
        self.assertEqual(mask.mask_lines("abcdefghij", max_line=-2), [""])
        self.assertEqual(mask.mask_lines("abcdefghij", max_line=0), [""])
        self.assertEqual(mask.mask_lines("abcdefghij", max_line=6), ["abcdef"])

    def test_export_refusals_mask_builder_paths_without_repr(self) -> None:
        from pathlib import Path
        from unittest import mock

        from sortie_kit import export
        from sortie_kit.models import Refused

        commit = "a" * 40
        deep_rel = ("a/" * 64) + "f\n" + PAT
        straddle_rel = ("a/" * 50) + "f\n" + PAT + " " + ("b/" * 15) + "end"
        git_rel = ".git/f\n" + PAT
        for label, rel, expect_cut, expect_left in (
            ("deep_path", deep_rel, True, False),
            ("straddle_cut", straddle_rel, True, True),
            ("dot_git", git_rel, False, True),
        ):
            listing = f"100644 blob {'b' * 40} 5\t{rel}\0".encode("utf-8")
            with self.subTest(case=label):
                with mock.patch.object(export, "git_run", return_value=(listing, b"")):
                    with self.assertRaises(Refused) as ctx:
                        export._parse_tree(Path("."), commit, 10.0, collect=True)
                raw_msg = str(ctx.exception)
                shown = mask.mask_line(raw_msg, max_len=300)
                val = raw_msg.split(": ", 1)[1]
                for msg in (raw_msg, shown):
                    self.assertIn("unsafe path in commit tree:", msg)
                    self.assertNotIn(PAT, msg)
                    self.assertNotIn(PAT[:8], msg)
                    self.assertNotIn("\\n", msg)
                if expect_cut:
                    self.assertEqual(len(val), 120)
                    self.assertTrue(val.endswith(mask.CUT), val)
                if expect_left:
                    self.assertIn(LEFT, raw_msg)
                    self.assertIn(LEFT, shown)

        for label, fn in (
            ("mkdir_fd", lambda n: export.mkdir_fd(-1, n)),
            ("write_file_fd", lambda n: export.write_file_fd(-1, n, b"")),
        ):
            with self.subTest(helper=label):
                with self.assertRaises(Refused) as ctx:
                    fn("bad/f\n" + PAT)
                raw_msg = str(ctx.exception)
                shown = mask.mask_line(raw_msg, max_len=300)
                for msg in (raw_msg, shown):
                    self.assertNotIn(PAT, msg)
                    self.assertNotIn("\\n", msg)
                    self.assertIn(LEFT, msg)
                with self.assertRaises(Refused) as ctx_long:
                    fn("bad/" + ("word " * 30))
                long_val = str(ctx_long.exception).split(": ", 1)[1]
                self.assertEqual(len(long_val), 120)
                self.assertTrue(long_val.endswith(mask.CUT), long_val)

        with (
            mock.patch.object(export.os, "mkdir"),
            mock.patch.object(export, "_listing", return_value=[]),
            mock.patch.object(export.os, "open", return_value=99),
            mock.patch.object(export, "_write_all"),
            mock.patch.object(export.os, "lseek"),
            mock.patch.object(export.os, "close"),
            mock.patch.object(export.os, "unlink"),
            mock.patch.object(export, "_Tree", side_effect=OSError(63, "File name too long", "f\n" + PAT)),
        ):
            with self.assertRaises(Refused) as ctx_os:
                export.export_commit(Path("."), commit, "candidate", into_fd=-1, dest_path="/nonexistent")
        os_msg = str(ctx_os.exception)
        self.assertIn("File name too long", os_msg)
        self.assertNotIn(PAT, os_msg)
        self.assertNotIn(PAT, mask.mask_line(os_msg, max_len=300))

    def test_temp_dir_remove_omits_filename_from_os_error(self) -> None:
        import stat as stat_mod
        from types import SimpleNamespace
        from unittest import mock

        from sortie_kit import temp_dir

        fake_st = SimpleNamespace(st_dev=1, st_ino=2, st_mode=stat_mod.S_IFDIR | 0o700)
        for label, exc, expected in (
            ("permission_error", PermissionError(13, "Permission denied", "f\n" + PAT), "removal failed: [Errno 13] Permission denied"),
            ("recursion_error", RecursionError("deep f\n" + PAT), "removal failed: RecursionError"),
            ("depth_limit", temp_dir._HostError(f"directories nested deeper than {temp_dir.MAX_DEPTH}"), f"removal failed: directories nested deeper than {temp_dir.MAX_DEPTH}"),
            ("cross_fs", temp_dir._HostError("directory on another filesystem encountered"), "removal failed: directory on another filesystem encountered"),
        ):
            with self.subTest(case=label):
                with (
                    mock.patch.object(temp_dir.os, "fstat", return_value=fake_st),
                    mock.patch.object(temp_dir, "_clear_dir", side_effect=exc),
                    mock.patch.object(temp_dir.os, "close"),
                ):
                    td = temp_dir.TempDir("/nonexistent/sortie-fake", 11, 12)
                    ok = td.remove(seconds=5.0)
                self.assertFalse(ok)
                self.assertIsNotNone(td.why)
                shown = mask.mask_line(td.why, max_len=300)
                for msg in (td.why, shown):
                    self.assertEqual(msg, expected)
                    self.assertNotIn(PAT, msg)
                    self.assertNotIn("\\n", msg)

        with mock.patch.object(temp_dir, "_listed", return_value=([], ["sub"])):
            with self.assertRaises(temp_dir._HostError):
                temp_dir._clear_dir(11, float("inf"), lambda: 0.0, 1, 0)
            with (
                mock.patch.object(temp_dir.os, "open", return_value=13),
                mock.patch.object(temp_dir.os, "fstat", return_value=SimpleNamespace(st_dev=99, st_ino=3, st_mode=stat_mod.S_IFDIR | 0o700)),
                mock.patch.object(temp_dir.os, "close"),
            ):
                with self.assertRaises(temp_dir._HostError):
                    temp_dir._clear_dir(11, float("inf"), lambda: 0.0, 1, 1)

    def test_make_temp_dir_keeps_host_reasons_and_hides_os_error_filename(self) -> None:
        import os as os_mod
        import stat as stat_mod
        from pathlib import Path
        from types import SimpleNamespace
        from unittest import mock

        from sortie_kit import temp_dir
        from sortie_kit.models import Refused

        good_st = SimpleNamespace(st_dev=1, st_ino=2, st_uid=os_mod.getuid(), st_mode=stat_mod.S_IFDIR | 0o700)
        bad_mode_st = SimpleNamespace(st_dev=1, st_ino=3, st_uid=os_mod.getuid(), st_mode=stat_mod.S_IFDIR | 0o755)

        # 1. base directory changed during validation
        with (
            mock.patch.object(temp_dir, "usable_bases", return_value=["/tmp"]),
            mock.patch.object(temp_dir.os, "open", return_value=10),
            mock.patch.object(temp_dir.os, "fstat", return_value=good_st),
            mock.patch.object(temp_dir, "is_guarded_parent", return_value=False),
            mock.patch.object(temp_dir.os, "close"),
        ):
            with self.assertRaises(Refused) as ctx1:
                temp_dir.make_temp_dir(Path("."))
        self.assertIn("base directory changed during validation", str(ctx1.exception))

        # 2. could not allocate unique temp name
        with (
            mock.patch.object(temp_dir, "usable_bases", return_value=["/tmp"]),
            mock.patch.object(temp_dir.os, "open", return_value=10),
            mock.patch.object(temp_dir.os, "fstat", return_value=good_st),
            mock.patch.object(temp_dir.os, "stat", return_value=good_st),
            mock.patch.object(temp_dir, "is_guarded_parent", return_value=True),
            mock.patch.object(temp_dir.os.path, "samestat", return_value=True),
            mock.patch.object(temp_dir.os, "mkdir", side_effect=FileExistsError),
            mock.patch.object(temp_dir.os, "close"),
        ):
            with self.assertRaises(Refused) as ctx2:
                temp_dir.make_temp_dir(Path("."))
        self.assertIn("could not allocate unique temp name", str(ctx2.exception))

        # 3. created directory did not match expected uid/mode/empty invariants
        with (
            mock.patch.object(temp_dir, "usable_bases", return_value=["/tmp"]),
            mock.patch.object(temp_dir.os, "open", side_effect=[10, 11]),
            mock.patch.object(temp_dir.os, "fstat", side_effect=[good_st, good_st, bad_mode_st, bad_mode_st]),
            mock.patch.object(temp_dir.os, "stat", return_value=good_st),
            mock.patch.object(temp_dir.os, "lstat", return_value=bad_mode_st),
            mock.patch.object(temp_dir, "is_guarded_parent", return_value=True),
            mock.patch.object(temp_dir.os.path, "samestat", return_value=True),
            mock.patch.object(temp_dir.os, "mkdir"),
            mock.patch.object(temp_dir.os, "rmdir"),
            mock.patch.object(temp_dir.os, "close"),
        ):
            with self.assertRaises(Refused) as ctx3:
                temp_dir.make_temp_dir(Path("."))
        self.assertIn("created directory did not match expected uid/mode/empty invariants", str(ctx3.exception))

        # 4. created path does not match opened directory
        with (
            mock.patch.object(temp_dir, "usable_bases", return_value=["/tmp"]),
            mock.patch.object(temp_dir.os, "open", side_effect=[10, 11]),
            mock.patch.object(temp_dir.os, "fstat", return_value=good_st),
            mock.patch.object(temp_dir.os, "stat", return_value=good_st),
            mock.patch.object(temp_dir.os, "lstat", return_value=bad_mode_st),
            mock.patch.object(temp_dir.os, "listdir", return_value=[]),
            mock.patch.object(temp_dir, "is_guarded_parent", return_value=True),
            mock.patch.object(temp_dir.os.path, "samestat", side_effect=[True, False, False]),
            mock.patch.object(temp_dir.os, "mkdir"),
            mock.patch.object(temp_dir.os, "close"),
        ):
            with self.assertRaises(Refused) as ctx4:
                temp_dir.make_temp_dir(Path("."))
        self.assertIn("created path does not match opened directory", str(ctx4.exception))

        # 5. real OSError with credential-bearing filename hides filename
        with (
            mock.patch.object(temp_dir, "usable_bases", return_value=["/tmp"]),
            mock.patch.object(temp_dir.os, "open", side_effect=PermissionError(13, "Permission denied", "/nonexistent/f\n" + PAT)),
        ):
            with self.assertRaises(Refused) as ctx5:
                temp_dir.make_temp_dir(Path("."))
        raw_err = str(ctx5.exception)
        shown_err = mask.mask_line(raw_err, max_len=300)
        for msg in (raw_err, shown_err):
            self.assertIn("[Errno 13] Permission denied", msg)
            self.assertNotIn(PAT, msg)
            self.assertNotIn("\\n", msg)

    def test_git_status_porcelain_uses_nul_preserves_renames_and_unquoted_paths_mask(self) -> None:
        from pathlib import Path
        from unittest import mock

        from sortie_kit import git_ops, review_phase

        pat2 = "gh" + "p_" + "Z9y8X7w6V5u4T3s2R1q0"
        nul_raw = (
            " M mod.txt\x00"
            "R  new.txt\x00old.txt\x00"
            "RM dst.txt\x00src.txt\x00"
            "C  copy.txt\x00orig.txt\x00"
            f"?? bad\n{PAT}\x00"
            f"R  dst\n{PAT}\x00src\n{pat2}\x00"
        ).encode("utf-8")
        seen_args: list[list[str]] = []

        def fake_git_run(repo: Path, args: list[str], **kw: object) -> tuple[bytes, bool]:
            seen_args.append(list(args))
            return nul_raw, False

        with (
            mock.patch.object(git_ops, "_filter_disable_pairs", return_value=[]),
            mock.patch.object(git_ops, "git_run", side_effect=fake_git_run),
        ):
            entries = git_ops.git_status_porcelain(Path("."))

        self.assertEqual(len(seen_args), 1)
        self.assertIn("-z", seen_args[0])
        self.assertEqual(
            entries,
            [
                " M mod.txt",
                "R  old.txt -> new.txt",
                "RM src.txt -> dst.txt",
                "C  orig.txt -> copy.txt",
                f"?? bad\n{PAT}",
                f"R  src\n{pat2} -> dst\n{PAT}",
            ],
        )
        for item in entries:
            masked = mask.mask_line(item, max_len=200)
            self.assertNotIn(PAT, masked)
            self.assertNotIn(pat2, masked)
            self.assertNotIn("\\n", masked)
        host_md = review_phase._host_md(
            "a" * 40, "b" * 40, entries, {"files_touched": 1, "lines_added": 1, "lines_deleted": 0}, "review-run",
        )
        self.assertNotIn(PAT, host_md)
        self.assertNotIn(pat2, host_md)
        self.assertIn(LEFT, host_md)

        # Mutation snapshots distinguish non-UTF-8 byte differences and arrow-containing renames.
        self.assertNotEqual(git_ops._parse_porcelain_z(b"?? \xfe\x00"), git_ops._parse_porcelain_z(b"?? \xff\x00"))
        self.assertNotEqual(
            git_ops._parse_porcelain_z(b"R  c\x00a -> b\x00"),
            git_ops._parse_porcelain_z(b"R  b -> c\x00a\x00"),
        )
        self.assertNotEqual(
            git_ops._parse_porcelain_z(b"R  b\x00a ->\x00"),
            git_ops._parse_porcelain_z(b"R  -> b\x00a\x00"),
        )
        self.assertEqual(
            git_ops._parse_porcelain_z(b"R  new.txt\x00old name.txt\x00"),
            ['R  "old name.txt" -> new.txt'],
        )
        import itertools as it_mod

        alpha = ("a", " ", "-", ">", '"', "\\")
        names = ["".join(p) for k in (1, 2, 3) for p in it_mod.product(alpha, repeat=k)]
        # Sampled boundary strings of len 4 plus all len 1..3 names from the 6-char alphabet.
        names.extend(("a ->", "-> a", 'a " ', '" ->'))
        quoted = {n: git_ops._quote_arrow(n) for n in names}
        lines = {f"R  {quoted[orig]} -> {quoted[new]}" for orig in names for new in names}
        self.assertEqual(len(lines), len(names) * len(names))
        arrow_secret = git_ops._parse_porcelain_z(f"R  c\x00a -> b\n{PAT}\x00".encode("utf-8"))
        masked_arrow = mask.mask_line(arrow_secret[0], max_len=200)
        self.assertNotIn(PAT, masked_arrow)
        self.assertIn(LEFT, masked_arrow)

    def test_nested_escaped_json_quotes_do_not_leak_password_tail(self) -> None:
        secret = 'pre9"TAILSECRET77'
        line = json.dumps(json.dumps({"password": secret, "error": "model gone"}))
        got = mask.mask_line(line)
        self.assertIn(LEFT, got)
        self.assertNotIn("TAILSECRET77", got)
        self.assertIn("model gone", got)


class UsageTests(unittest.TestCase):
    def test_unwrap_claude_stream_success_and_cost(self) -> None:
        stream = (
            json.dumps({"type": "assistant", "message": {"content": "working"}}) + "\n"
            + json.dumps({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "FINAL ANSWER",
                "total_cost_usd": 0.123456,
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 50,
                    "output_tokens": 25,
                    "output_tokens_details": {"thinking_tokens": 10},
                },
            }) + "\n"
        ).encode()
        res = usage.unwrap(usage.CLAUDE_STREAM, stream)
        self.assertEqual(res.answer, "FINAL ANSWER")
        self.assertIsNone(res.why)
        self.assertEqual(res.record["stated"], {"input": 100, "cache_read": 50, "output": 25, "thinking": 10})
        self.assertEqual(res.record["stated_cost_micro_usd"], 123456)

    def test_unwrap_codex_jsonl_success_and_rejects_two_turns(self) -> None:
        good = (
            json.dumps({"type": "turn.started"}) + "\n"
            + json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "DONE"}}) + "\n"
            + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 200, "cached_input_tokens": 80, "output_tokens": 40}}) + "\n"
        ).encode()
        res = usage.unwrap(usage.CODEX_JSONL, good)
        self.assertEqual(res.answer, "DONE")
        self.assertIsNone(res.why)
        self.assertEqual(res.record["stated"]["input"], 200)

        two_turns = good + good
        bad = usage.unwrap(usage.CODEX_JSONL, two_turns)
        self.assertIsNone(bad.answer)
        self.assertEqual(bad.why, "closing_twice")

    def test_unwrap_agy_json_and_duplicate_key_rejection(self) -> None:
        good = json.dumps({
            "status": "SUCCESS",
            "response": "OK",
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        }).encode()
        res = usage.unwrap(usage.AGY_JSON, good)
        self.assertEqual(res.answer, "OK")
        self.assertEqual(res.record["stated"]["total"], 15)

        dup = b'{"status":"SUCCESS","status":"SUCCESS","response":"OK"}'
        bad = usage.unwrap(usage.AGY_JSON, dup)
        self.assertIsNone(bad.answer)
        self.assertEqual(bad.why, "no_json")

        den = usage.unwrap(usage.AGY_JSON, json.dumps({
            "status": "SUCCESS", "response": "", "usage": {"input_tokens": 20, "output_tokens": 5},
            "denied_actions": [{"action": "command", "display_name": "Bash"}, {"action": PAT}],
        }).encode())
        self.assertIsNone(den.answer)
        self.assertEqual(den.why, "denied_action:command")
        self.assertEqual(den.record["stated"]["input"], 20)
        unk = usage.unwrap(usage.AGY_JSON, json.dumps({"status": "SUCCESS", "response": "", "denied_actions": [{"action": PAT}]}).encode())
        self.assertEqual(unk.why, "denied_action")
        kept = usage.unwrap(usage.AGY_JSON, json.dumps({"status": "SUCCESS", "response": "OK", "denied_actions": [{"action": "command"}]}).encode())
        self.assertEqual((kept.answer, kept.why), ("OK", None))
        for extra in ({}, {"denied_actions": []}):
            empty = usage.unwrap(usage.AGY_JSON, json.dumps({"status": "SUCCESS", "response": "", **extra}).encode())
            self.assertEqual((empty.answer, empty.why), ("", None))

    def test_codex_text_fallback_and_sum_usage(self) -> None:
        raw = b"stuff\ntokens used\n12,345\n"
        rec = usage.codex_text_usage(raw)
        self.assertEqual(rec["stated"]["total"], 12345)
        agg = usage.sum_usage([rec, {"form": "codex-text", "stated": {"total": 100}}, {"not_reported": "no_figure"}])
        self.assertEqual(agg["runs"], 3)
        self.assertEqual(agg["counted"], 2)
        self.assertEqual(agg["kinds"]["total"], 12445)

    def test_claude_observed_model_priority_masking_error_and_alias_skip(self) -> None:
        # 1. assistant.message.model first + clean single-result modelUsage companions; bracket suffix & multiple distinct ids kept.
        s1 = (
            json.dumps({"type": "system", "subtype": "init", "model": "opus"}) + "\n"
            + json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5[1m]", "usage": {"input_tokens": 10, "output_tokens": 5}}}) + "\n"
            + json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-6", "usage": {"input_tokens": 10, "output_tokens": 5}}}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK", "modelUsage": {"claude-haiku-5-5": {}}, "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n"
        ).encode()
        u1 = usage.unwrap(usage.CLAUDE_STREAM, s1, skip_models=("opus", "sonnet", "haiku"))
        self.assertEqual(u1.record.get("observed_models"), ["claude-opus-5-5[1m]", "claude-opus-5-6", "claude-haiku-5-5"])
        self.assertEqual(u1.record.get("observed_model"), "claude-opus-5-5[1m]")

        # 2. modelUsage wins over system/init when assistant only echoed alias or had no model (single-key & multi-key kept, R3-m2).
        s2 = (
            json.dumps({"type": "system", "subtype": "init", "model": "claude-haiku-5-5"}) + "\n"
            + json.dumps({"type": "assistant", "message": {"model": "opus", "usage": {"input_tokens": 10, "output_tokens": 5}}}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK", "modelUsage": {"claude-opus-5-5": {}}, "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n"
        ).encode()
        u2 = usage.unwrap(usage.CLAUDE_STREAM, s2, skip_models=("opus", "sonnet", "haiku"))
        self.assertEqual(u2.record.get("observed_models"), ["claude-opus-5-5"])

        s3 = (
            json.dumps({"type": "system", "subtype": "init", "model": "sonnet"}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK", "modelUsage": {"claude-opus-5-5": {}, "claude-haiku-5-5": {}}, "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n"
        ).encode()
        u3 = usage.unwrap(usage.CLAUDE_STREAM, s3, skip_models=("opus", "sonnet", "haiku"))
        self.assertEqual(u3.record.get("observed_models"), ["claude-opus-5-5", "claude-haiku-5-5"])

        # 3. system/init fallback used last (only when assistant and modelUsage have no valid non-alias id), never echoing an alias.
        s3_init = (
            json.dumps({"type": "system", "subtype": "init", "model": "claude-opus-5-5"}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK", "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n"
        ).encode()
        self.assertEqual(usage.unwrap(usage.CLAUDE_STREAM, s3_init, skip_models=("opus", "sonnet", "haiku")).record.get("observed_model"), "claude-opus-5-5")
        s3_alias_only = (
            json.dumps({"type": "system", "subtype": "init", "model": "opus"}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK", "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n"
        ).encode()
        self.assertNotIn("observed_model", usage.unwrap(usage.CLAUDE_STREAM, s3_alias_only, skip_models=("opus", "sonnet", "haiku")).record)

        # 4. is_error: true suppresses system/init echo, while R3-M2 keeps genuine assistant id on is_error or non-success subtype.
        s_err = (
            json.dumps({"type": "system", "subtype": "init", "model": "bogus-model-xyz"}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": "There's an issue with the selected model (bogus-model-xyz)."}) + "\n"
        ).encode()
        u_err = usage.unwrap(usage.CLAUDE_STREAM, s_err)
        self.assertEqual(u_err.why, "not_success")
        self.assertNotIn("observed_model", u_err.record)
        self.assertIn("selected model", u_err.words or "")

        for sub, is_err in (("error_max_turns", True), ("error_during_execution", False)):
            s_r3m2 = (
                json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5", "content": "working"}}) + "\n"
                + json.dumps({"type": "result", "subtype": sub, "is_error": is_err, "result": "stopped", "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n"
            ).encode()
            u_r3m2 = usage.unwrap(usage.CLAUDE_STREAM, s_r3m2, skip_models=("opus", "sonnet", "haiku"))
            self.assertEqual(u_r3m2.why, "not_success", sub)
            self.assertEqual(u_r3m2.record.get("observed_models"), ["claude-opus-5-5"], sub)

        # 5. Credential-shaped observed_model is masked at source (both complete and partial streams; R3-m4).
        fake_pat = "gh" + "p_" + "Ab3Cd4Ef5Gh6Ij7Kl8Mn9Op0Qr1St2Uv3Wx4"
        s_sec = (
            json.dumps({"type": "assistant", "message": {"model": fake_pat, "usage": {"input_tokens": 1, "output_tokens": 1}}}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK", "usage": {"input_tokens": 1, "output_tokens": 1}}) + "\n"
        ).encode()
        u_sec = usage.unwrap(usage.CLAUDE_STREAM, s_sec)
        self.assertNotIn(fake_pat, u_sec.record.get("observed_model", ""))
        self.assertIn(mask.LEFT_OUT, u_sec.record.get("observed_model", ""))
        s_sec_partial = (json.dumps({"type": "assistant", "message": {"model": fake_pat}}) + "\n").encode()
        u_sec_p = usage.unwrap(usage.CLAUDE_STREAM, s_sec_partial)
        self.assertNotIn(fake_pat, u_sec_p.record.get("observed_model", ""))
        self.assertIn(mask.LEFT_OUT, u_sec_p.record.get("observed_model", ""))
        s_alias_partial = (json.dumps({"type": "assistant", "message": {"model": "opus"}}) + "\n").encode()
        self.assertNotIn("observed_model", usage.unwrap(usage.CLAUDE_STREAM, s_alias_partial, skip_models=("opus",)).record)

        # 6. Synthetic Claude assistant error checks independently tested (error, isApiErrorMessage, <synthetic>) + non-JSON preamble & bad-UTF-8 recovery.
        for label, bad_asst in (
            ("error_field", {"type": "assistant", "error": "authentication_failed", "message": {"model": "claude-opus-5-5"}}),
            ("api_err_flag", {"type": "assistant", "isApiErrorMessage": True, "message": {"model": "claude-opus-5-5"}}),
            ("synthetic_model", {"type": "assistant", "message": {"model": "<synthetic>"}}),
        ):
            raw_b = (json.dumps(bad_asst) + "\n").encode()
            self.assertNotIn("observed_model", usage.unwrap(usage.CLAUDE_STREAM, raw_b).record, label)

        cl_preamble = (
            "Warning: stray CLI banner\n"
            + json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5", "content": "ok"}}) + "\n"
            + '{"type":"result'
        ).encode()
        u_pre = usage.unwrap(usage.CLAUDE_STREAM, cl_preamble)
        self.assertEqual(u_pre.why, "no_json")
        self.assertIsNone(u_pre.answer)
        self.assertEqual(u_pre.record.get("observed_models"), ["claude-opus-5-5"])

        # Concrete modelUsage survives a stray non-JSON preamble line, while init-only claims are rejected on bad lines or closing_not_last.
        cl_pre_mu = (
            "Warning: stray banner\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK", "modelUsage": {"claude-opus-5-5": {}}, "usage": {"input_tokens": 1, "output_tokens": 1}}) + "\n"
        ).encode()
        u_pre_mu = usage.unwrap(usage.CLAUDE_STREAM, cl_pre_mu)
        self.assertEqual(u_pre_mu.why, "no_json")
        self.assertEqual(u_pre_mu.record.get("observed_models"), ["claude-opus-5-5"])

        cl_pre_init = (
            "Warning: stray banner\n"
            + json.dumps({"type": "system", "subtype": "init", "model": "claude-opus-5-5"}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK", "usage": {"input_tokens": 1, "output_tokens": 1}}) + "\n"
        ).encode()
        u_pre_init = usage.unwrap(usage.CLAUDE_STREAM, cl_pre_init)
        self.assertEqual(u_pre_init.why, "no_json")
        self.assertNotIn("observed_model", u_pre_init.record)

        cl_not_last = (
            json.dumps({"type": "system", "subtype": "init", "model": "claude-opus-5-5"}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK", "usage": {"input_tokens": 1, "output_tokens": 1}}) + "\n"
            + json.dumps({"type": "system", "subtype": "post"}) + "\n"
        ).encode()
        u_not_last = usage.unwrap(usage.CLAUDE_STREAM, cl_not_last)
        self.assertEqual(u_not_last.why, "closing_not_last")
        self.assertNotIn("observed_model", u_not_last.record)

        # 7. Alias variants (case, [1m] suffix, opusplan) filtered out; closing_twice suppresses system/init.
        for variant in ("opus[1m]", "Opus", "OPUS[1m]", "opusplan", "opusplan[1m]"):
            s_var = (
                json.dumps({"type": "system", "subtype": "init", "model": variant}) + "\n"
                + json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK", "usage": {"input_tokens": 1, "output_tokens": 1}}) + "\n"
            ).encode()
            self.assertNotIn("observed_model", usage.unwrap(usage.CLAUDE_STREAM, s_var, skip_models=("opus", "sonnet", "haiku", "opusplan")).record, variant)

        s_dup = (
            json.dumps({"type": "system", "subtype": "init", "model": "bogus-model"}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "OK", "modelUsage": {"bogus-mu": {}}, "usage": {"input_tokens": 1, "output_tokens": 1}}) + "\n"
            + json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "boom"}) + "\n"
        ).encode()
        u_dup = usage.unwrap(usage.CLAUDE_STREAM, s_dup)
        self.assertEqual(u_dup.why, "closing_twice")
        self.assertNotIn("observed_model", u_dup.record)

        # 8. Whole-text _first_words preserves multi-line credentials intact for mask_line (matches 07f61c8 builder_error_tail behavior).
        for label, secret_msg in (
            ("cookie_cont", "Cookie: sid=aaa1;\n sess=hunterpw9"),
            ("password_nl", "password:\nhunterpw9"),
            ("auth_nl", "Authorization:\n Digest hunterpw9"),
            ("quoted_nl", 'password="abc\nhunterpw9"'),
        ):
            s_ml = (json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": secret_msg}) + "\n").encode()
            words = usage.unwrap(usage.CLAUDE_STREAM, s_ml).words
            masked = mask.mask_line(words, max_len=200)
            self.assertNotIn("hunterpw9", masked, label)
            self.assertIn(mask.LEFT_OUT, masked, label)

        # 9. Direct <synthetic> check + no_utf8 bad-line recovery preserving valid assistant observed_model.
        self.assertFalse(usage._is_claude_assistant({"type": "assistant", "message": {"model": "<synthetic>"}}))
        cl_bad_utf8 = b"\xff\xfe\n" + (json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5", "content": "ok"}}) + "\n").encode()
        u_bad_utf8 = usage.unwrap(usage.CLAUDE_STREAM, cl_bad_utf8)
        self.assertEqual(u_bad_utf8.why, "no_utf8")
        self.assertIsNone(u_bad_utf8.answer)
        self.assertEqual(u_bad_utf8.record.get("observed_models"), ["claude-opus-5-5"])
