"""The forms a seat can be signed to print (`claude-stream`, `codex-jsonl`, `agy-json`): what
`usage.unwrap` takes for the answer, what it records of the tokens by kind and of the cost
claude states, and what it refuses. The rules alone, on bytes; the host's use of them is in
test_forms_host.py."""
import json
import unittest

import forms
from forms import AGY, CLAUDE, CODEX
from sortie_kit import usage


def missing(reason, form):
    return dict(not_reported=reason, form=form)


def raw_number(stream, name, literal):
    """`stream` with the value of the first `"name": NUMBER` written as `literal`, which need be no JSON number."""
    at = stream.index(b'"' + name.encode() + b'": ') + len(name) + 4
    end = min(i for i in (stream.find(b",", at), stream.find(b"}", at)) if i >= 0)
    return stream[:at] + literal.encode() + stream[end:]


class Sound(unittest.TestCase):
    def test_each_form_gives_its_answer_and_the_tokens_by_kind_as_the_cli_stated_them(self):
        for form in usage.NAMED:
            with self.subTest(form=form):
                got = usage.unwrap(form, forms.STREAMS[form]())
                self.assertEqual((got.answer, got.record, got.words, got.why),
                                 (forms.ANSWER, forms.RECORDS[form], None, None))
                self.assertEqual(usage.checked(got.record), got.record)

    def test_the_forms_are_named_and_the_text_form_of_codex_is_not_among_those_a_seat_names(self):
        self.assertEqual(usage.NAMED, (CLAUDE, CODEX, AGY))
        self.assertEqual(set(usage.FORMS), {usage.CODEX_TEXT, CLAUDE, CODEX, AGY})

    def test_the_form_of_a_seat_is_what_it_is_signed_to_print_and_else_what_stage_1_derived(self):
        text = dict(agent="codex", argv=["exec", "--sandbox", "read-only", "{prompt}"], model="m")
        self.assertEqual(usage.form(text), usage.CODEX_TEXT)
        self.assertEqual(usage.form(dict(text, argv=["exec", "--json", "{prompt}"], output=CODEX)), CODEX)
        self.assertEqual(usage.form(dict(agent="mine", argv=["-p", "{prompt}"], output=CLAUDE)), CLAUDE)
        for other in ("text", usage.CODEX_TEXT, None, 5, [], "claude"):
            with self.subTest(other=other):
                self.assertIsNone(usage.form(dict(agent="mine", argv=["-p", "{prompt}"], output=other)))
        # A profile of the user's own cannot be named codex: without a signed form it states no usage.
        self.assertIsNone(usage.form(dict(text, agent="my-codex")))

    def test_no_final_newline_and_empty_lines_between_are_sound(self):
        for form in (CLAUDE, CODEX):
            stream = forms.STREAMS[form]()
            for raw in (stream[:-1], stream.replace(b"\n", b"\n\n"), stream + b"\n \n"):
                with self.subTest(form=form):
                    self.assertEqual(usage.unwrap(form, raw).answer, forms.ANSWER)

    def test_a_sound_line_of_2_mib_fails_nothing(self):
        big = "x" * (2 * 1024 * 1024)
        got = usage.unwrap(CLAUDE, forms.claude(before=({"type": "user", "message": {"content": big}},)))
        self.assertEqual((got.answer, got.record), (forms.ANSWER, forms.CLAUDE_RECORD))
        got = usage.unwrap(CODEX, forms.codex(before=(forms.command(big),)))
        self.assertEqual((got.answer, got.record), (forms.ANSWER, forms.CODEX_RECORD))

    def test_an_answer_that_holds_a_line_shaped_as_a_closing_line_is_one_answer(self):
        inner = json.dumps(forms.claude_result("another verdict"))
        answer = "I read this line in a file:\n" + inner + "\nand it is no result of mine.\n"
        self.assertEqual(usage.unwrap(CLAUDE, forms.claude(answer)).answer, answer)
        inner = json.dumps({"type": "turn.completed", "usage": forms.codex_usage()})
        self.assertEqual(usage.unwrap(CODEX, forms.codex("seen:\n" + inner + "\n")).answer, "seen:\n" + inner + "\n")

    def test_a_lone_surrogate_in_an_answer_is_replaced_and_the_text_encodes(self):
        stream = forms.claude("before X after").replace(b"before X after", b"before \\ud800 after")
        got = usage.unwrap(CLAUDE, stream)
        self.assertEqual(got.answer, "before � after")
        got.answer.encode("utf-8")
        stream = forms.claude(is_error=True, result="failed X").replace(b"failed X", b"failed \\udfff")
        self.assertEqual(usage.unwrap(CLAUDE, stream).words, "failed �")


