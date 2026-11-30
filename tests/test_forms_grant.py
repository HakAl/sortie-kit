"""How a seat's output is read, as a profile says it and a seat is signed with it: the two
profile fields, the seat's keys by role, what the built-in profiles pass, and what is said of
a seat that an earlier version signed. The grant's own format is in test_grants.py."""
import json

from sortie_kit import agents, cli_words, grants, signing, usage
from sortie_kit.layout import Refused
from support import LocalTest
from test_agents import profile

PIN = {"path": "/opt/tools/x", "sha256": "0" * 64, "bytes": 1}
# A made-up session id in the shape the host asks for: aaaaaaaa, bbbb, cccc, dddd and twelve times e, with hyphens.
MADE_UP = "-".join(letter * count for letter, count in zip("abcde", (8, 4, 4, 4, 12)))
SESSION = {"form": "claude-transcript", "session": MADE_UP}
REVIEW = dict(review_argv=["review", "--model", "{model}", "{prompt}"], review_model="fixture-model")
# What the built-in profiles passed before a seat was signed with a form, as a kept grant has them.
OLD = {
    ("claude", "headless"): ["--print", "--model", "{model}", "{prompt}"],
    ("claude", "review"): ["--print", "--permission-mode", "plan", "--model", "{model}", "{prompt}"],
    ("codex", "headless"): ["exec", "--sandbox", "workspace-write", "--add-dir", ".git",
                            "--model", "{model}", "--cd", "{cwd}", "{prompt}"],
    ("codex", "headless_network"): ["exec", "--sandbox", "workspace-write", "--add-dir", ".git",
                                    "-c", "sandbox_workspace_write.network_access=true",
                                    "--model", "{model}", "--cd", "{cwd}", "{prompt}"],
    ("codex", "review"): ["exec", "--sandbox", "read-only", "--model", "{model}", "--cd", "{cwd}", "{prompt}"],
    ("agy", "headless"): ["--print", "{prompt}", "--model", "{model}"],
    ("agy", "review"): ["--print", "{prompt}", "--mode", "plan", "--sandbox", "--model", "{model}"],
}


