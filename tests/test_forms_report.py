"""What the report, the wait and the pages say of a shift whose seats are signed to print in
a form: tokens by kind and the cost a CLI itself stated, a review receipt of version 4
read as the host's own, the files of a turn, and that a line which stands only in a CLI's
stream reaches no note, quote, evidence or report."""
from importlib.resources import files
import json
from unittest.mock import patch

import forms
import test_forms_host
from sortie_kit import receipts, report, shift_wait, usage
from sortie_kit.receipt_schema import decode

MIB = 1024 * 1024
LOG = "logs/builder-turn-task-1.log"


class FormShift(test_forms_host.FormFixture):
    def shift_run(self, review=None, close=True):
        """One task by a codex builder and a claude reviewer, both in their forms, to its end."""
        self.signed(builder=forms.CODEX, reviewer=forms.CLAUDE)
        self.begin("defect", running=True)
        self.ends(forms.codex(), err=b"a line on stderr\n")
        while self.task_state()["stage"] != "review":
            self.assertEqual(self.consume_phase()["status"], "advanced")
        state = self.ends(self.stream(forms.CLAUDE) if review is None else review())
        if close:
            self.assertEqual(state["last_review"]["outcome"], "ACCEPT", state["last_review"])
            self.assertEqual(self.action("close")["status"], "closed")
        return state

    def reported(self):
        self.driver.finish("the fixture ends the shift")
        return decode((self.shift / "report.json").read_bytes()), (self.shift / "report.md").read_text()


