"""The host with a seat that is signed to print in a form: a review whose verdict is read
from the answer inside the CLI's stream and kept in a receipt of version 4, and a builder
turn with its stream, its error output and its answer in three files."""
import hashlib
import json
import os
import unittest
from unittest.mock import patch

import forms
import test_host_review
from sortie_kit import cli_words, lifecycle, receipts, review as contract, usage
from sortie_kit.layout import Refused
from sortie_kit.lifecycle import Driver
from sortie_kit.receipt_schema import decode, validate_shape

MIB = 1024 * 1024


class FormFixture(test_host_review.ReviewFixture):
    def signed(self, driver=True, **named):
        """Sign the seats of `named` (a role and its form) and start the host on that grant."""
        for role, form in named.items():
            self.value["seats"][role]["output"] = form
        raw = receipts.encoded(self.value)
        (self.shift / "grant.json").write_bytes(raw)
        self.admission.raw = raw
        if driver:
            self.driver = Driver(self.admission, self.spawn, seconds=1000, wind_down=10)

    def stream(self, form, answer=None, **more):
        return forms.STREAMS[form](self.review_output() if answer is None else answer, **more)

    def ends(self, raw, code=0, err=b"", passes=0):
        """The process that runs now prints `raw` and `err` and ends; the host records it.
        `passes`: looks the host takes while it still runs. One look reads 4 MiB of a pipe,
        and of a builder turn that is over the host takes one."""
        self.prints(raw)
        if err:
            self.prints(err, "stderr")
        for _ in range(passes):
            self.driver.poll_turn()
        self.spawn.child.code = code
        self.driver.poll_turn()
        return self.state()

    def attempts(self, state):
        return (state["review"] or state["tasks"]["task"]["reviews"][-1])["attempts"]

    def padded(self, size, answer):
        """A sound claude stream of exactly `size` bytes with `answer` in its closing line."""
        def made(count):
            return forms.claude(answer, before=({"type": "user", "message": {"content": "x" * count}},))
        return made(size - len(made(0)))

    def turn(self):
        row, = self.state()["tasks"]["task"]["turns"]
        return row


