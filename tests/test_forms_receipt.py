"""Receipt version 4: the host's record of a review by a seat that is signed to print in a
form. The kept output is the CLI's whole stream, and the verdict is read again from the
answer that the form's one closing line gives. And `sortie review check --output FORM`."""
import contextlib
import copy
import hashlib
import io
import json
from pathlib import Path

import forms
import support
import test_receipts
import test_review
from sortie_kit import cli, receipts, review, usage
from sortie_kit.layout import Refused
from sortie_kit.receipt_schema import asset, decode, validate_shape


class FormReceiptTests(test_receipts.ReceiptTests):
    # The fixture of the receipt tests, and none of their tests a second time.
    locals().update({name: None for name in dir(test_receipts.ReceiptTests) if name.startswith("test")})

    def kept(self, path, raw):
        place = self.shift / path
        place.parent.mkdir(parents=True, exist_ok=True)
        place.write_bytes(raw)
        return {"path": path, "sha256": hashlib.sha256(raw).hexdigest()}

    def formed(self, form=forms.CLAUDE, record=None, stream=None):
        """A review receipt of version 4 and what is expected of it: the review case of the
        receipt tests, with the reviewer's words inside the stream of its CLI."""
        value, expected = self.case()
        record = record or value["data"]["attempts"][0]["record"]
        raw = forms.STREAMS[form](self.said(record)) if stream is None else stream
        value["data"]["attempts"][0].update(output=form, stdout=self.kept("logs/review.out", raw), record=record,
                                            verdict=record["verdict"])
        value["data"]["outcome"] = record["verdict"]
        value["version"] = expected["version"] = 4
        expected["output"] = form
        return value, expected

    def test_a_review_in_each_form_is_checked_again_from_the_answer_inside_the_kept_stream(self):
        for form in usage.NAMED:
            with self.subTest(form=form):
                value, expected = self.formed(form)
                validate_shape(value, "receipt")
                validate_shape(expected, "expected")
                self.assertDiagnostic(self.validate(value, expected))

    def test_a_kept_stream_that_gives_another_verdict_no_answer_or_is_plain_text_is_refused(self):
        value, expected = self.formed()
        other = self.record(value["data"]["target"], "CHANGES", [self.finding()])
        value["data"]["attempts"][0]["stdout"] = self.kept("logs/review.out", forms.claude(self.said(other)))
        with self.assertRaisesRegex(Refused, "kept review output does not give the verdict"):
            self.validate(value, expected)
        # The reviewer's words as plain text, which is what a version 3 receipt keeps: no stream, no answer.
        record = value["data"]["attempts"][0]["record"]
        said = self.said(self.record(value["data"]["target"]))
        for name, raw in (("plain text", said.encode()), ("no closing line", forms.claude(said).rsplit(b"\n", 2)[0] + b"\n"),
                          ("two closing lines", forms.claude(said) + forms.lines(forms.claude_result(said))),
                          ("a run that failed", forms.claude(said, is_error=True)), ("empty", b"")):
            with self.subTest(name=name):
                value, expected = self.formed(stream=raw)
                with self.assertRaisesRegex(Refused, "kept output of a complete review attempt gives no answer in "
                                                     "the form claude-stream"):
                    self.validate(value, expected)
        # The verdict is never taken from what the stream holds outside its answer.
        hidden = forms.claude("I could not finish.", before=(
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": said}]}},))
        value, expected = self.formed(stream=hidden)
        with self.assertRaisesRegex(Refused, "kept review output does not give the verdict"):
            self.validate(value, expected)

    def test_the_form_of_every_attempt_is_the_signed_reviewers(self):
        value, expected = self.formed(forms.CODEX)
        value["data"]["attempts"][0]["output"] = forms.CLAUDE
        with self.assertRaisesRegex(Refused, "names another form than the signed reviewer's"):
            self.validate(value, expected)
        # Also on an attempt that failed, and on one that never started.
        value, expected = self.formed(forms.CODEX)
        first = dict(value["data"]["attempts"][0], status="failed", verdict=None, record=None,
                     reasons=["the reviewer's output has no review object"])
        value["data"]["attempts"] = [first, dict(value["data"]["attempts"][0], attempt=2)]
        self.assertDiagnostic(self.validate(value, expected))
        value["data"]["attempts"][0]["output"] = forms.AGY
        with self.assertRaisesRegex(Refused, "names another form than the signed reviewer's"):
            self.validate(value, expected)

    def test_version_4_is_a_review_receipt_of_a_seat_with_a_form_and_nothing_else(self):
        value, expected = self.formed()
        # The two agree in their version, as in every other common field.
        with self.assertRaisesRegex(Refused, "stale or mismatched receipt context"):
            self.validate(value, dict({k: v for k, v in expected.items() if k != "output"}, version=3))
        with self.assertRaises(Refused):
            self.validate(dict(value, version=3), expected)
        # An attempt of version 4 names its form; one of version 3 has no such key.
        bare = copy.deepcopy(value)
        del bare["data"]["attempts"][0]["output"]
        for wrong in (bare, dict(copy.deepcopy(bare), version=3) | {"data": value["data"]}):
            with self.assertRaisesRegex(Refused, "missing required fields|unknown fields"):
                validate_shape(wrong, "receipt")
        for bad in ("text", usage.CODEX_TEXT, None, "", 4):
            wrong = copy.deepcopy(value)
            wrong["data"]["attempts"][0]["output"] = bad
            with self.subTest(bad=bad), self.assertRaises(Refused):
                validate_shape(wrong, "receipt")
            with self.subTest(expected=bad), self.assertRaises(Refused):
                validate_shape(dict(expected, output=bad), "expected")
        with self.assertRaisesRegex(Refused, "missing required fields"):
            validate_shape({k: v for k, v in expected.items() if k != "output"}, "expected")
        # No other phase and no other role has a version 4: the shape alone refuses it, for the report too.
        for phase in ("plan", "build", "acknowledgment", "stop"):
            made, wanted = self.case(phase)
            with self.subTest(phase=phase):
                for name, item in (("receipt", dict(made, version=4)), ("expected", dict(wanted, version=4, output=forms.CLAUDE))):
                    with self.assertRaises(Refused):
                        validate_shape(item, name, versions=(1, 2, 3, 4))
        for name, item in (("receipt", dict(value, role="builder")), ("expected", dict(expected, role="builder"))):
            with self.assertRaises(Refused):
                validate_shape(item, name)
        # The templates a seat is given stay version 3.
        for phase in receipts.PHASES:
            self.assertEqual(decode(asset(phase + "-v3.json"))["version"], 3)

    def test_a_text_review_is_version_3_as_before(self):
        value, expected = self.case()
        self.assertEqual((value["version"], expected["version"]), (3, 3))
        self.assertNotIn("output", value["data"]["attempts"][0])
        self.assertDiagnostic(self.validate(value, expected))


class CheckCommandTests(support.LocalTest):
    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                code = cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def test_a_saved_stream_is_checked_by_the_form_named_with_output(self):
        with contextlib.nullcontext(self.root) as root:
            root = Path(root)
            expected, output = root / "expected.json", root / "output.jsonl"
            expected.write_text(json.dumps(dict(marker=test_review.NONCE, target=test_review.COMMIT, prior=[])))
            said = test_review.said(test_review.record())
            check = lambda *more: self.run_cli("review", "check", str(output), "--expected", str(expected), *more)
            for form in usage.NAMED:
                with self.subTest(form=form):
                    output.write_bytes(forms.STREAMS[form](said))
                    code, text = check("--output", form)
                    self.assertEqual((code, json.loads(text)["verdict"]), (0, "ACCEPT"))
                    # Read as text, the stream is no review: the option is what says how it is read.
                    self.assertEqual(check()[0], 1)
            # Plain text where a form is named, and a stream of another form: failed, with the reason.
            for raw, form, why in ((said.encode(), forms.CLAUDE, "a line of it is no JSON object the host reads"),
                                   (forms.codex(said), forms.CLAUDE, "it has no closing line of the CLI"),
                                   (forms.claude(said, is_error=True), forms.CLAUDE, "its CLI says the run did not succeed")):
                output.write_bytes(raw)
                code, text = check("--output", form)
                result = json.loads(text)
                self.assertEqual((code, result["status"], result["verdict"]), (1, "failed", None))
                self.assertEqual(result["reasons"], ["the reviewer's output is not in the form its seat is signed to "
                                                     "print (" + form + "): " + why])
            # The answer is judged as any review: one that breaks the contract fails as it does in text.
            output.write_bytes(forms.claude("no object here"))
            code, text = check("--output", forms.CLAUDE)
            self.assertEqual((code, json.loads(text)["status"]), (1, "failed"))
            self.assertNotIn("not in the form", text)
            self.assertEqual(check("--output", "text")[0], 2)  # no form of that name: the option is left out for text
            self.assertEqual(check("--output", usage.CODEX_TEXT)[0], 2)

    def test_a_stream_above_what_the_host_keeps_of_a_review_is_failed_and_not_read(self):
        with contextlib.nullcontext(self.root) as root:
            root = Path(root)
            expected, output = root / "expected.json", root / "output.jsonl"
            expected.write_text(json.dumps(dict(marker=test_review.NONCE, target=test_review.COMMIT, prior=[])))
            whole = forms.claude(test_review.said(test_review.record()))
            pad = forms.lines({"type": "user", "message": {"content": "x" * (1024 * 1024 - 64)}})
            self.assertEqual(receipts.ARTIFACT_LIMIT, 16 * 1024 * 1024)
            with output.open("wb") as stream:
                for _ in range(17):
                    stream.write(pad)
                stream.write(whole)
            self.assertGreater(output.stat().st_size, receipts.ARTIFACT_LIMIT)
            code, text = self.run_cli("review", "check", str(output), "--expected", str(expected), "--output", forms.CLAUDE)
            result = json.loads(text)
            self.assertEqual((code, result["status"]), (1, "failed"))
            self.assertEqual(result["reasons"], ["the reviewer printed more than the 16 MiB the host keeps of a review "
                                                 "in a form"])