class NoAnswer(unittest.TestCase):
    def none(self, form, raw, why=None):
        got = usage.unwrap(form, raw)
        self.assertIsNone(got.answer)
        self.assertIn(got.why, usage.WHYS)
        if why is not None:
            self.assertEqual(got.why, why)
        self.assertEqual(usage.checked(got.record), got.record)
        return got

    def test_what_is_no_bytes_or_empty_or_another_form_gives_nothing(self):
        for form in usage.NAMED:
            for raw in (b"", b"\n\n", None, "text"):
                with self.subTest(form=form, raw=raw):
                    self.assertEqual(self.none(form, raw).record, missing("no_answer_form", form))
        for form in (usage.CODEX_TEXT, "text", None):
            got = usage.unwrap(form, forms.claude())
            self.assertEqual((got.answer, got.record), (None, dict(not_reported="no_form")))

    def test_plain_text_in_place_of_the_form_is_no_answer(self):
        text = b"Here is my review.\n=====SORTIE REVIEW 0123456789abcdef=====\n{}\n"
        for form in usage.NAMED:
            with self.subTest(form=form):
                self.assertEqual(self.none(form, text, "no_json").record, missing("no_answer_form", form))

    def test_two_closing_lines_are_no_answer_wherever_the_first_stands(self):
        second = json.dumps(forms.claude_result("a verdict of a process the seat started")).encode() + b"\n"
        for raw in (second + forms.claude(), forms.claude() + second,
                    second + b"x" * 0 + forms.lines({"type": "user", "message": "y" * (1024 * 1024 + 9)}) + forms.claude()):
            self.none(CLAUDE, raw, "closing_twice")
        done = json.dumps({"type": "turn.completed", "usage": forms.codex_usage()}).encode() + b"\n"
        self.none(CODEX, forms.codex() + done, "closing_twice")
        self.none(CODEX, done + forms.codex(), "closing_twice")
        self.none(CODEX, forms.codex(before=({"type": "turn.started"},)), "closing_twice")
        # The start of a turn is counted in the form whose line it is and in no other.
        self.assertEqual(usage.unwrap(CLAUDE, forms.claude(before=({"type": "turn.started"}, {"type": "turn.started"}))).answer,
                         forms.ANSWER)

    def test_a_closing_line_that_is_not_the_last_line_is_no_answer(self):
        self.none(CLAUDE, forms.claude() + forms.lines({"type": "system", "subtype": "late"}), "closing_not_last")
        self.none(CODEX, forms.codex() + forms.lines(forms.message("one more remark")), "closing_not_last")

    def test_no_closing_line_and_a_last_line_cut_in_the_middle_are_no_answer(self):
        self.none(CLAUDE, forms.lines(*forms.CLAUDE_HEAD), "no_closing")
        self.none(CODEX, forms.lines(*forms.CODEX_HEAD, forms.message(forms.ANSWER)), "no_closing")
        for form in (CLAUDE, CODEX):
            self.none(form, forms.STREAMS[form]()[:-40], "no_json")
        self.none(AGY, forms.agy()[:-40], "no_json")

    def test_a_run_that_did_not_succeed_by_its_own_closing_line_gives_no_answer_and_its_words(self):
        got = self.none(CLAUDE, forms.claude(subtype="error_max_turns"), "not_success")
        self.assertIsNone(got.words)
        got = self.none(CLAUDE, forms.claude(is_error=True, result="API Error: the model is not there"), "not_success")
        self.assertEqual(got.words, "API Error: the model is not there")
        # Only the boolean false says that it is no error.
        for value in (0, None, "false", 1):
            self.none(CLAUDE, forms.claude(is_error=value), "not_success")
        self.none(CLAUDE, forms.claude(result=None), "no_answer")
        self.none(CLAUDE, forms.claude(result=["a"]), "no_answer")
        got = self.none(AGY, forms.agy(status="ERROR", error="quota is used up"), "not_success")
        self.assertEqual(got.words, "quota is used up")
        self.none(AGY, forms.agy(response=None), "no_answer")
        self.none(AGY, forms.agy() + forms.agy(), "no_json")
        self.none(AGY, forms.agy() + b"more words\n", "no_json")
        self.none(AGY, b"[" + forms.agy().strip() + b"]", "no_json")

    def test_the_tokens_of_a_run_that_did_not_succeed_are_still_what_its_closing_line_states(self):
        self.assertEqual(usage.unwrap(CLAUDE, forms.claude(is_error=True)).record, forms.CLAUDE_RECORD)
        self.assertEqual(usage.unwrap(AGY, forms.agy(status="ERROR")).record, forms.AGY_RECORD)

    def test_codex_takes_the_last_message_only_when_nothing_follows_it_and_nothing_failed(self):
        self.none(CODEX, forms.lines(*forms.CODEX_HEAD, forms.message("a note"), forms.command("out"),
                                     {"type": "turn.completed", "usage": forms.codex_usage()}), "no_answer")
        self.none(CODEX, forms.lines(*forms.CODEX_HEAD, {"type": "turn.completed", "usage": forms.codex_usage()})
                  .replace(b"agent_message", b"reasoning"), "no_answer")
        failed = self.none(CODEX, forms.lines(*forms.CODEX_HEAD, {"type": "turn.failed", "error": {
            "message": "the model gpt-none does not exist"}}), "not_success")
        self.assertEqual(failed.words, "the model gpt-none does not exist")
        error = self.none(CODEX, forms.codex(before=({"type": "error", "message": "stream was cut " + "z" * 900},)),
                          "not_success")
        self.assertEqual(len(error.words), 600)
        self.assertTrue(error.words.startswith("stream was cut zzz"))
        # The closing line of that run still states its tokens.
        self.assertEqual(error.record, forms.CODEX_RECORD)

    def test_error_words_are_never_a_raw_line_and_are_cut(self):
        got = usage.unwrap(CLAUDE, forms.claude(is_error=True, result="w" * 5000))
        self.assertEqual(got.words, "w" * 600)
        for form, raw in ((CLAUDE, forms.claude(is_error=True, result={"deep": "thing"})),
                          (CODEX, forms.lines({"type": "turn.failed", "error": ["no", "message"]})),
                          (AGY, forms.agy(status="ERROR", error={"code": 5}))):
            with self.subTest(form=form):
                self.assertIsNone(usage.unwrap(form, raw).words)

    def test_lines_that_are_no_utf_8_or_no_object_or_hold_a_key_twice_are_refused(self):
        self.none(CLAUDE, b'{"type": "system", "x": "\xff"}\n' + forms.claude(), "no_utf8")
        self.none(CODEX, b"\xc3\n" + forms.codex(), "no_utf8")
        for line in (b"[1, 2]\n", b'"words"\n', b"5\n", b"null\n", b"true\n"):
            self.none(CLAUDE, line + forms.claude(), "no_json")
            self.none(CODEX, line + forms.codex(), "no_json")
        self.none(CLAUDE, b'{"type": "system", "type": "result"}\n' + forms.claude(), "no_json")
        self.none(AGY, forms.agy().replace(b'"status": "SUCCESS"', b'"status": "ERROR", "status": "SUCCESS"'), "no_json")
        for constant in (b"NaN", b"Infinity", b"-Infinity"):
            self.none(CLAUDE, b'{"type": "system", "n": ' + constant + b"}\n" + forms.claude(), "no_json")

    def test_nesting_past_the_bound_is_refused_and_brackets_inside_strings_do_not_count(self):
        deep = b'{"type": "system", "a": ' + b"[" * 64 + b"]" * 64 + b"}\n"
        self.none(CLAUDE, deep + forms.claude(), "no_json")
        fits = b'{"type": "system", "a": ' + b"[" * 63 + b"]" * 63 + b"}\n"
        self.assertEqual(usage.unwrap(CLAUDE, fits + forms.claude()).answer, forms.ANSWER)
        # Many brackets, none deep: a flat list of objects, and brackets that stand in a string.
        flat = forms.lines({"type": "system", "a": [{"b": [i]} for i in range(500)], "s": "[{" * 500 + '\\"[['})
        self.assertEqual(usage.unwrap(CLAUDE, flat + forms.claude()).answer, forms.ANSWER)
        self.none(AGY, forms.agy().replace(b'"num_turns": 1', b'"num_turns": ' + b"[" * 70 + b"]" * 70), "no_json")

    def test_a_string_that_never_closes_is_refused_in_time_that_grows_with_its_length_only(self):
        import time
        line = b"{" * 65 + b'"' + b'\\"' * 2_000_000 + b"\n"
        began = time.monotonic()
        self.none(CLAUDE, line + forms.claude(), "no_json")
        self.assertLess(time.monotonic() - began, 5)