class ProfileFormTests(LocalTest):
    def setUp(self):
        super().setUp()
        self.target = self.repo()
        self.home = self.root / "home"
        self.directory = agents.user_directory(self.home)
        self.directory.mkdir(parents=True)

    def loaded(self, **changes):
        (self.directory / "fixture.json").write_text(json.dumps(profile(**changes)))
        return agents.load("fixture", self.target, home=self.home)

    def builtin(self, name):
        return agents.load(name, self.target, home=self.home)

    def refused(self, pattern, call, *args, **kwargs):
        with self.assertRaisesRegex(Refused, pattern):
            call(*args, **kwargs)

    def test_a_profile_may_say_how_each_headless_start_prints(self):
        for key in ("headless_output", "review_output"):
            for said in (None, "text") + usage.NAMED:
                with self.subTest(key=key, said=said):
                    agents.profile_checked(profile(**REVIEW, **{key: said}))
            for bad in (usage.CODEX_TEXT, "json", "", 5, ["claude-stream"], True, "Claude-Stream", "claude-stream\n"):
                with self.subTest(key=key, bad=bad):
                    self.refused(key + " must be text or one of claude-stream, codex-jsonl, agy-json",
                                 agents.profile_checked, profile(**REVIEW, **{key: bad}))
        agents.profile_checked(profile())  # absent, as every profile written before the fields were

    def test_a_named_form_needs_the_start_it_belongs_to(self):
        self.refused("headless_output names a form, but the profile has no headless_argv",
                     agents.profile_checked, profile(headless_argv=None, headless_output="codex-jsonl"))
        self.refused("review_output names a form, but the profile has no review_argv",
                     agents.profile_checked, profile(review_output="agy-json"))
        # `text` is what a start prints when nothing is said, so it says nothing of a start that is not there.
        agents.profile_checked(profile(headless_argv=None, headless_output="text"))
        agents.profile_checked(profile(review_output="text"))

    def test_the_built_in_profiles_pass_the_option_of_their_form_and_name_it(self):
        claude, codex, agy = (self.builtin(name)["value"] for name in ("claude", "codex", "agy"))
        self.assertEqual(claude["headless_argv"], ["--print", "--output-format", "stream-json", "--verbose",
                                                   "--model", "{model}", "{prompt}"])
        self.assertEqual(claude["review_argv"], ["--print", "--output-format", "stream-json", "--verbose",
                                                 "--permission-mode", "plan", "--model", "{model}", "{prompt}"])
        self.assertEqual(codex["headless_argv"], ["exec", "--json"] + OLD["codex", "headless"][1:])
        self.assertEqual(codex["headless_network_argv"], ["exec", "--json"] + OLD["codex", "headless_network"][1:])
        self.assertEqual(codex["review_argv"], ["exec", "--json"] + OLD["codex", "review"][1:])
        self.assertEqual(agy["headless_argv"], ["--print", "{prompt}", "--output-format", "json", "--model", "{model}"])
        self.assertEqual(agy["review_argv"], ["--print", "{prompt}", "--mode", "plan", "--sandbox",
                                              "--output-format", "json", "--model", "{model}"])
        for value, named in ((claude, usage.CLAUDE_STREAM), (codex, usage.CODEX_JSONL), (agy, usage.AGY_JSON)):
            self.assertEqual((value["headless_output"], value["review_output"]), (named, named), value["name"])
            # The driver's start is a terminal's and is as it was.
            self.assertFalse({"--json", "--output-format", "--print"} & set(value["interactive_argv"]), value["name"])

    def test_a_seat_is_signed_with_the_form_its_profile_names_and_a_text_seat_with_none(self):
        for name, named in (("claude", usage.CLAUDE_STREAM), ("codex", usage.CODEX_JSONL), ("agy", usage.AGY_JSON)):
            found = self.builtin(name)
            for role in ("builder", "reviewer"):
                made = agents.seat(role, found, "m", "f", PIN)
                self.assertEqual(made["output"], named, (name, role))
                self.assertEqual(usage.form(made), named)
                self.assertNotIn("session_log", made)
            driver = agents.seat("driver", found, "m", "f", PIN)
            self.assertEqual(set(driver), agents.SEAT | {"session_log"})
            self.assertIsNone(driver["session_log"])
            self.assertIsNone(usage.form(driver))
        wide = agents.seat("builder", self.builtin("codex"), "m", "f", PIN, network=True)
        self.assertEqual(wide["output"], usage.CODEX_JSONL)  # the form of both headless templates
        # A profile that says `text`, null or nothing signs no key: the seat is read as text.
        for said in (dict(), dict(headless_output=None, review_output=None), dict(headless_output="text", review_output="text")):
            found = self.loaded(**REVIEW, **said)
            for role in ("builder", "reviewer"):
                made = agents.seat(role, found, "fixture-model", "fixture-family", PIN)
                self.assertEqual(set(made), agents.SEAT, (said, role))
                self.assertIsNone(usage.form(made))
        own = self.loaded(**REVIEW, headless_output="agy-json", review_output="claude-stream")
        self.assertEqual(agents.seat("builder", own, "fixture-model", "fixture-family", PIN)["output"], "agy-json")
        self.assertEqual(agents.seat("reviewer", own, "fixture-model", "fixture-family", PIN)["output"], "claude-stream")
        self.assertNotIn("output", agents.seat("driver", own, "fixture-model", "fixture-family", PIN))

    def test_a_seats_keys_are_those_of_its_role(self):
        found = self.loaded(**REVIEW)
        seats = {role: agents.seat(role, found, "fixture-model", "fixture-family", PIN) for role in agents.MODES}
        for role in ("builder", "reviewer"):
            for named in usage.NAMED:
                agents.seat_checked(role, dict(seats[role], output=named))
            # No key is how a text seat is signed: a key that says so, or says nothing, is no seat.
            for bad in (None, "text", usage.CODEX_TEXT, "", 5, ["agy-json"], "agy-json\n"):
                with self.subTest(role=role, bad=bad):
                    self.refused("invalid seat scope", agents.seat_checked, role, dict(seats[role], output=bad))
            for value in (None, SESSION):
                self.refused("invalid seat scope", agents.seat_checked, role, dict(seats[role], session_log=value))
        driver = seats["driver"]
        self.refused("invalid seat scope", agents.seat_checked, "driver", dict(driver, output="claude-stream"))
        # The shape alone is checked here, with no format in hand: the report reads kept grants through it.
        # Whether this version reads a session log is the grant's to say (grants.seats_checked).
        bare = {key: value for key, value in driver.items() if key != "session_log"}
        for sound in (bare, dict(bare, session_log=None), dict(bare, session_log=dict(SESSION))):
            agents.seat_checked("driver", sound)
        for bad in ("", MADE_UP, [], {}, 0, False, dict(SESSION, form="codex-rollout"),
                    dict(SESSION, session=MADE_UP.upper()),
                    dict(SESSION, session=MADE_UP.replace("-", "", 2)),
                    dict(SESSION, session=MADE_UP + "\n"),
                    dict(SESSION, session=None), dict(SESSION, path="/tmp/x.jsonl"), dict(SESSION, root="/tmp"),
                    {"form": "claude-transcript"}, {"session": SESSION["session"]}):
            with self.subTest(bad=bad):
                self.refused("invalid seat scope", agents.seat_checked, "driver", dict(bare, session_log=bad))


