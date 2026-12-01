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

    def test_codex_text_fallback_and_sum_usage(self) -> None:
        raw = b"stuff\ntokens used\n12,345\n"
        rec = usage.codex_text_usage(raw)
        self.assertEqual(rec["stated"]["total"], 12345)
        agg = usage.sum_usage([rec, {"form": "codex-text", "stated": {"total": 100}}, {"not_reported": "no_figure"}])
        self.assertEqual(agg["runs"], 3)
        self.assertEqual(agg["counted"], 2)
        self.assertEqual(agg["kinds"]["total"], 12445)