class Figures(unittest.TestCase):
    def test_a_sound_envelope_gives_its_answer_when_its_usage_is_missing_or_malformed(self):
        cases = {
            CLAUDE: [(forms.claude(usage=None), "no_figure"), (forms.claude(usage={}), "no_figure"),
                     (forms.claude(usage=[1]), "malformed"), (forms.claude(usage={"tokens": 5}), "no_figure")],
            CODEX: [(forms.codex(usage={}), "no_figure"), (forms.codex(usage="many"), "malformed"),
                    (forms.lines(*forms.CODEX_HEAD, forms.message(forms.ANSWER), {"type": "turn.completed"}), "no_figure")],
            AGY: [(forms.agy(usage=None), "no_figure"), (forms.agy(usage=5), "malformed")]}
        for form, rows in cases.items():
            for raw, reason in rows:
                with self.subTest(form=form, reason=reason):
                    got = usage.unwrap(form, raw)
                    self.assertEqual((got.answer, got.record), (forms.ANSWER, missing(reason, form)))

    def test_a_count_that_is_no_whole_number_in_bounds_makes_the_figures_malformed_and_keeps_the_answer(self):
        names = {CLAUDE: "output_tokens", CODEX: "output_tokens", AGY: "output_tokens"}
        for form, name in names.items():
            for literal in ("1.0", "1e3", "-5", "true", "null", '"5"', "1000000000001", "12345678901234", "[5]", "-0"):
                with self.subTest(form=form, literal=literal):
                    got = usage.unwrap(form, raw_number(forms.STREAMS[form](), name, literal))
                    self.assertEqual((got.answer, got.record), (forms.ANSWER, missing("malformed", form)))
            got = usage.unwrap(form, raw_number(forms.STREAMS[form](), name, "1000000000000"))
            self.assertEqual(got.record["stated"]["output"], 10 ** 12)

    def test_only_the_kinds_a_cli_states_are_kept_and_zero_is_a_figure(self):
        got = usage.unwrap(CODEX, forms.codex(usage={"input_tokens": 0, "output_tokens": 7, "another_kind": 99}))
        self.assertEqual(got.record, dict(form=CODEX, stated=dict(input=0, output=7)))
        got = usage.unwrap(AGY, forms.agy(usage={"total_tokens": 14023}))
        self.assertEqual(got.record, dict(form=AGY, stated=dict(total=14023)))
        got = usage.unwrap(CLAUDE, forms.claude(usage={"output_tokens": 9, "output_tokens_details": "none"},
                                                modelUsage=None, total_cost_usd=None))
        self.assertEqual(got.record, dict(form=CLAUDE, stated=dict(output=9)))

    def test_a_part_above_its_whole_is_malformed(self):
        for form, raw in ((CODEX, forms.codex(usage=forms.codex_usage(cached_input_tokens=246985))),
                          (CODEX, forms.codex(usage=forms.codex_usage(reasoning_output_tokens=1298))),
                          (CLAUDE, raw_number(forms.claude(), "thinking_tokens", "5275")),
                          (AGY, raw_number(forms.agy(), "thinking_tokens", "1601"))):
            with self.subTest(form=form):
                got = usage.unwrap(form, raw)
                self.assertEqual((got.answer, got.record), (forms.ANSWER, missing("malformed", form)))

    def test_the_cost_claude_states_is_kept_in_whole_micro_dollars_from_the_literal(self):
        for literal, micro in (("0.2217094", 221709), ("0", 0), ("0.0000005", 0), ("0.0000015", 2), ("0.0000025", 2),
                               ("3", 3_000_000), ("1e-3", 1000), ("2.5E1", 25_000_000), ("1000000", 10 ** 12),
                               ("0.1", 100000)):
            with self.subTest(literal=literal):
                got = usage.unwrap(CLAUDE, raw_number(forms.claude(), "total_cost_usd", literal))
                self.assertEqual(got.record["stated_cost_micro_usd"], micro)
                self.assertEqual(usage.checked(got.record), got.record)

    def test_a_cost_that_is_malformed_costs_the_cost_alone(self):
        for literal in ("1e309", "NaN", "-0.5", "1000000.000001", "true", '"0.2"', "null", "1e100", "0." + "1" * 60,
                        "1e-999", "[0.1]"):
            with self.subTest(literal=literal):
                if literal == "NaN":
                    continue  # a constant the parser refuses costs the whole line: see NoAnswer
                got = usage.unwrap(CLAUDE, raw_number(forms.claude(), "total_cost_usd", literal))
                self.assertEqual(got.answer, forms.ANSWER)
                self.assertEqual(got.record["stated"], forms.CLAUDE_STATED)
                self.assertNotIn("stated_cost_micro_usd", got.record)
                self.assertEqual(usage.checked(got.record), got.record)

    def test_the_basis_is_list_only_when_every_model_row_says_so_and_there_is_one(self):
        both = lambda a, b: {"claude-sonnet-5-5": forms.claude_model(costBasis=a), "claude-haiku-5-5":
                             forms.claude_model(costBasis=b)}
        self.assertEqual(usage.unwrap(CLAUDE, forms.claude(modelUsage=both("list", "list"))).record["cost_basis"], "list")
        self.assertEqual(usage.unwrap(CLAUDE, forms.claude(modelUsage=both("plan", "plan"))).record["cost_basis"], "plan")
        for rows in (both("list", "plan"), both("list", None), both("LIST price!", "LIST price!"), both(5, 5)):
            got = usage.unwrap(CLAUDE, forms.claude(modelUsage=rows)).record
            self.assertNotIn("cost_basis", got)
            self.assertEqual(got["stated_cost_micro_usd"], 221709)
            self.assertEqual(len(got["models"]), 2)
        none = usage.unwrap(CLAUDE, forms.claude(modelUsage={})).record
        self.assertEqual(none, dict(form=CLAUDE, stated=forms.CLAUDE_STATED, stated_cost_micro_usd=221709))

    def test_model_rows_that_cannot_be_kept_cost_the_rows_and_the_cost_and_never_the_counts(self):
        many = {"claude-model-" + str(i): forms.claude_model() for i in range(9)}
        for rows in (many, {"a model name": forms.claude_model()}, {"m": "a row"}, ["rows"], "rows",
                     {"m": forms.claude_model(outputTokens=1.5)}, {"m": forms.claude_model(thinkingTokens=5275)}):
            with self.subTest(rows=str(rows)[:40]):
                got = usage.unwrap(CLAUDE, forms.claude(modelUsage=rows))
                self.assertEqual((got.answer, got.record), (forms.ANSWER, dict(form=CLAUDE, stated=forms.CLAUDE_STATED)))
        eight = {"claude-model-" + str(i): forms.claude_model() for i in range(8)}
        self.assertEqual(len(usage.unwrap(CLAUDE, forms.claude(modelUsage=eight)).record["models"]), 8)

    def test_a_malformed_cost_of_one_model_row_costs_that_rows_cost_and_keeps_its_counts(self):
        raw = raw_number(forms.claude(), "costUSD", "-1")
        got = usage.unwrap(CLAUDE, raw).record
        self.assertEqual(got["models"], [dict(model="claude-sonnet-5-5", stated=forms.CLAUDE_STATED, cost_basis="list")])
        self.assertEqual(got["stated_cost_micro_usd"], 221709)
        self.assertEqual(usage.checked(got), got)