class KeptSeatTests(LocalTest):
    """A grant of format 4 holds the arguments the built-in profiles had then, and no form."""
    def kept(self, role, name, key=None):
        found = agents.load(name, "/nowhere", home="/nowhere/home")
        made = agents.seat(role, found, "model-x", "family-x", dict(PIN, path="/opt/tools/" + name))
        made = {k: v for k, v in made.items() if k in agents.SEAT}
        return dict(made, profile_sha256="4" * 64, argv=list(OLD[name, key or agents.MODES[role]]))

    def test_what_a_kept_seat_may_do_is_said_as_it_was(self):
        old = agents.reach("builder", self.kept("builder", "agy"))
        new = agents.reach("builder", agents.seat("builder", agents.load("agy", "/nowhere", home="/nowhere/home"),
                                                  "model-x", "family-x", PIN))
        for lines in (old, new):
            self.assertTrue(lines[0].startswith("no permission, mode or sandbox option is passed"), lines)
        other = dict(self.kept("builder", "agy"), argv=["--print", "{prompt}", "--yolo", "--model", "{model}"])
        self.assertEqual(agents.reach("builder", other)[0], "sortie-kit has not inspected what these arguments allow")
        for name, begins in (("codex", "--sandbox read-only"), ("claude", "--permission-mode plan"),
                             ("agy", "--mode plan --sandbox")):
            self.assertTrue(agents.reach("reviewer", self.kept("reviewer", name))[0].startswith(begins), name)
        said = agents.reach("builder", self.kept("builder", "codex", "headless_network"))
        self.assertIn(agents.CODEX_NETWORK_ON, said)
        self.assertIn(agents.CODEX_NETWORK_OFF, agents.reach("builder", self.kept("builder", "codex")))

    def test_the_knobs_of_a_kept_builder_with_the_network_name_the_form_it_was_started_in(self):
        wide = cli_words.knobs("builder", self.kept("builder", "codex", "headless_network"))
        self.assertIn("headless_network_argv of the profile codex", wide)
        plain = cli_words.knobs("builder", self.kept("builder", "codex"))
        self.assertIn("headless_argv of the profile codex", plain)
        self.assertNotIn("headless_network_argv", plain)

    def test_a_kept_codex_seat_is_read_in_the_text_form_and_no_other_kept_seat_in_any(self):
        self.assertEqual(usage.form(self.kept("builder", "codex")), usage.CODEX_TEXT)
        self.assertEqual(usage.form(self.kept("reviewer", "codex")), usage.CODEX_TEXT)
        for name in ("claude", "agy"):
            self.assertIsNone(usage.form(self.kept("builder", name)))


class SummaryTests(LocalTest):
    def value(self, **names):
        names = dict(dict(driver="claude", builder="codex", reviewer="agy"), **names)
        seats = {}
        for role, name in names.items():
            found = agents.load(name, self.root, home=self.root / "no-home")
            seats[role] = agents.seat(role, found, "model-" + role, "gemini" if role == "reviewer" else "family-" + role,
                                      dict(PIN, path="/opt/tools/" + name))
        return dict(repo="/work/repo", shift_id="20300101T000000Z-abc", direction_sha256="d" * 64, seats=seats,
                    start="2030-01-01T00:00:00+00:00", until="2030-01-01T00:45:00+00:00", review_limit_seconds=600,
                    prices_sha256=None,
                    review_policy=grants.review_policy("model-builder", "family-builder", "model-reviewer", "gemini",
                                                       "picked-other-family"))

    def test_the_signer_reads_how_each_seats_output_is_read_and_what_is_not_signed(self):
        text = signing.summary(self.value())
        for expected in (
                "              /opt/tools/codex exec --json --sandbox workspace-write --add-dir .git "
                "--model model-builder --cd /work/repo PROMPT\n"
                "              Output: read as codex-jsonl.\n",
                "              /opt/tools/agy --print PROMPT --mode plan --sandbox --output-format json "
                "--model model-reviewer\n"
                "              Output: read as agy-json.\n",
                "              /opt/tools/claude --model model-driver PROMPT\n"
                "              Session log: none signed; the driver's tokens are not counted.\n",
                "  Prices:     none signed.\n"):
            self.assertIn(expected, text)
        self.assertEqual(text.count("Output: read as"), 2)  # the driver's terminal is not read
        value = self.value()
        for role in ("builder", "reviewer"):
            del value["seats"][role]["output"]
        self.assertEqual(signing.summary(value).count("              Output: read as text.\n"), 2)