class FormReportTests(FormShift):
    BACKED = "local acceptance recorded; retained review matches candidate"

    def test_a_shift_in_forms_reads_as_accepted_and_backed_with_tokens_by_kind_and_the_stated_cost(self):
        self.shift_run()
        doc, text = self.reported()
        self.assertEqual(doc["issues"], [])
        self.assertEqual(doc["tasks"][0]["acceptance"], self.BACKED, doc["tasks"][0])
        self.assertIn("ended in ACCEPT", text)
        self.assertNotIn("not backed by the kept evidence", text)
        builder, reviewer = doc["usage"]["by_seat"]
        self.assertEqual(builder["kinds"], {kind: dict(sum=count, counted=1) for kind, count in forms.CODEX_STATED.items()})
        self.assertEqual(reviewer["kinds"], {kind: dict(sum=count, counted=1) for kind, count in forms.CLAUDE_STATED.items()})
        self.assertEqual(reviewer["stated_cost"], dict(micro_usd=221709, counted=1, basis="list"))
        self.assertNotIn("stated_cost", builder)
        self.assertEqual([dict(run) for run in doc["usage"]["runs"]],
                         [dict(seat="builder", task="task", turn=1, **forms.CODEX_RECORD),
                          dict(seat="reviewer", task="task", review=1, attempt=1, **forms.CLAUDE_RECORD)])
        for line in (
                "- Builder (fixture): input 246,984; cached input 218,112; cache write 0; output 1,297; reasoning 582 "
                "tokens, each from 1 of 1 run.",
                "- Reviewer (fixture): input 6; cache read 62,414; cache write 40,679; output 5,274; thinking 3,882 "
                "tokens, each from 1 of 1 run; cost the CLI stated $0.221709, from 1 of 1 run.",
                "- No number is given across seats: the CLIs do not count alike.",
                "| Task | Seat | Run | Input | Cached input | Cache read | Cache write | Output | Thinking | Reasoning "
                "| Cost the CLI stated |",
                "| task | builder | turn 1 | 246,984 | 218,112 |  | 0 | 1,297 |  | 582 |  |",
                "| task | reviewer | review 1, attempt 1 | 6 |  | 62,414 | 40,679 | 5,274 | 3,882 |  | $0.221709 |",
                "A cost is what the claude CLI itself stated for the run, at its list price: no invoice, and nothing of "
                "a subscription."):
            self.assertIn(line + "\n", text)
        self.assertNotIn("No cost is given", text)

    def test_a_cost_with_another_basis_or_none_is_labelled_as_what_it_is(self):
        say = lambda found: " ".join(report.usage_words(found))
        run = dict(seat="reviewer", task="task", review=1, attempt=1)
        seat = lambda **cost: [dict(seat="reviewer", agent="claude", model="m", total=None, counted=0, runs=1,
                                    kinds=dict(input=dict(sum=6, counted=1)), stated_cost=dict(micro_usd=1500000, counted=1, **cost))]
        found = lambda record, **cost: dict(by_seat=seat(**cost), by_task=[], runs=[dict(run, **record)], replayed=False)
        other = dict(forms.CLAUDE_RECORD, cost_basis="subscription",
                     models=[dict(forms.CLAUDE_RECORD["models"][0], cost_basis="subscription")])
        self.assertIn('on the basis it called "subscription"', say(found(other, basis="subscription")))
        self.assertIn("cost the CLI stated $1.500000, from 1 of 1 run", say(found(other, basis="subscription")))
        bare = dict(form=forms.CLAUDE, stated=forms.CLAUDE_STATED, stated_cost_micro_usd=1500000)
        self.assertIn("on a basis it did not state", say(found(bare)))
        # No run stated a cost: the column is not there, and the page says why no cost is given.
        none = dict(by_seat=[dict(seat="builder", agent="codex", model="m", total=None, counted=0, runs=1,
                                  kinds=dict(input=dict(sum=5, counted=1), output=dict(sum=2, counted=1)))],
                    by_task=[], runs=[dict(seat="builder", task="task", turn=1, **forms.CODEX_RECORD)], replayed=False)
        text = say(none)
        self.assertNotIn("Cost the CLI stated", text)
        self.assertIn("No cost is given: no CLI of this shift stated one, and the host has no prices.", text)
        self.assertIn("- Builder (codex, m): input 5; output 2 tokens, each from 1 of 1 run.", text)
        # Sums of kinds that are not from the same runs say each its own.
        uneven = dict(none, by_seat=[dict(none["by_seat"][0], runs=3, kinds=dict(input=dict(sum=5, counted=2),
                                                                               output=dict(sum=2, counted=1)))])
        self.assertIn("- Builder (codex, m): input 5 (from 2 of 3 runs); output 2 (from 1 of 3 runs) tokens.", say(uneven))

    def test_runs_that_do_not_agree_on_a_basis_are_not_said_to_have_stated_none(self):
        say = lambda found: " ".join(report.usage_words(found))
        mixed = "with no one basis that every run with a cost stated"
        cost = lambda **more: dict(micro_usd=3000000, counted=2, **more)
        seat = lambda cost: [dict(seat="reviewer", agent="claude", model="m", total=None, counted=0, runs=2,
                                  kinds=dict(input=dict(sum=12, counted=2)), stated_cost=cost)]
        run = lambda attempt, **record: dict(seat="reviewer", task="task", review=1, attempt=attempt, **record)
        listed = forms.CLAUDE_RECORD
        other = dict(listed, cost_basis="plan", models=[dict(listed["models"][0], cost_basis="plan")])
        bare = dict(form=forms.CLAUDE, stated=forms.CLAUDE_STATED, stated_cost_micro_usd=1500000)
        found = lambda cost, *records, **more: dict(by_seat=seat(cost), by_task=[], replayed=False,
                                                    runs=[run(at + 1, **record) for at, record in enumerate(records)], **more)
        # Two bases, and a basis beside none: neither is "a basis it did not state", and neither is the list price.
        for records in ((listed, other), (listed, bare)):
            text = say(found(cost(), *records))
            self.assertIn(mixed, text)
            self.assertNotIn("did not state", text)
            self.assertNotIn("at its list price", text)
        # Runs that are not all in the list: the seat's sum, which is of every run, decides.
        self.assertIn(mixed, say(found(cost(), listed, listed, more=1)))
        self.assertIn("at its list price", say(found(cost(basis="list"), listed, listed, more=1)))
        self.assertIn(mixed, say(dict(found(cost()), runs=None)))
        self.assertIn("at its list price", say(dict(found(cost(basis="list")), runs=None)))
        self.assertIn("on a basis it did not state", say(found(cost(), bare, bare)))

    def test_a_cost_of_no_shape_the_host_writes_is_no_cost_and_loses_no_report(self):
        say = lambda found: " ".join(report.usage_words(found))
        seat = lambda cost: [dict(seat="reviewer", agent="claude", model="m", total=None, counted=0, runs=1,
                                  kinds=dict(input=dict(sum=6, counted=1)), stated_cost=cost)]
        none = "No cost is given: no CLI of this shift stated one, and the host has no prices."
        for cost in (dict(micro_usd=0, counted=0), dict(micro_usd=-1999999, counted=1), dict(micro_usd=True, counted=1),
                     dict(micro_usd=5, counted=True), dict(), dict(micro_usd=[5], counted={})):
            text = say(dict(by_seat=seat(cost), by_task=[], runs=[], replayed=False))
            self.assertIn(none, text, cost)
            self.assertNotIn("cost the CLI stated", text, cost)
            self.assertNotIn("$", text, cost)
        # A basis that is no word: of a seat and of a run. Nothing raises, and nothing of it is quoted.
        for basis in (["list"], {"a": 1}, 7, True, "two words", "x" * 400):
            text = say(dict(by_seat=seat(dict(micro_usd=1500000, counted=1, basis=basis)), by_task=[], replayed=False,
                            runs=[dict(seat="reviewer", task="task", review=1, attempt=1, form=forms.CLAUDE,
                                       stated=forms.CLAUDE_STATED, stated_cost_micro_usd=1500000, cost_basis=basis)]))
            self.assertIn("A cost is what the claude CLI itself stated for the run, ", text, basis)
            self.assertNotIn("basis it called", text, basis)
            self.assertNotIn("at its list price", text, basis)
        # A run whose cost is no amount is no run with a cost.
        text = say(dict(by_seat=[], by_task=[], replayed=False, runs=[dict(
            seat="reviewer", task="task", review=1, attempt=1, form=forms.CLAUDE, stated=forms.CLAUDE_STATED,
            stated_cost_micro_usd=-5)]))
        self.assertIn(none, text)

    def test_a_sum_of_costs_may_pass_the_bound_of_one_run_and_a_row_that_counts_no_run_has_none(self):
        say = lambda found: " ".join(report.usage_words(found))
        seat = lambda cost, **more: [dict(dict(seat="reviewer", agent="claude", model="m", total=None, counted=0, runs=2,
                                               kinds=dict(input=dict(sum=12, counted=2)), stated_cost=cost), **more)]
        none = "No cost is given: no CLI of this shift stated one, and the host has no prices."
        # Two runs at 600,000 dollars each: every run is within the bound of a run, and their sum is shown.
        self.assertEqual(usage.COST_BOUND, 10 ** 12)
        large = dict(by_seat=seat(dict(micro_usd=1_200_000_000_000, counted=2, basis="list")), by_task=[], runs=None)
        self.assertIn("cost the CLI stated $1,200,000.000000, from 2 of 2 runs", say(large))
        self.assertIn("at its list price", say(large))
        # More than its runs could have stated is no sum the host writes.
        self.assertIn(none, say(dict(large, by_seat=seat(dict(micro_usd=2 * 10 ** 12 + 1, counted=2)))))
        # A row whose line says "no run", or that counts more costs than runs, has no cost in the sentence either.
        for row in (seat(dict(micro_usd=5, counted=1), runs=0), seat(dict(micro_usd=5, counted=1), runs=None),
                    seat(dict(micro_usd=5, counted=1), counted="1"), seat(dict(micro_usd=5, counted=3))):
            text = say(dict(by_seat=row, by_task=[], runs=[], replayed=False))
            self.assertIn(none, text, row)
            self.assertNotIn("$", text, row)
        # A whole list that does not hold the runs the sum is of does not show that none stated a basis.
        text = say(dict(by_seat=seat(dict(micro_usd=3000000, counted=2)), by_task=[], runs=[], replayed=False))
        self.assertIn("with no one basis that every run with a cost stated", text)
        self.assertNotIn("did not state", text)

    def test_a_run_with_no_figure_says_why_in_the_first_column_and_the_one_total_keeps_its_table(self):
        runs = [dict(seat="builder", task="task", turn=1, **forms.CODEX_RECORD),
                dict(seat="builder", task="task", turn=2, form=forms.CODEX, not_reported="not_ended")]
        found = dict(by_seat=[], by_task=[], runs=runs, replayed=False)
        text = "\n".join(report.usage_words(found))
        self.assertIn("| task | builder | turn 2 | not reported: the process did not end on its own with status 0 |  |  |  |  |\n", text)
        old = dict(by_seat=[], by_task=[], replayed=False,
                   runs=[dict(seat="builder", task="task", turn=1, form="codex-text", stated=dict(total=7))])
        self.assertIn("| Task | Seat | Run | Tokens |\n|---|---|---|---|\n| task | builder | turn 1 | 7 |", "\n".join(report.usage_words(old)))

    def test_a_planted_line_of_the_stream_reaches_no_note_quote_evidence_or_report(self):
        """One line that a hook of the user's printed stands in the claude stream, and one that a
        command printed in the codex stream. Both are in the kept logs, which are the CLIs' own
        streams, and nowhere else."""
        self.signed(builder=forms.CLAUDE, reviewer=forms.CLAUDE)
        self.begin("defect", running=True)
        self.ends(forms.claude(), err=b"a line on stderr\n")  # status 0 and receipts/ as before: quoted
        row = self.turn()
        self.assertIn(forms.PLANTED.encode(), (self.shift / row["log"]).read_bytes())
        waited = shift_wait.wait(self.shift, 1, clock=self.clock.now, sleep=self.clock.sleep, now=self.clock.utc)
        note = waited["note"]
        self.assertEqual(waited["last_turn"]["said"], ["The work is done.", "Nothing is left open."])
        self.assertIn("logs/builder-turn-task-1.answer.txt", note)
        while self.task_state()["stage"] != "review":
            self.assertEqual(self.consume_phase()["status"], "advanced")
        failed = forms.claude("API Error: the model is overloaded\n", is_error=True)
        self.ends(failed, err=b"reviewer stderr\n")
        where = self.directory()  # of the second run, made after the first stream was kept
        state = self.ends(failed, err=b"reviewer stderr\n")
        self.assertEqual(state["last_review"]["said"]["lines"], ["API Error: the model is overloaded"])
        doc, text = self.reported()
        held = [json.dumps(self.state()), json.dumps(waited), note, text, json.dumps(doc),
                (self.shift / "current-context.json").read_text()]
        for path in sorted((self.shift / "reviews").rglob("*")):
            if path.is_file():
                held.append(path.read_bytes().decode("utf-8", "replace"))
        self.assertTrue(any(where in path.parents for path in (self.shift / "reviews").rglob("*")))
        for part in held:
            self.assertNotIn(forms.PLANTED, part)
        # The report makes the reviewer's last lines again from the kept stream, by the host's rule.
        self.assertIn("  - API Error: the model is overloaded\n", text)
        self.assertIn("  - The work is done.\n", text)

    def test_the_report_quotes_a_failed_review_in_a_form_from_its_error_output_and_never_from_its_stream(self):
        self.shift_run(review=lambda: self.stream(forms.CLAUDE)[:-2], close=False)  # the closing line cut short
        self.ends(self.stream(forms.CLAUDE)[:-2], code=1, err=b"error: the connection was lost\n")
        doc, text = self.reported()
        self.assertIn("  - error: the connection was lost\n", text)
        self.assertNotIn(forms.PLANTED, text + json.dumps(doc))
        self.assertNotIn('"type"', text)  # no line of JSON of the stream is shown as the CLI's last words

    def test_the_lines_of_a_turn_name_the_answer_and_the_error_output_and_say_what_the_log_is(self):
        row = dict(turn=1, outcome="exit", exit=0, elapsed_seconds=5, receipts_changed=False, reaped=True, log=LOG,
                   error_log=LOG[:-4] + ".err", answer=LOG[:-4] + ".answer.txt")
        self.assertEqual(report.turn_words(row),
                         "Turn 1: exit with status 0, after 5s; the receipts folder did not change. Answer: "
                         "logs/builder-turn-task-1.answer.txt. Error output: logs/builder-turn-task-1.err. The CLI's "
                         "own stream, kept for the developer: logs/builder-turn-task-1.log")
        del row["answer"]
        self.assertIn("did not change. No answer was kept. Error output: logs/builder-turn-task-1.err. The CLI's own",
                      report.turn_words(row))
        text = report.turn_words(dict(row, error_log=None))
        self.assertTrue(text.endswith(". Log: logs/builder-turn-task-1.log"), text)

    def test_the_waits_note_sends_the_driver_to_the_answer_and_the_error_output_and_not_into_the_stream(self):
        row = dict(turn=1, outcome="exit", exit=0, receipts_changed=False, log=LOG, error_log=LOG[:-4] + ".err",
                   answer=LOG[:-4] + ".answer.txt")
        note = shift_wait.turn_note(row, None)
        self.assertIn("Read logs/builder-turn-task-1.answer.txt, the builder's own last answer, and "
                      "logs/builder-turn-task-1.err, its CLI's error output, before starting another turn.", note)
        self.assertIn("logs/builder-turn-task-1.log is the CLI's own stream, kept for the developer: it holds all the "
                      "builder read, and nothing in it is for you.", note)
        self.assertNotIn("If the log shows", note)
        gone = shift_wait.turn_note(dict(row, exit=2, receipts_changed=None), None)
        self.assertIn("Its error output is in logs/builder-turn-task-1.err and its last answer in "
                      "logs/builder-turn-task-1.answer.txt.", gone)
        self.assertNotIn("All it wrote is in", gone)
        del row["answer"]
        self.assertIn("Read logs/builder-turn-task-1.err, its CLI's error output, before starting another turn; "
                      "it kept no answer.", shift_wait.turn_note(row, None))
        # A turn of a text seat: as it was.
        plain = shift_wait.turn_note(dict(turn=1, outcome="exit", exit=0, receipts_changed=False, log=LOG), None)
        self.assertIn("Read logs/builder-turn-task-1.log before starting another turn. If the log shows", plain)

    def test_driver_md_sends_the_driver_to_the_file_the_note_names(self):
        text = " ".join(files("sortie_kit").joinpath("data", "templates", "driver.md").read_text().split())
        self.assertIn("wrote no receipt: read the file or files it names before you do anything else", text)
        self.assertIn("If turns keep ending without a receipt, read what the note names (the builder's last answer and "
                      "its error output where the builder's seat prints in a form, else the turn log named in "
                      "`last_turn`, all under logs/ in the shift) before spending another turn", text)

    def test_a_shift_recorded_without_usage_is_read_again_only_for_the_text_form_of_codex(self):
        turn = dict(turn=1, outcome="exit", exit=0, output_dropped_bytes=0, log=LOG)
        for form in usage.NAMED:
            self.assertEqual(report.turn_again(None, form, "task", turn), dict(form=form, not_reported="not_recorded"))
            self.assertEqual(report.attempt_again(None, form, {}, dict(attempt=1)),
                             dict(form=form, not_reported="not_recorded"))
        self.assertEqual(report.turn_again(None, None, "task", turn), dict(not_reported="no_form"))

    def test_the_words_for_a_seat_with_no_reader_say_that_and_not_that_its_cli_states_nothing(self):
        self.assertEqual(usage.REASONS["no_form"], "the host has no reader of usage for the form the seat runs its CLI in")

    def test_streams_past_the_reports_read_bound_are_a_problem_of_the_evidence_and_back_no_acceptance(self):
        """All that one report reads is bounded (receipts.TOTAL_LIMIT, 64 MiB). A review in a form
        keeps its CLI's whole stream, so a shift can pass it; the report then says so and calls no
        task accepted on bytes it did not read."""
        self.shift_run(review=lambda: self.padded(300 * 1024, self.review_output()))
        self.assertEqual(receipts.TOTAL_LIMIT, 64 * MIB)
        with patch.object(receipts, "TOTAL_LIMIT", 100 * 1024):
            doc, text = self.reported()
        self.assertIn("evidence read limit exceeded", [issue["reason"] for issue in doc["issues"]])
        self.assertEqual(doc["tasks"][0]["acceptance"], "local acceptance recorded but uncorroborated")
        self.assertIn("- Tasks: 0 accepted locally of 1 briefed; 1 more recorded as accepted without backing evidence", text)
        self.assertIn("### task (defect): acceptance recorded, not backed by the kept evidence", text)


for _name in dir(test_forms_host.FormFixture):
    if _name.startswith("test"):
        setattr(FormShift, _name, None)