class Ends(unittest.TestCase):
    """A builder that printed more than the host holds: the figures from the end, never an answer."""

    def held(self, raw, size=usage.END):
        return bytes(raw[-size:]), len(raw) > size

    def test_the_closing_line_at_the_end_of_a_rolling_end_gives_the_record(self):
        fill = forms.lines({"type": "user", "message": {"content": "x" * (2 * 1024 * 1024)}})
        self.assertEqual(usage.tail(CLAUDE, *self.held(fill + forms.claude())), forms.CLAUDE_RECORD)
        fill = forms.lines(forms.command("y" * (2 * 1024 * 1024)))
        self.assertEqual(usage.tail(CODEX, *self.held(fill + forms.codex())), forms.CODEX_RECORD)

    def test_an_end_cut_inside_a_character_of_its_first_line_is_read(self):
        fill = ("é" * (usage.END // 2 + 500)).encode()
        raw = b'{"type": "user", "c": "' + fill + b'"}\n' + forms.claude()
        end, wrapped = self.held(raw, usage.END - 1)
        self.assertTrue(wrapped)
        self.assertEqual(usage.tail(CLAUDE, end, wrapped), forms.CLAUDE_RECORD)

    def test_an_end_that_is_one_cut_line_or_does_not_close_with_the_forms_line_has_no_figure(self):
        long = forms.lines(forms.claude_result("z" * (usage.END + 100)))
        self.assertEqual(usage.tail(CLAUDE, *self.held(long)), missing("too_large", CLAUDE))
        self.assertEqual(usage.tail(CLAUDE, *self.held(forms.claude() + b'{"type": "system"}\n')), missing("no_figure", CLAUDE))
        self.assertEqual(usage.tail(CODEX, *self.held(forms.codex()[:-30])), missing("no_figure", CODEX))
        self.assertEqual(usage.tail(CLAUDE, b"", False), missing("no_figure", CLAUDE))
        self.assertEqual(usage.tail(CLAUDE, None, False), missing("no_figure", CLAUDE))
        self.assertEqual(usage.tail(CLAUDE, *self.held(forms.claude(subtype="error_max_turns"))), forms.CLAUDE_RECORD)

    def test_agy_and_the_text_forms_have_no_figure_from_an_end(self):
        self.assertEqual(usage.tail(AGY, *self.held(forms.agy())), missing("too_large", AGY))
        self.assertEqual(usage.tail(usage.CODEX_TEXT, b"tokens used\n5\n", False), dict(not_reported="no_form"))

    def test_the_rolling_end_holds_the_last_bytes_whatever_the_chunks_and_copies_little(self):
        held, sent = None, bytearray()
        for i in range(40000):
            chunk = bytes([i % 251]) * 100
            sent += chunk
            held = usage.end_rolled(held, chunk)
        end, wrapped = usage.end_of(held)
        self.assertEqual((end, wrapped), (bytes(sent[-usage.END:]), True))
        small = usage.end_rolled(None, b"abc")
        self.assertEqual(usage.end_of(small), (b"abc", False))
        self.assertEqual(usage.end_of(None), (b"", False))
        seeded = usage.end_rolled(usage.end_rolled(None, b"a" * (usage.END + 5)), b"b")
        self.assertEqual(usage.end_of(seeded), (b"a" * (usage.END - 1) + b"b", True))


class Runs(unittest.TestCase):
    def test_a_run_that_did_not_end_well_or_whose_end_was_not_seen_has_no_figure_whatever_it_printed(self):
        record = usage.unwrap(CLAUDE, forms.claude()).record
        self.assertEqual(usage.of_run(CLAUDE, record, ended=True, whole=True), forms.CLAUDE_RECORD)
        self.assertEqual(usage.of_run(CLAUDE, record, ended=False, whole=True), missing("not_ended", CLAUDE))
        self.assertEqual(usage.of_run(CLAUDE, record, ended=True, whole=False), missing("no_end", CLAUDE))
        self.assertEqual(usage.of_run(CLAUDE, None, ended=True, whole=True), missing("no_figure", CLAUDE))
        self.assertEqual(usage.of_run(CLAUDE, dict(form=CODEX, stated=dict(input=1)), ended=True, whole=True),
                         missing("malformed", CLAUDE))
        self.assertEqual(usage.of_run("text", record, ended=True, whole=True), dict(not_reported="no_form"))

    def test_only_the_shapes_the_readers_give_are_taken_from_a_state(self):
        good = [forms.CLAUDE_RECORD, forms.CODEX_RECORD, forms.AGY_RECORD, missing("too_large", CLAUDE),
                missing("no_answer_form", AGY), dict(form=CLAUDE, stated=dict(output=0)),
                dict(form=CLAUDE, stated=dict(output=1), stated_cost_micro_usd=10 ** 12)]
        for record in good:
            self.assertEqual(usage.checked(record), record)
        row = forms.CLAUDE_RECORD["models"][0]
        bad = [dict(form=CLAUDE, stated={}), dict(form=CLAUDE, stated=dict(total=5)), dict(form=CODEX, stated=dict(thinking=1)),
               dict(form=AGY, stated=dict(cache_write=1)), dict(form=CLAUDE, stated=dict(output=True)),
               dict(form=CLAUDE, stated=dict(output=-1)), dict(form=CLAUDE, stated=dict(output=10 ** 12 + 1)),
               dict(form=CLAUDE, stated=dict(output=1, thinking=2)), dict(form=CODEX, stated=dict(input=1, cached_input=2)),
               dict(form=CODEX, stated=dict(input=1), stated_cost_micro_usd=5), dict(form=AGY, stated=dict(input=1), models=[]),
               dict(form=CLAUDE, stated=dict(output=1), stated_cost_micro_usd=-1),
               dict(form=CLAUDE, stated=dict(output=1), stated_cost_micro_usd=10 ** 12 + 1),
               dict(form=CLAUDE, stated=dict(output=1), stated_cost_micro_usd=1.5),
               dict(form=CLAUDE, stated=dict(output=1), cost_basis="List Price"),
               dict(form=CLAUDE, stated=dict(output=1), cost_basis="list"),  # a basis of no rows
               dict(form=CLAUDE, stated=dict(output=1), models=[]), dict(form=CLAUDE, stated=dict(output=1), models=[row] * 9),
               dict(form=CLAUDE, stated=dict(output=1), models=[dict(row, model="a b")]),
               dict(form=CLAUDE, stated=dict(output=1), models=[dict(row, more=1)]),
               dict(form=CLAUDE, stated=dict(output=1), models=[dict(row, stated={})]),
               dict(form=CLAUDE, stated=dict(output=1), models=[row, row]),
               dict(form=CLAUDE, stated=dict(output=1), words="of a seat"), dict(form=CLAUDE, total=5)]
        for record in bad:
            with self.subTest(record=str(record)[:80]):
                self.assertIsNone(usage.checked(record))

    def test_sums_are_by_kind_with_the_runs_each_is_of_and_never_0_for_what_is_not_there(self):
        runs = [dict(seat="builder", **forms.CODEX_RECORD), dict(seat="builder", form=CODEX, stated=dict(input=4, output=3)),
                dict(seat="builder", **missing("not_ended", CODEX)), dict(seat="reviewer", **forms.CLAUDE_RECORD),
                dict(seat="reviewer", form=CLAUDE, stated=dict(output=1), stated_cost_micro_usd=9),
                dict(seat="reviewer", **missing("no_end", CLAUDE))]
        builder, reviewer = usage.summed(runs, "seat")
        self.assertEqual(builder, dict(seat="builder", total=None, counted=0, runs=3, kinds=dict(
            input=dict(sum=246988, counted=2), cached_input=dict(sum=218112, counted=1), cache_write=dict(sum=0, counted=1),
            output=dict(sum=1300, counted=2), reasoning=dict(sum=582, counted=1))))
        self.assertEqual(reviewer["kinds"]["output"], dict(sum=5275, counted=2))
        self.assertEqual(reviewer["kinds"]["thinking"], dict(sum=3882, counted=1))
        # Two runs stated a cost, and only one of them a basis: the sum has none.
        self.assertEqual(reviewer["stated_cost"], dict(micro_usd=221718, counted=2))
        self.assertEqual((reviewer["total"], reviewer["counted"], reviewer["runs"]), (None, 0, 3))
        one = usage.summed([dict(seat="r", **forms.CLAUDE_RECORD)] * 2, "seat")[0]
        self.assertEqual(one["stated_cost"], dict(micro_usd=443418, counted=2, basis="list"))
        agy = usage.summed([dict(seat="r", **forms.AGY_RECORD), dict(seat="r", **forms.AGY_RECORD)], "seat")[0]
        self.assertEqual((agy["total"], agy["counted"], agy["kinds"]["total"]), (28046, 2, dict(sum=28046, counted=2)))
        old = usage.summed([dict(seat="b", form=usage.CODEX_TEXT, stated=dict(total=5))], "seat")[0]
        self.assertEqual(old, dict(seat="b", total=5, counted=1, runs=1, kinds=dict(total=dict(sum=5, counted=1))))


if __name__ == "__main__":
    unittest.main()
