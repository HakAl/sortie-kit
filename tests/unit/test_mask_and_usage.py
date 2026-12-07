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
            ('"--password "foo --token "hunter2secret', f'"--password "foo --token "{LEFT}'),
            ("args: '--password 'x --api-key 'hunter2secret'", f"args: '--password 'x --api-key '{LEFT}'"),
            ("error: '--password ' must not be empty", "error: '--password ' must not be empty"),
            ('R  b -> "--password hunter2xyz"', f'R b -> "--password {LEFT}"'),
            ("'--token secret99'", f"'--token {LEFT}'"),
            ("foo--password visible", "foo--password visible"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(mask.mask_line(raw), expected)

    def test_quoted_flag_differential_never_less_masked_than_v2(self) -> None:
        """Differential check vs pinned v2 FLAG_SECRET without QUOTED_FLAG_SECRET.

        "Less masked" is decided by three checks on every generated input:
        1. Atomic structural refinement: replace LEFT_OUT with atomic sentinel NUL
           in both `old` and `new`, split `new` on NUL into literal fragments, and
           require `.*`-joined fragments to fullmatch `old`. Every literal span kept
           by `new` must appear in `old` in order without matching inside an old
           placeholder, so `new` only replaces additional spans of `old` with LEFT_OUT.
        2. Sentinel preservation: any secret sentinel absent from `old` stays absent
           from `new`.
        3. Two-line monotonicity: under `mask_lines(line + "\\nfollowSecret99")`,
           both lines must satisfy atomic structural refinement and `followSecret99`
           must remain absent whenever `old` hid it (including control/unseen chars).
        """
        import itertools as it_mod
        import re as re_mod
        from unittest import mock

        from sortie_kit import git_ops

        v2_flag_secret = re_mod.compile(r"(?i)(?:^|(?<=\s))--[a-z0-9_-]*" + mask.SECRET_NAME + r"\s+")
        never_match = re_mod.compile(r"(?!)(x)")

        def is_at_least_as_masked(old: str, new: str) -> bool:
            if "\x00" in old or "\x00" in new:
                return False
            old_tok = old.replace(LEFT, "\x00")
            new_tok = new.replace(LEFT, "\x00")
            pat = ".*".join(re_mod.escape(part) for part in new_tok.split("\x00"))
            return re_mod.fullmatch(pat, old_tok, re_mod.DOTALL) is not None

        # Verify atomic placeholder behavior directly.
        self.assertFalse(is_at_least_as_masked(LEFT, LEFT + "t]"))
        self.assertFalse(is_at_least_as_masked(LEFT, LEFT + "out]"))

        explicit = [
            'R  b -> "--password hunter2xyz"',
            "'--token secret99'",
            '"--password "foo --token "hunter2secret',
            "args: '--password 'x --api-key 'hunter2secret'",
            "error: '--password ' must not be empty",
            'error: "--password " must not be empty',
            '"--token x://u:sec"ret@host',
            '"--password --token',
            '"--password --token hunter2secret"',
            '"--password --token "hunter2secret"',
            "'--password \"x' --token 'hunter2secret'",
            '"--password \'x" --token "hunter2secret"',
            "'cmd \"--password 'foo --token 'hunter2secret'",
            '"\ufffd--token secret99"',
            '"\u034f--token secret99"',
            '"\x1b[31m--token secret99"',
            '"--tok\u034fen secret99"',
            '"--tok\x1b[31men secret99"',
        ]
        corpus: list[str] = list(explicit)
        for prefix, f1, sep1, val1, mid, f2, sep2, val2 in it_mod.product(
            ("", "R  b -> ", "args: ", '"', "'"),
            ("--password", "--token"),
            (" ", "  ", ' "', " '", '" ', "' "),
            ("", "valA111", 'valA111"', "valA111'", "foo"),
            ("", " ", '" ', "' "),
            ("", "--api-key"),
            (" ", ' "', " '"),
            ("valB222", 'valB222"', "valB222'"),
        ):
            if not f2 and (sep2 != " " or val2 != "valB222"):
                continue
            tail = (f2 + sep2 + val2) if f2 else ""
            corpus.append(f"{prefix}{f1}{sep1}{val1}{mid}{tail}")
        for base in (
            "--password valA111",
            "--token valA111 --api-key valB222",
            "--password  --token valB222",
            '--password "valA111" --token "valB222"',
            "--password 'valA111' --token 'valB222'",
        ):
            corpus.append(f'"{base}"')
            corpus.append(f"'{base}'")
            corpus.append(f'"\ufffd{base}"')
            corpus.append(f"'\u034f{base}'")

        sentinels = ("valA111", "valB222", "hunter2secret", "hunter2xyz", "secret99", "followSecret99")
        more_masked = 0
        with (
            mock.patch.object(mask, "FLAG_SECRET", v2_flag_secret),
            mock.patch.object(mask, "QUOTED_FLAG_SECRET", never_match),
        ):
            v2_line_out = [mask.mask_line(s) for s in corpus]
            v2_next_out = [mask.mask_lines(s + "\nfollowSecret99") for s in corpus]

        for raw, old, old_lines in zip(corpus, v2_line_out, v2_next_out):
            new = mask.mask_line(raw)
            self.assertTrue(
                is_at_least_as_masked(old, new),
                f"less masked on {raw!r}: v2={old!r}, new={new!r}",
            )
            for tok in sentinels:
                if tok in raw and tok not in old:
                    self.assertNotIn(tok, new, f"sentinel {tok!r} leaked on {raw!r}")
            if new != old:
                more_masked += 1

            new_lines = mask.mask_lines(raw + "\nfollowSecret99")
            self.assertEqual(len(new_lines), len(old_lines), f"line count changed on {raw!r}")
            for old_l, new_l in zip(old_lines, new_lines):
                self.assertTrue(
                    is_at_least_as_masked(old_l, new_l),
                    f"two-line less masked on {raw!r}: v2={old_lines!r}, new={new_lines!r}",
                )
            if "followSecret99" not in "\n".join(old_lines):
                self.assertNotIn("followSecret99", "\n".join(new_lines), f"dangling regression on {raw!r}")

        self.assertGreater(more_masked, 0)
        self.assertEqual(
            mask.mask_line("error: '--password ' must not be empty"),
            v2_line_out[explicit.index("error: '--password ' must not be empty")],
        )
        # Control/unseen char right before quote-prefixed flag keeps v2 fail-closed two-line hiding.
        for ctrl in ("\ufffd", "\u034f", "\x1b[31m"):
            self.assertEqual(mask.mask_lines(f'"{ctrl}--token sample"\nfollowSecret99'), [LEFT, LEFT])
        # Control/unseen char inside quote-prefixed flag name also fails closed.
        self.assertEqual(mask.mask_lines('"--tok\u034fen sample"\nfollowSecret99'), [LEFT, LEFT])

        # End-to-end porcelain rename carrying a quote-prefixed flag filename.
        renamed = git_ops._parse_porcelain_z(b"R  --password hunter2xyz\x00b\x00")
        self.assertEqual(renamed, ['R  b -> "--password hunter2xyz"'])
        self.assertEqual(mask.mask_line(renamed[0]), f'R b -> "--password {LEFT}"')

    def test_double_mask_collapses_out_residue_without_showing_more_than_v2(self) -> None:
        """Collapsing ' out]' after [left out] fixes double-mask residue and stays >= v2."""
        import itertools as it_mod
        import re as re_mod

        # Observed line: double-masking equals single-masking.
        raw_where = "candidate/scripts/se-key:93; existing guard tests pass"
        once = mask.mask_line(raw_where)
        self.assertEqual(once, f"candidate/scripts/se-key:{LEFT} existing guard tests pass")
        self.assertEqual(mask.mask_line(once), once)
        self.assertNotIn(f"{LEFT} out]", mask.mask_line(once))

        # Same through FLAG_SECRET, QUOTED_FLAG_SECRET, and quoted values.
        for raw, expected in (
            ("cmd --password hunter2 --ok", f"cmd --password {LEFT} --ok"),
            ("cmd --api-key valA111", f"cmd --api-key {LEFT}"),
            ('R b -> "--password hunter2"', f'R b -> "--password {LEFT}"'),
            ('api_key="my secret" ok', f'api_key="{LEFT}" ok'),
            ('cmd --api-key "my secret" --ok', f'cmd --api-key "{LEFT}" --ok'),
            ('Authorization: "my secret" ok', f'Authorization: "{LEFT}" ok'),
        ):
            m1 = mask.mask_line(raw)
            self.assertEqual(m1, expected, raw)
            self.assertEqual(mask.mask_line(m1), m1, raw)

        # Collapsing after _read_line keeps v2 fail-closed control-char disagreement intact.
        for raw in (
            "password=s" + "k-1234567890ab\x1b[31mout]\ufffd",
            "\tDEMO42\x1b[31mCookie: ; out]",
        ):
            self.assertEqual(mask.mask_lines(raw + "\nfollowSecret99"), [LEFT, LEFT], raw)
        # Control-char line whose readings agree still collapses ' out]' at _read_line's second return.
        ctrl_line = f"\x1b[1mWARN\x1b[0m: candidate/scripts/se-key:{LEFT} existing"
        self.assertEqual(mask.mask_line(ctrl_line), f"WARN: candidate/scripts/se-key:{LEFT} existing")

        def v2_read_line(line: str) -> tuple[str, bool]:
            kinds = mask.PLACE.findall(line)
            if not kinds:
                out, dangles, _ = mask._masked(line)
                return out, dangles
            if len(kinds) > mask.PARTS or (len(line) << min(len(kinds), mask.PARTS)) > mask.WORK:
                return LEFT, True
            parts = mask.PLACE.split(line)
            shown = tuple("" if kind == mask.PARTED else " " for kind in kinds)
            seen: set[str] = set()
            seen_base: set[str] = set()
            chosen, dangles = LEFT, False
            for gaps in it_mod.product(("", " "), repeat=len(kinds)):
                joined = parts[0] + "".join(gap + part for gap, part in zip(gaps, parts[1:]))
                reading, d, base = mask._masked(joined)
                dangles = dangles or d
                seen.add("".join(reading.split()))
                seen_base.add("".join(base.split()))
                if gaps == shown:
                    chosen = reading
                if len(seen) > 1 or len(seen_base) > 1:
                    return LEFT, True
            return chosen, dangles

        def strip_out_tail(s: str) -> str:
            return re_mod.sub(re_mod.escape(LEFT) + r"(?: out\])+", LEFT, s)

        def is_at_least_as_masked(a: str, b: str) -> bool:
            if "\x00" in a or "\x00" in b:
                return False
            at = a.replace(LEFT, "\x00")
            bt = b.replace(LEFT, "\x00")
            pat = ".*".join(re_mod.escape(p) for p in bt.split("\x00"))
            return re_mod.fullmatch(pat, at, re_mod.DOTALL) is not None

        heads = (
            "se-key:", "api_key=", "password:", "Authorization: ", "Authorization: Bearer ",
            "Set-Cookie: ", 'Cookie: Authorization: "a" ', "--password ", '"--password ',
            "'--token ", "Bearer ", "https://",
        )
        vals = (
            "valA111", LEFT, f"{LEFT} valB222", f'"{LEFT}"', f'"{LEFT} valB222"',
            "u:valA111@host", "s" + f"k-proj{MIXED}", f"a\x1b[31m{LEFT}", f"\ufffd{LEFT}",
        )
        tails = ("", " --token valB222", f" api_key={LEFT}", " password=", " existing tests pass")
        corpus = [h + v + t for h, v, t in it_mod.product(heads, vals, tails)]
        corpus.extend((
            raw_where, once, 'Cookie: Authorization: "a" password=', f"--password {LEFT} --ok",
            f'"--password {LEFT}"', f"a {LEFT} {LEFT} b", f'api_key="{LEFT}',
            f"api_key=[le\x1b[0mft out]", ";Cookie: Proxy-Authorization: '--password '--token ",
            (f"{LEFT} " * 20) + "DEMO42",
        ))

        for raw in corpus:
            placed = mask._placed(mask._marked(raw))
            old, old_dangles = v2_read_line(placed) if placed else ("", False)
            m1 = mask.mask_line(raw)
            self.assertIn(m1, (old, strip_out_tail(old)), f"unexpected diff on {raw!r}: v2={old!r}, new={m1!r}")
            if old_dangles:
                self.assertNotIn("followSecret99", "\n".join(mask.mask_lines(raw + "\nfollowSecret99")), raw)
            m2 = mask.mask_line(m1)
            self.assertTrue(
                is_at_least_as_masked(m1, m2),
                f"second pass showed more text on {raw!r}: m1={m1!r}, m2={m2!r}",
            )

    def test_mask_lines_hides_yaml_block_scalar_and_never_less_masked_than_v2(self) -> None:
        """YAML block scalars under secret keys hide indented body lines and stay >= v2."""
        from unittest import mock

        # Required indicators (|, >, |-, >-) plus chomping/indent/comment variants and dedent stop.
        for indicator in ("|", ">", "|-", ">-", "|+", ">+", "|2", "|-2", "|2-", ">- # note"):
            with self.subTest(indicator=indicator):
                raw = f"password: {indicator}\n  hunter2secret\n  secondSecret\nother: visible"
                got = mask.mask_lines(raw)
                self.assertNotIn("hunter2secret", "\n".join(got))
                self.assertNotIn("secondSecret", "\n".join(got))
                self.assertEqual(got[1:], [LEFT, LEFT, "other: visible"])
                self.assertEqual(mask.mask_lines("\n".join(got)), got)

        # Nested indent, blank lines inside scalar, tabs, ANSI colors, list item, back-to-back, and >max_lines.
        for label, raw, expected in (
            (
                "nested_blank_lines",
                "env:\n  api_key: |-\n    secretLine1\n\n    secretLine2\n  other: visible",
                ["env:", f"api_key: {LEFT}", LEFT, LEFT, "other: visible"],
            ),
            (
                "tab_indented_body",
                "password: |\n\thunter2secret\nother: visible",
                [f"password: {LEFT}", LEFT, "other: visible"],
            ),
            (
                "ansi_colored_yaml",
                "\x1b[32m  password: |\x1b[0m\n\x1b[33m    hunter2secret\x1b[0m\n\x1b[32m  other: visible\x1b[0m",
                [f"password: {LEFT}", LEFT, "other: visible"],
            ),
            (
                "control_char_in_key",
                "pass\x1b[31mword: |\n  hunter2secret\nother: visible",
                [LEFT, LEFT, "other: visible"],
            ),
            (
                "nonprintable_before_indent",
                "password: |\n\x07  hunter2secret\nother: visible",
                [f"password: {LEFT}", LEFT, "other: visible"],
            ),
            (
                "list_item_and_next_item",
                "- password: >-\n    hunter2secret\n- other: visible",
                [f"- password: {LEFT}", LEFT, "- other: visible"],
            ),
            (
                "back_to_back_scalars",
                "password: |\n  sec1\napi_key: >-\n  sec2\nother: visible",
                [f"password: {LEFT}", LEFT, f"api_key: {LEFT}", LEFT, "other: visible"],
            ),
            (
                "dangling_inside_scalar_preserves_hide_next",
                "password: |\n  api_key=\nother: visible",
                [f"password: {LEFT}", LEFT, LEFT],
            ),
            (
                "authorization_block_scalar",
                "Authorization: |\n  Bearer secretTok99\nother: visible",
                [f"Authorization: {LEFT}", LEFT, "other: visible"],
            ),
            (
                "long_scalar_exceeding_max_lines",
                "password: |\n" + "".join(f"  lineSec{i}\n" for i in range(8)) + "other: visible",
                [LEFT, LEFT, LEFT, LEFT, LEFT, "other: visible"],
            ),
            (
                "anchor_and_tag_headers",
                "password: &ref |-\n  secAnchor\napi_key: !!str >\n  secTag\nother: visible",
                ["password: &ref |-", LEFT, f"api_key: {LEFT} >", LEFT, "other: visible"],
            ),
            (
                "comment_line_not_yaml_block",
                "# password: |\n  status: visible",
                [f"# password: {LEFT}", "status: visible"],
            ),
            (
                "non_secret_yaml_unchanged",
                "description: |\n  plain text\nother: visible",
                ["description: |", "plain text", "other: visible"],
            ),
            (
                "shell_pipe_not_yaml_block",
                "password: | grep foo\n  indented_ok",
                [f"password: {LEFT} grep foo", "indented_ok"],
            ),
            (
                "redirect_not_yaml_block",
                "password: >out.txt\n  indented_ok",
                [f"password: {LEFT}", "indented_ok"],
            ),
        ):
            with self.subTest(case=label):
                got = mask.mask_lines(raw)
                self.assertEqual(got, expected, label)
                self.assertEqual(mask.mask_lines("\n".join(got)), got, label)

        # Differential check against v2 (with _is_yaml_block disabled): no line is less masked than v2,
        # and every line that is more masked is strictly an indented body line under a secret block scalar.
        docs = [
            ("yaml_pipe", [f"password: {LEFT}", LEFT, "other: ok"], "password: |\n  valSecret1\nother: ok"),
            ("yaml_gt", [f"token: {LEFT}", LEFT, "other: ok"], "token: >\n  valSecret1\nother: ok"),
            ("yaml_pipe_minus", [f"api_key: {LEFT}", LEFT, LEFT, "other: ok"], "  api_key: |-\n    valSecret1\n    valSecret2\n  other: ok"),
            ("yaml_gt_minus", [f"client_secret: {LEFT}", LEFT, LEFT, "other: ok"], "  client_secret: >-\n    valSecret1\n\n    valSecret2\n  other: ok"),
            ("yaml_quoted_key", [f'"password": {LEFT}', LEFT, "other: ok"], '"password": |\n  valSecret1\nother: ok'),
            ("yaml_auth", [f"Authorization: {LEFT}", LEFT, "other: ok"], "Authorization: |-\n  valSecret1\nother: ok"),
            ("yaml_cookie", [f"cookie: {LEFT}", LEFT, "other: ok"], "cookie: >\n  valSecret1\nother: ok"),
            ("yaml_anchor", ["password: &ref |-", LEFT, "other: ok"], "password: &ref |-\n  valSecret1\nother: ok"),
            ("yaml_tag", [f"password: {LEFT} >", LEFT, "other: ok"], "password: !!str >\n  valSecret1\nother: ok"),
            ("yaml_comment", None, "# password: |\n  plainText\nother: ok"),
            ("yaml_non_secret", None, "title: |\n  plainText\nother: ok"),
            ("yaml_same_indent", None, "password: |\nother: ok"),
            ("yaml_dedented", None, "  password: |\nother: ok"),
            ("yaml_trailing_cmd", None, "password: | cat\n  plainText"),
            ("yaml_trailing_text", None, "password: >-foo\n  plainText"),
            ("yaml_zero_indent", None, "password: |0\n  plainText"),
            ("equals_not_yaml", None, "password = |\n  plainText"),
            ("plain_json", None, '{\n  "api_key": "valSecret1",\n  "other": "ok"\n}'),
            ("dangling_bare", None, "api_key=\n  valSecret1\nother: ok"),
            ("cli_flag", None, "cmd --password valSecret1\n  indented_ok"),
            ("normal_log", None, "step 1: ok\n  detail: ok\nstep 2: done"),
        ]
        more_masked_labels: list[str] = []
        for label, expected_new, doc in docs:
            with mock.patch.object(mask, "_is_yaml_block", return_value=False):
                old = mask.mask_lines(doc, max_lines=None, max_total=None)
            new = mask.mask_lines(doc, max_lines=None, max_total=None)
            self.assertEqual(len(new), len(old), label)
            changed = False
            for old_l, new_l in zip(old, new):
                if new_l != old_l:
                    self.assertEqual(new_l, LEFT, f"less masked on {label}: v2={old_l!r}, new={new_l!r}")
                    changed = True
            if changed:
                more_masked_labels.append(label)
            if expected_new is not None:
                self.assertEqual(new, expected_new, label)
                self.assertTrue(changed, label)
            else:
                self.assertEqual(new, old, label)
        self.assertEqual(
            more_masked_labels,
            [
                "yaml_pipe", "yaml_gt", "yaml_pipe_minus", "yaml_gt_minus",
                "yaml_quoted_key", "yaml_auth", "yaml_cookie", "yaml_anchor", "yaml_tag",
            ],
        )

        # Anchor + tag together still matches under {0,2}, and repeated &/! prefixes stay linear.
        import time as time_mod

        self.assertEqual(
            mask.mask_lines("password: &ref !!str |-\n  secBoth\nother: ok"),
            ["password: &ref !!str |-", LEFT, "other: ok"],
        )
        for prefix, count, suffix in (
            ("&password: ", 9000, "|X"),
            ("!password: ", 9000, "|X"),
            ("key:&", 12000, " |X"),
            ("key:!", 12000, " |X"),
            ('key":&', 12000, " |X"),
        ):
            raw = prefix * count + suffix
            t0 = time_mod.monotonic()
            out = mask.mask_lines(raw)
            elapsed = time_mod.monotonic() - t0
            self.assertEqual(len(out), 1, prefix)
            self.assertLess(elapsed, 2.0, f"YAML_BLOCK backtracked on {prefix!r} ({elapsed:.2f}s)")

    def test_control_and_unseen_chars_inside_secret_drop_entire_line(self) -> None:
        # Splitting a known prefix with replacement char or ANSI escape yields differing readings -> LEFT_OUT
        self.assertEqual(mask.mask_line("key s" + "k-ab\ufffd1234567890 failed"), LEFT)
        self.assertEqual(mask.mask_line("key s" + "k-ab\x1b[31m1234567890 failed"), LEFT)
        self.assertEqual(mask.mask_line("key s" + "k-ab\u034f1234567890 failed"), LEFT)

    def test_masking_runs_before_truncation_and_tail_drops_cut_first_line(self) -> None:
        long_secret = "prefix " + "x" * 180 + " password=" + MIXED + " end"
        got = mask.mask_line(long_secret, max_len=210)
        self.assertNotIn(MIXED, got)
        # When drop_first triggers at >= TAIL bytes, the dropped prefix is unknown so the first shown line is hidden.
        raw = b"api_key=" + (MIXED * 500).encode() + b"\nreal error\n"
        self.assertEqual(mask.mask_tail(raw), [LEFT])
        self.assertEqual(mask.mask_tail(raw + b"second line\n"), [LEFT, "second line"])
        self.assertEqual(mask.mask_lines("a\nb", max_lines=0), [])
        eight = [f"line {i}" for i in range(8)]
        self.assertEqual(mask.mask_lines("\n".join(eight), max_lines=None), eight)
        self.assertEqual(mask.mask_lines("abc\ndef", tail_chars=7), ["abc", "def"])
        self.assertEqual(mask.mask_lines("abc\ndef", tail_chars=6), [LEFT])
        self.assertEqual(mask.mask_lines("abc\ndef", tail_chars=0), [])
        self.assertEqual(mask.mask_lines("abc\ndef", tail_chars=-2), [])
        self.assertEqual(mask.mask_lines("abcdefghij", max_line=-2), [""])
        self.assertEqual(mask.mask_lines("abcdefghij", max_line=0), [""])
        self.assertEqual(mask.mask_lines("abcdefghij", max_line=6), ["abcdef"])

    def test_mask_lines_hides_value_on_next_line_after_bare_secret_head(self) -> None:
        hide_cases = (
            ("crlf_assigned", "api_key=\r\nhunter2secret", "hunter2secret"),
            ("blank_line_indented", "password:\n\n  hunter2", "hunter2"),
            ("authorization_header", "Authorization:\nabc", "abc"),
            ("authorization_bearer", "Authorization: Bearer\nabc", "abc"),
            ("authorization_bearer_quote", 'Authorization: Bearer "\nabc', "abc"),
            ("cookie_header", "Set-Cookie:\nabc", "abc"),
            ("flag_backslash", "--token \\\nabc123", "abc123"),
            ("flag_bare", "--token\nabc123", "abc123"),
            ("opening_quote", 'api_key="\nhunter2', "hunter2"),
            ("ansi_after_sep", "api_key=\x1b[31m\nhunter2secret", "hunter2secret"),
            ("unseen_after_sep", "api_key=\u034f\nhunter2secret", "hunter2secret"),
            ("ansi_inside_name", "pass\x1b[0mword=\nhunter2secret", "hunter2secret"),
            ("over_parts_mixed", "x\x1b[0m" * 9 + "foo\x1b[0m--pass\x1b[0mword\nabc123", "abc123"),
        )
        for label, raw, secret in hide_cases:
            with self.subTest(case=label):
                got = mask.mask_lines(raw)
                joined = "\n".join(got)
                self.assertNotIn(secret, joined)
                self.assertEqual(got[-1], LEFT)

        # Consecutive bare heads chain; ordinary and already-valued lines are unchanged.
        self.assertEqual(mask.mask_lines("api_key=\nhunter2\nnormal line"), ["api_key=", LEFT, "normal line"])
        self.assertEqual(
            mask.mask_lines("api_key=\npassword=\ntoken=\nabc"),
            ["api_key=", LEFT, LEFT, LEFT],
        )
        self.assertEqual(mask.mask_lines("api_key=abc\nnext line"), [f"api_key={LEFT}", "next line"])
        self.assertEqual(mask.mask_lines('api_key=""\nnext line'), [f'api_key="{LEFT}"', "next line"])
        self.assertEqual(mask.mask_lines('password="token="\nnext line'), [f'password="{LEFT}"', "next line"])
        self.assertEqual(mask.mask_lines("Authorization: Bearer token\nnext line"), [f"Authorization: Bearer {LEFT}", "next line"])
        self.assertEqual(mask.mask_lines("api_key=\\\\\nnext line"), [f"api_key={LEFT}", "next line"])
        self.assertEqual(mask.mask_lines("the key is\nhere"), ["the key is", "here"])
        self.assertEqual(mask.mask_line("api_key="), "api_key=")
        # Diverged control reading fails closed to dangling on the following line.
        self.assertEqual(mask.mask_lines("key s" + "k-ab\x1b[31m1234567890 failed\nnext line"), [LEFT, LEFT])

        # Preceding bare head across max_lines / tail_chars / mask_tail boundaries still hides the first kept line.
        self.assertEqual(
            mask.mask_lines("api_key=\nhunter2\nok1\nok2\nok3", max_lines=4),
            [LEFT, "ok1", "ok2", "ok3"],
        )
        self.assertEqual(
            mask.mask_lines("api_key=\npassword=\ntoken=\nabc", max_lines=2),
            [LEFT, LEFT],
        )
        self.assertEqual(mask.mask_lines("api_key=\nhunter2secret", max_total=12), [LEFT])
        self.assertEqual(mask.mask_lines("api_key=\nabc", tail_chars=10), [LEFT])

        # Also applies through mask_tail, and every drop_first (>= TAIL) hides the first shown line across cuts.
        tail = mask.mask_tail(b"api_key=\r\nhunter2secret\n")
        self.assertNotIn("hunter2secret", "\n".join(tail))
        self.assertEqual(tail, ["api_key=", LEFT])
        cut_tail = mask.mask_tail(b"x" * mask.TAIL + b"api_key=\nhunter2secret\n")
        self.assertEqual(cut_tail, [LEFT])
        for label, tail_piece, extra_prefix in (
            ("cr_lf_split", b"\nhunter2secret\n", b"api_key=\r"),
            ("blank_line", b"   \nhunter2secret\n", b"api_key=\n"),
            ("mid_flag", b"ken\nhunter2secret\n", b"--to"),
        ):
            filler = b"ok\n" * 2
            pad_tail = b"z" * (mask.TAIL - len(tail_piece) - len(filler))
            exact_tail = tail_piece + filler + pad_tail
            self.assertEqual(len(exact_tail), mask.TAIL)
            above_tail = extra_prefix + exact_tail
            for size_label, buf in (("exact_tail", exact_tail), ("above_tail", above_tail)):
                with self.subTest(cut=label, size=size_label):
                    got_t = mask.mask_tail(buf)
                    self.assertNotIn("hunter2secret", "\n".join(got_t))
                    self.assertEqual(got_t[0], LEFT)
                    self.assertEqual(got_t[1:3], ["ok", "ok"])

        # An 8 KiB cut inside an OSC sequence holding a single LF hides the value on the following line.
        for pad, fill_len in ((0, 8175), (30, 8175), (0, 8173)):
            raw_osc = (b"p" * pad) + b"Authorization: \x1b]0;\n\x07myshortsecret\n" + (b"x" * fill_len) + b"\n"
            with self.subTest(osc_pad=pad, osc_fill=fill_len):
                got_osc = mask.mask_tail(raw_osc)
                self.assertNotIn("myshortsecret", "\n".join(got_osc))
                self.assertEqual(got_osc, [LEFT, LEFT])

        # Preceding line above WORK fails closed to dangling without reading it, and empty placed skips lookback.
        self.assertEqual(mask.mask_lines("a" * (mask.WORK + 1) + "\nnext line", max_lines=1), [LEFT])
        self.assertEqual(mask.mask_lines("\n" * 20000, tail_chars=12000), [])
        # When max_lines trims past a dropped first line, its ordinary lookback overrides drop_first;
        # a dangling lookback line still hides the first kept line.
        self.assertEqual(mask.mask_lines("drop\nordinary\nkeep me", drop_first=True, max_lines=1), ["keep me"])
        self.assertEqual(mask.mask_lines("drop\napi_key=\nhunter2secret", drop_first=True, max_lines=1), [LEFT])
        self.assertEqual(mask.mask_lines("drop\n--token\nhunter2secret", drop_first=True, max_lines=1), [LEFT])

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