class FormReviewTests(FormFixture):
    def test_a_review_in_each_form_gives_the_verdict_of_its_answer_and_a_receipt_of_version_four(self):
        for form in usage.NAMED:
            with self.subTest(form=form):
                self.setUp()
                self.signed(reviewer=form)
                self.reach_review()
                raw = self.stream(form)
                state = self.ends(raw, err=b"a line on stderr\n")
                task, last = state["tasks"]["task"], state["last_review"]
                self.assertEqual((last["outcome"], task["stage"]), ("ACCEPT", "accepted"), last)
                receipt = self.review_receipt(state)
                validate_shape(receipt, "receipt")
                attempt, = receipt["data"]["attempts"]
                self.assertEqual((receipt["version"], attempt["output"], attempt["status"], attempt["verdict"]),
                                 (4, form, "complete", "ACCEPT"))
                # What is kept is the CLI's whole stream, as the host read it from the pipe.
                self.assertEqual(attempt["stdout"]["sha256"], hashlib.sha256(raw).hexdigest())
                self.assertEqual((self.shift / attempt["stdout"]["path"]).read_bytes(), raw)
                expected = decode((self.shift / "briefs" / ("expected-" + receipt["request_id"] + ".json")).read_bytes())
                self.assertEqual((expected["version"], expected["output"]), (4, form))
                # Checked again from the kept bytes by anyone: the whole check holds, and what is left to
                # say is that the host has recorded this receipt already.
                again = receipts.validate_receipt(self.shift, last["receipt"]["path"],
                                                  "briefs/expected-" + receipt["request_id"] + ".json")
                self.assertEqual((again["status"], again["reasons"]),
                                 ("duplicate", ["receipt ID or phase slot already consumed"]), again)
                # A kept stream that was changed since backs nothing.
                kept = self.shift / attempt["stdout"]["path"]
                kept.write_bytes(self.stream(form, "Another answer.\n"))
                with self.assertRaises(Refused):
                    receipts.validate_receipt(self.shift, last["receipt"]["path"],
                                              "briefs/expected-" + receipt["request_id"] + ".json")
                kept.write_bytes(raw)
                # The tokens by kind, as the CLI stated them on the same stream.
                self.assertEqual(task["reviews"][-1]["attempts"][0]["usage"], forms.RECORDS[form])
                self.assertNotIn(forms.PLANTED, json.dumps(state))
                self.assertEqual(self.action("close")["status"], "closed")

    def test_a_reviewer_signed_for_no_form_is_read_as_before_and_its_receipt_stays_version_three(self):
        self.reach_review()
        state = self.end_review()
        receipt = self.review_receipt(state)
        self.assertEqual((state["last_review"]["outcome"], receipt["version"]), ("ACCEPT", 3))
        self.assertNotIn("output", receipt["data"]["attempts"][0])
        expected = decode((self.shift / "briefs" / ("expected-" + receipt["request_id"] + ".json")).read_bytes())
        self.assertEqual(expected["version"], 3)
        self.assertNotIn("output", expected)
        # And a sound stream from such a seat is no answer: nothing is unwrapped that is not signed.
        self.setUp()
        self.reach_review()
        # The stream holds an answer that accepts, so an attempt that failed was not unwrapped.
        state = self.ends(forms.claude(self.review_output()))
        self.assertEqual(self.attempts(state)[0]["status"], "failed")

    def test_output_that_is_not_in_the_form_is_a_failed_attempt_and_the_second_run_is_told_nothing(self):
        self.signed(reviewer=forms.CLAUDE)
        self.reach_review()
        plain = self.review_output().encode()  # a sound ACCEPT, as a text seat prints it
        state = self.ends(plain)
        review = state["review"]
        first, = review["attempts"]
        self.assertEqual((first["status"], first["verdict"], first["output"]), ("failed", None, forms.CLAUDE))
        self.assertEqual(first["reasons"], [contract.not_in_form(forms.CLAUDE, "no_json")])
        self.assertEqual(first["reasons"], ["the reviewer's output is not in the form its seat is signed to print "
                                            "(claude-stream): a line of it is no JSON object the host reads"])
        self.assertNotIn("refused", review)
        self.assertEqual(review["running"]["attempt"], 2)
        # An ACCEPT that stands in the stream outside its answer is none: a file the reviewer read.
        hidden = forms.claude("I could not finish.", before=(
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": self.review_output()}]}},))
        state = self.ends(hidden)
        task, last = state["tasks"]["task"], state["last_review"]
        self.assertEqual((last["outcome"], task["stage"], task["accepted"]), ("FAILED", "blocked", None))
        receipt = self.review_receipt(state)
        self.assertEqual((receipt["version"], [item["output"] for item in receipt["data"]["attempts"]]),
                         (4, [forms.CLAUDE] * 2))
        usages = [item["usage"] for item in task["reviews"][-1]["attempts"]]
        self.assertEqual(usages, [dict(form=forms.CLAUDE, not_reported="no_answer_form"), forms.CLAUDE_RECORD])

    def test_an_answer_that_breaks_the_contract_is_told_to_the_second_run_as_for_a_text_seat(self):
        self.signed(reviewer=forms.CODEX)
        self.reach_review()
        self.ends(self.stream(forms.CODEX, self.review_output(changes=True)))
        self.assertEqual(self.action("repair", reason="Address N1", next_owner="builder")["status"], "advanced")
        self.assertEqual(self.hand_in()["status"], "advanced")
        review = self.state()["review"]
        record = self.record(review["target"], "CHANGES", [self.finding("N1")],
                             [dict(id="N1", resolved=False, reason="Still the wrong word.")])
        state = self.ends(self.stream(forms.CODEX, self.said(record, review["running"]["marker"])))
        review = state["review"]
        self.assertEqual(review["attempts"][0]["reasons"], ["a new finding reuses the id of an earlier one"])
        self.assertEqual((review["refused"], review["running"]["attempt"]), ("reused_id", 2))

    def hand_in(self):
        target = {"kind": "commit", "commit": self.candidate}
        _, path = self.phase_receipt(target=target)
        return self.action("consume", receipt=path, target=target)

    def test_the_forms_own_error_words_are_what_is_quoted_and_never_a_line_of_the_stream(self):
        self.signed(reviewer=forms.CLAUDE)
        self.reach_review()
        failed = forms.claude("API Error: the model is overloaded\n", is_error=True)
        state = self.ends(failed)  # status 0, and the CLI says the run did not succeed
        first, = state["review"]["attempts"]
        self.assertEqual(first["reasons"], [contract.not_in_form(forms.CLAUDE, "not_success")])
        state = self.ends(failed)
        last = state["last_review"]
        self.assertEqual((last["outcome"], last["said"]), ("FAILED", dict(attempt=2, lines=["API Error: the model is overloaded"])))
        self.assertNotIn(forms.PLANTED, json.dumps(state))
        # A closing line that is sound states its tokens also for a run that did not succeed.
        self.assertEqual(state["tasks"]["task"]["reviews"][-1]["attempts"][1]["usage"], forms.CLAUDE_RECORD)

    def test_a_review_that_ended_not_well_quotes_its_error_output_and_states_no_usage(self):
        self.signed(reviewer=forms.CODEX)
        self.reach_review()
        self.ends(self.stream(forms.CODEX), code=2, err=b"error: no such model\n")
        state = self.ends(self.stream(forms.CODEX), code=2, err=b"error: no such model\n")
        self.assertEqual(state["last_review"]["said"]["lines"], ["error: no such model"])
        self.assertEqual([item["usage"] for item in state["tasks"]["task"]["reviews"][-1]["attempts"]],
                         [dict(form=forms.CODEX, not_reported="not_ended")] * 2)

    def test_sixteen_mebibytes_of_a_review_in_a_form_are_kept_and_one_byte_more_fails_the_attempt(self):
        self.assertEqual((contract.FORM_LIMIT, lifecycle.TURN_LOG_LIMIT), (16 * MIB, 4 * MIB))
        self.signed(reviewer=forms.CLAUDE)
        self.reach_review()
        answer = self.review_output()
        state = self.ends(self.padded(16 * MIB + 1, answer))
        first, = state["review"]["attempts"]
        self.assertEqual((first["status"], first["reasons"], first["output_dropped_bytes"]),
                         ("failed", [contract.TOO_LARGE], 1))
        self.assertEqual((self.shift / first["stdout"]["path"]).stat().st_size, 16 * MIB)
        self.assertNotIn("refused", state["review"])
        self.assertEqual(self.driver.review_usage[(state["review"]["request_id"], 1)],
                         dict(form=forms.CLAUDE, not_reported="too_large"))
        raw = self.padded(16 * MIB, self.review_output())
        state = self.ends(raw)
        self.assertEqual(state["last_review"]["outcome"], "ACCEPT", state["last_review"])
        second = self.review_receipt(state)["data"]["attempts"][1]
        self.assertEqual((second["output_dropped_bytes"], second["stdout"]["sha256"]), (0, hashlib.sha256(raw).hexdigest()))
        self.assertEqual(state["tasks"]["task"]["reviews"][-1]["attempts"][1]["usage"], forms.CLAUDE_RECORD)

    def test_the_error_output_of_a_review_in_a_form_and_all_of_a_text_review_stay_at_four_mebibytes(self):
        self.signed(reviewer=forms.CLAUDE)
        self.reach_review()
        state = self.ends(self.stream(forms.CLAUDE), err=b"e" * (4 * MIB + 3))
        first, = state["review"]["attempts"]
        self.assertEqual((first["status"], first["output_dropped_bytes"]), ("failed", 3))
        self.assertEqual(first["reasons"], ["the reviewer printed more than the host keeps: 3 bytes were dropped"])
        self.setUp()
        self.reach_review()
        state = self.ends(b"t" * (4 * MIB + 5))
        first, = state["review"]["attempts"]
        self.assertEqual(first["output_dropped_bytes"], 5)
        self.assertIn("the reviewer printed more than the host keeps: 5 bytes were dropped", first["reasons"])

    def test_an_attempt_that_did_not_start_names_the_form_too(self):
        self.signed(reviewer=forms.AGY)
        self.begin("defect")
        self.spawn.failure = OSError("no such program")
        while self.task_state()["stage"] != "review":
            target = {"kind": "commit", "commit": self.candidate} if self.task_state()["stage"] == "build" else None
            _, path = self.phase_receipt(target=target)
            self.action("consume", receipt=path, **({"target": target} if target else {}))
            if self.state()["last_review"] is not None:
                break
        state = self.state()
        receipt = self.review_receipt(state)
        validate_shape(receipt, "receipt")
        self.assertEqual((receipt["version"], [(item["ended_by"], item["output"]) for item in receipt["data"]["attempts"]]),
                         (4, [("not started", forms.AGY)] * 2))


class FormBuilderTests(FormFixture):
    def test_without_a_start_of_the_callers_a_builder_with_a_form_is_started_with_its_error_output_apart(self):
        self.assertIs(Driver(self.admission, seconds=1000, wind_down=10).spawn, lifecycle.spawn_builder)
        self.signed(driver=False, builder=forms.CODEX)
        self.assertIs(Driver(self.admission, seconds=1000, wind_down=10).spawn, lifecycle.spawn_reviewer)
        self.assertIs(Driver(self.admission, self.spawn, seconds=1000, wind_down=10).spawn, self.spawn)

    def test_a_turn_in_each_form_keeps_the_stream_the_error_output_and_the_answer_in_three_files(self):
        for form in usage.NAMED:
            with self.subTest(form=form):
                self.setUp()
                self.signed(builder=form)
                self.begin(running=True)
                running = self.state()["turn"]
                # The row of a running turn is as it was: a host from before reads it.
                self.assertEqual(sorted(running), ["limit_seconds", "log", "started", "task_id", "turn"])
                log = "logs/builder-turn-task-1.log"
                self.assertEqual(running["log"], log)
                for name in (log, log[:-4] + ".err", log[:-4] + ".answer.txt"):
                    self.assertEqual((self.shift / name).stat().st_mode & 0o777, 0o600, name)
                raw = forms.STREAMS[form]()
                self.ends(raw, err=b"warning: a line on stderr\n")
                row = self.turn()
                self.assertEqual((row["outcome"], row["exit"], row["output_dropped_bytes"]), ("exit", 0, 0))
                self.assertEqual((row["log"], row["error_log"], row["answer"]),
                                 (log, log[:-4] + ".err", log[:-4] + ".answer.txt"))
                self.assertEqual((self.shift / row["log"]).read_bytes(), raw)
                self.assertEqual((self.shift / row["error_log"]).read_bytes(), b"warning: a line on stderr\n")
                self.assertEqual((self.shift / row["answer"]).read_text(), forms.ANSWER)
                self.assertEqual(row["usage"], forms.RECORDS[form])
                # It ended with status 0 and left receipts/ as it was: the end of its ANSWER is quoted.
                self.assertEqual(row["said"], ["The work is done.", "Nothing is left open."])
                self.assertNotIn(forms.PLANTED, json.dumps(self.state()))
                for name in ("stdout", "stderr"):
                    self.assertTrue(getattr(self.spawn.child, name).closed)
                self.assertEqual((self.driver.turn_fd, self.driver.err_fd, self.driver.answer_fd), (None, None, None))

    def test_a_builder_signed_for_no_form_has_one_log_and_its_row_no_further_key(self):
        self.begin(running=True)
        self.ends(b"all of it on one pipe\n")
        row = self.turn()
        self.assertNotIn("error_log", row)
        self.assertNotIn("answer", row)
        self.assertEqual(sorted(p.name for p in (self.shift / "logs").glob("builder-turn-*")), ["builder-turn-task-1.log"])

    def test_error_counts_of_a_review_before_are_not_those_of_the_next_turn(self):
        self.signed(builder=forms.CLAUDE)
        self.reach_review()
        self.ends(self.review_output(changes=True).encode(), err=b"e" * (4 * MIB + 9))
        self.ends(self.review_output(changes=True).encode())
        self.assertEqual(self.state()["last_review"]["outcome"], "CHANGES")
        self.assertEqual(self.action("repair", reason="Address N1", next_owner="builder")["status"], "advanced")
        self.assertEqual(self.action("continue")["status"], "recorded")
        self.ends(forms.claude(), err=b"one line\n")
        row = self.state()["tasks"]["task"]["turns"][-1]
        self.assertEqual((row["output_dropped_bytes"], (self.shift / row["error_log"]).read_bytes()), (0, b"one line\n"))

    def test_error_words_of_the_form_are_quoted_first_whatever_the_status_and_no_answer_is_written(self):
        self.signed(builder=forms.CLAUDE)
        self.begin(running=True)
        self.ends(forms.claude("Credit balance is too low\n", is_error=True), err=b"a note on stderr\n")
        row = self.turn()
        self.assertEqual((row["outcome"], row["exit"], row["said"]), ("exit", 0, ["Credit balance is too low"]))
        self.assertNotIn("answer", row)
        self.assertEqual(row["error_log"], "logs/builder-turn-task-1.err")
        self.assertEqual((self.shift / "logs/builder-turn-task-1.answer.txt").read_bytes(), b"")
        self.assertEqual(row["usage"], forms.CLAUDE_RECORD)

    def test_a_turn_that_ended_not_well_quotes_its_error_output_and_states_no_usage(self):
        self.signed(builder=forms.CODEX)
        self.begin(running=True)
        self.ends(forms.lines(*forms.CODEX_HEAD), code=3, err=b"error: stream disconnected\n")
        row = self.turn()
        self.assertEqual((row["exit"], row["said"]), (3, ["error: stream disconnected"]))
        self.assertEqual(row["usage"], dict(form=forms.CODEX, not_reported="not_ended"))
        self.assertNotIn("answer", row)
        self.assertNotIn(forms.PLANTED, json.dumps(row))

    def test_a_stream_past_what_a_turn_holds_gives_its_usage_from_its_end_and_no_answer(self):
        self.signed(builder=forms.CLAUDE)
        self.begin(running=True)
        raw = self.padded(4 * MIB + 7, forms.ANSWER)
        self.ends(raw, err=b"e" * (4 * MIB + 2), passes=2)
        row = self.turn()
        # Of both pipes; which reader runs is decided by the stream alone.
        self.assertEqual(row["output_dropped_bytes"], 9)
        self.assertEqual((self.shift / row["log"]).read_bytes(), raw[:4 * MIB])
        self.assertEqual(row["usage"], forms.CLAUDE_RECORD)
        self.assertNotIn("answer", row)
        self.setUp()
        self.signed(builder=forms.AGY)
        self.begin(running=True)
        self.ends(forms.agy("y" * (4 * MIB)), passes=2)
        self.assertEqual(self.turn()["usage"], dict(form=forms.AGY, not_reported="too_large"))

    def test_error_output_past_its_bound_alone_leaves_the_answer_and_the_usage_whole(self):
        self.signed(builder=forms.CODEX)
        self.begin(running=True)
        self.ends(forms.codex(), err=b"e" * (4 * MIB + 2), passes=2)
        row = self.turn()
        self.assertEqual((row["output_dropped_bytes"], row["usage"]), (2, forms.CODEX_RECORD))
        self.assertEqual((self.shift / row["answer"]).read_text(), forms.ANSWER)

    def test_an_answer_the_system_takes_in_parts_is_written_whole(self):
        self.signed(builder=forms.CODEX)
        self.begin(running=True)
        write, parts = os.write, []

        def short(fd, raw):
            if fd != self.driver.answer_fd:
                return write(fd, raw)
            parts.append(len(raw))
            return write(fd, bytes(raw[:max(1, len(raw) // 2)]))
        with patch.object(lifecycle.os, "write", short):
            self.ends(forms.codex())
        row = self.turn()
        self.assertGreater(len(parts), 1)
        self.assertEqual((self.shift / row["answer"]).read_text(), forms.ANSWER)

    def test_the_answer_file_holds_at_most_256_kib_and_a_lone_surrogate_is_made_writable(self):
        self.assertEqual(lifecycle.ANSWER_LIMIT, 256 * 1024)
        self.signed(builder=forms.AGY)
        self.begin(running=True)
        self.ends(forms.agy("a" + "é" * (200 * 1024)))  # 400 KiB as UTF-8, and the bound falls inside a character
        kept = (self.shift / self.turn()["answer"]).read_bytes()
        self.assertEqual((len(kept), kept.decode()), (256 * 1024 - 1, "a" + "é" * (128 * 1024 - 1)))
        self.setUp()
        self.signed(builder=forms.AGY)
        self.begin(running=True)
        self.ends(json.dumps({"status": "SUCCESS", "response": "ab\ud800cd"}).encode())
        row = self.turn()
        self.assertEqual((self.shift / row["answer"]).read_text(), "ab�cd")
        self.assertEqual(row["usage"], dict(form=forms.AGY, not_reported="no_figure"))

    def test_a_turn_that_did_not_start_holds_no_descriptor_and_its_row_names_no_file(self):
        self.signed(builder=forms.CLAUDE)
        self.spawn.failure = OSError("no such program")
        result = self.action("brief", task_id="task", kind="defect", brief=self.artifact("briefs/task.md"),
                             next_owner="builder")
        self.assertEqual(result["status"], "blocked", result)
        row = self.turn()
        self.assertTrue(row["outcome"].startswith("not started"))
        for name in ("error_log", "answer", "usage"):
            self.assertNotIn(name, row)
        self.assertEqual((self.driver.turn_fd, self.driver.err_fd, self.driver.answer_fd), (None, None, None))

    def test_a_file_put_where_the_error_log_or_the_answer_would_be_made_starts_no_turn(self):
        self.signed(builder=forms.CLAUDE)
        (self.shift / "logs").mkdir(exist_ok=True)
        (self.shift / "logs" / "builder-turn-task-1.answer.txt").write_text("an answer of somebody else's")
        result = self.action("brief", task_id="task", kind="defect", brief=self.artifact("briefs/task.md"),
                             next_owner="builder")
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(self.spawn.started, [])
        self.assertEqual((self.shift / "logs" / "builder-turn-task-1.answer.txt").read_text(), "an answer of somebody else's")


class QuotedOfAForm(unittest.TestCase):
    """`cli_words.form_said`: what is quoted of a run of a seat with a form."""
    def said(self, role, ended_by, code, flag, err=b"", words=None, answer=None):
        return cli_words.form_said(role, ended_by, code, flag, err=err, words=words, answer=answer)

    def test_a_builder_turn(self):
        err, answer = b"on stderr\n", "the answer\nits last line\n"
        for label, given, wanted in (
                ("ended well and receipts changed", ("exit", 0, True, err, None, answer), []),
                ("ended well, receipts as before: the answer", ("exit", 0, False, err, None, answer),
                 ["the answer", "its last line"]),
                ("ended well, receipts as before, no answer: stderr", ("exit", 0, False, err, None, None), ["on stderr"]),
                ("ended well, receipts as before, a blank answer: stderr", ("exit", 0, False, err, None, " \n"), ["on stderr"]),
                ("not well: stderr", ("exit", 2, None, err, None, answer), ["on stderr"]),
                ("not well, nothing on stderr: the answer", ("signal", -11, None, b"", None, answer),
                 ["the answer", "its last line"]),
                ("error words first", ("exit", 2, None, err, "the CLI's own words", answer), ["the CLI's own words"]),
                ("error words with status 0 and receipts changed", ("exit", 0, True, err, "the CLI's own words", answer),
                 ["the CLI's own words"]),
                ("the host ended it", ("timeout", None, None, err, "the CLI's own words", answer), []),
                ("it did not start", ("not started: no program", None, None, err, None, None), [])):
            with self.subTest(label=label):
                self.assertEqual(self.said("builder", *given), wanted)

    def test_a_run_of_the_reviewer(self):
        err, answer = b"on stderr\n", "the answer\n"
        for label, given, wanted in (
                ("taken", ("exit", 0, False, err, None, answer), []),
                ("status 0 and not taken: stderr only", ("exit", 0, True, err, None, answer), ["on stderr"]),
                ("status 0, not taken, nothing on stderr: nothing", ("exit", 0, True, b"", None, answer), []),
                ("status 0, not taken, error words", ("exit", 0, True, err, "the CLI's own words", None),
                 ["the CLI's own words"]),
                ("seen late with status 0", (cli_words.LATE, 0, True, err, None, answer), ["on stderr"]),
                ("not well: stderr", ("exit", 1, True, err, None, answer), ["on stderr"]),
                ("not well, nothing on stderr: the answer", ("exit", 1, True, b"", None, answer), ["the answer"]),
                ("the host ended it", ("timeout", None, True, err, "the CLI's own words", answer), [])):
            with self.subTest(label=label):
                self.assertEqual(self.said("reviewer", *given), wanted)

    def test_error_words_are_cut_masked_and_never_taken_for_a_cut_end(self):
        long = "word " * 3000  # more bytes than the end of a pipe that is looked at
        said = self.said("builder", "exit", 1, None, words=long)
        self.assertTrue(said and len(" ".join(said)) <= usage.WORDS, said)
        self.assertTrue(said[0].startswith("word word"))
        secret = "sk-" + "a1B2" * 8
        self.assertEqual(self.said("reviewer", "exit", 1, True, words="api key " + secret + " refused"),
                         ["api key " + cli_words.LEFT_OUT + " refused"])
        # Of a long answer the end is quoted, and its first line, which may be cut, is not.
        answer = "x" * (2 * cli_words.TAIL) + "\nthe last line\n"
        self.assertEqual(self.said("builder", "exit", 0, False, answer=answer), ["the last line"])


for _name in dir(test_host_review.ReviewFixture):
    if _name.startswith("test"):
        setattr(FormFixture, _name, None)

if __name__ == "__main__":
    unittest.main()
