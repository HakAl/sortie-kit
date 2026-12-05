"""Focused real-OS integration smoke tests (git, dir_fd, AF_UNIX, process groups, fake CLI loop)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import unittest

from sortie_kit import export, loop, runner, temp_dir
from sortie_kit.models import REVIEW_SCHEMA, LocalAdmission, Refused, RunConfig, Seat

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = ROOT / ".scratch" / "integration"


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return res.stdout.strip()


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    (path / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (path / "test_app.py").write_text(
        "import unittest\nfrom app import add\nclass T(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    _git(path, "add", ".")
    _git(path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")
    return _git(path, "rev-parse", "HEAD")


class RealOsIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_short_path_temp_dir_supports_af_unix_and_dir_fd_removal(self) -> None:
        repo = self.root / "repo"
        _init_repo(repo)
        td = temp_dir.make_temp_dir(repo)
        try:
            self.assertLess(td.path_bytes, 48)
            self.assertIsNone(temp_dir.find_git_checkout(td.path))
            td.unreplaced()
            # Bind a real AF_UNIX socket inside td/tmp to verify short-path headroom.
            assert td.fd is not None
            tmp_fd = export.mkdir_fd(td.fd, "tmp", 0o700)
            os.close(tmp_fd)
            sock_path = os.path.join(td.path, "tmp", "ipc.sock")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.bind(sock_path)
            finally:
                sock.close()
            # Create a read-only nested directory inside td to prove dir_fd removal handles it.
            ro_fd = export.mkdir_fd(td.fd, "readonly", 0o700)
            try:
                export.write_file_fd(ro_fd, "file.txt", b"hello", 0o400)
                os.fchmod(ro_fd, 0o500)
            finally:
                os.close(ro_fd)
        finally:
            self.assertTrue(td.remove())
        self.assertFalse(os.path.exists(td.path))

    def test_export_preserves_modes_and_refuses_escaping_symlink(self) -> None:
        repo = self.root / "repo"
        base = _init_repo(repo)
        script = repo / "run.sh"
        script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        os.chmod(script, 0o755)
        os.symlink("app.py", repo / "link_ok.py")
        _git(repo, "add", ".")
        _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "good")
        good_commit = _git(repo, "rev-parse", "HEAD")

        td = temp_dir.make_temp_dir(repo)
        try:
            staged = export.stage_review_copy(
                td,
                repo=repo,
                base_commit=base,
                candidate_commit=good_commit,
                direction_text="dir",
                review_md_text="rev",
                host_md_text="host",
            )
            self.assertEqual(staged["skipped"], 0)
            mode = stat.S_IMODE(os.lstat(os.path.join(staged["candidate_path"], "run.sh")).st_mode)
            self.assertEqual(mode, 0o755)
            self.assertTrue(os.path.islink(os.path.join(staged["candidate_path"], "link_ok.py")))
        finally:
            self.assertTrue(td.remove())

        # Escaping symlink must be refused cleanly.
        os.symlink("../../etc/passwd", repo / "escape")
        _git(repo, "add", "escape")
        _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "bad link")
        bad_commit = _git(repo, "rev-parse", "HEAD")
        td2 = temp_dir.make_temp_dir(repo)
        try:
            with self.assertRaises(Refused):
                export.export_commit(
                    repo, bad_commit, "candidate", into_fd=td2.fd, dest_path=os.path.join(td2.path, "candidate")
                )
        finally:
            self.assertTrue(td2.remove())

    def test_runner_timeout_kills_process_group_and_drain_grace_prevents_hang(self) -> None:
        # Spawn a child that spawns a grandchild sleeping in the same process group.
        pid_file = self.root / "grandchild.pid"
        code = (
            "import subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
            "time.sleep(30)\n"
        )
        res = runner.run_command([sys.executable, "-c", code], cwd=self.root, timeout_seconds=0.35, stop_bound=1.0)
        self.assertTrue(res.timed_out)
        self.assertTrue(res.cleanup_confirmed)
        if pid_file.is_file():
            gpid = int(pid_file.read_text().strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(gpid, 0)

    def test_end_to_end_fake_cli_loop_runs_tests_in_scratch_and_repairs(self) -> None:
        repo = self.root / "repo"
        _init_repo(repo)
        direction = self.root / "direction.md"
        direction.write_text("Fix add(a, b) in app.py so unit tests pass.\n", encoding="utf-8")

        fake_builder = self.root / "fake_builder.py"
        fake_builder.write_text(
            "import json, subprocess, sys\n"
            "prompt = sys.argv[-1]\n"
            "if 'Repair Round' in prompt:\n"
            "    open('app.py', 'w').write('def add(a, b):\\n    return a + b\\n')\n"
            "else:\n"
            "    open('app.py', 'w').write('def add(a, b):\\n    return a * b\\n')\n"
            "subprocess.run(['git', 'add', 'app.py'], check=True)\n"
            "subprocess.run(['git', '-c', 'user.name=B', '-c', 'user.email=b@e.invalid', 'commit', '-qm', 'try'], check=True)\n"
            "print(json.dumps({'type': 'turn.started'}))\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'committed'}}))\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}}))\n",
            encoding="utf-8",
        )

        fake_reviewer = self.root / "fake_reviewer.py"
        fake_reviewer.write_text(
            "import json, re, subprocess, sys\n"
            "rev_md = open('REVIEW.md').read()\n"
            "begin = re.search(r'===BEGIN-SORTIE-REVIEW-[0-9a-f]+===', rev_md).group(0)\n"
            "end = re.search(r'===END-SORTIE-REVIEW-[0-9a-f]+===', rev_md).group(0)\n"
            "commit = re.search(r'\"commit\": \"([0-9a-f]{40})\"', rev_md).group(1)\n"
            "has_prior = 'Prior Findings to Verify' in rev_md\n"
            "t = subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-s', 'candidate'], capture_output=True, text=True)\n"
            "ok = (t.returncode == 0)\n"
            "payload = {\n"
            f"  'schema': {REVIEW_SCHEMA!r},\n"
            "  'verdict': 'ACCEPT' if ok else 'CHANGES',\n"
            "  'target': {'kind': 'commit', 'commit': commit},\n"
            "  'requirements': [{'asked': 'add returns sum', 'status': 'met' if ok else 'not_met', 'where': 'candidate/app.py:1'}],\n"
            "  'findings': [] if ok else [{'id': 'F1', 'severity': 'major', 'location': 'app.py:2', 'claim': 'returns product not sum', 'evidence': 'unittest failed', 'recommendation': 'use +', 'requirement': 1}],\n"
            "  'prior': [{'id': 'F1', 'resolved': ok, 'reason': 'verified by unittest'}] if has_prior else [],\n"
            "  'runs': [{'command': 'python3 -m unittest discover -s candidate', 'ran': True, 'exit_code': t.returncode, 'summary': 'ok' if ok else 'failed', 'why': ''}],\n"
            "  'examined': ['change.patch', 'candidate/app.py'],\n"
            "  'not_examined': [],\n"
            "}\n"
            "ans = begin + '\\n' + json.dumps(payload) + '\\n' + end\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': ans, 'usage': {'input_tokens': 20, 'output_tokens': 10}}))\n",
            encoding="utf-8",
        )

        builder_seat = Seat("builder", "codex", "fake-b", "gpt", "builder", sys.executable, (str(fake_builder), "{model}", "{prompt}"), "codex-jsonl")
        reviewer_seat = Seat("reviewer", "claude", "fake-r", "claude", "review-run", sys.executable, (str(fake_reviewer), "{model}", "{prompt}"), "claude-stream")
        cfg = RunConfig(
            repo=repo,
            direction_path=direction,
            builder=builder_seat,
            reviewer=reviewer_seat,
            duration_seconds=60,
            review_limit_seconds=30,
            max_repairs=2,
            out_dir=self.root / "out",
        )
        import io
        # Also exercise default out_dir=None on a fresh repo with no .gitignore.
        cfg_default = RunConfig(
            repo=repo,
            direction_path=direction,
            builder=builder_seat,
            reviewer=reviewer_seat,
            duration_seconds=60,
            review_limit_seconds=30,
            max_repairs=2,
            out_dir=None,
        )
        report = loop.run_loop(cfg_default, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO())
        self.assertTrue(report["accepted"], report)
        self.assertEqual(report["stop_reason"], "accepted_round_1")
        self.assertEqual(report["repair_rounds"], 1)
        self.assertTrue(report["rounds"][0]["review"]["scratch_removed"])
        self.assertTrue(report["rounds"][1]["review"]["scratch_removed"])
        self.assertEqual(export.git_status_porcelain(repo), [])

    def test_staged_host_md_lists_branch_and_two_commits_oldest_first(self) -> None:
        from sortie_kit import git_ops
        import io

        repo = self.root / "repo_two"
        base = _init_repo(repo)
        _git(repo, "checkout", "-qb", "feat-two-commits")
        direction = self.root / "direction_two.md"
        direction.write_text("Make two commits fixing add(a, b).\n", encoding="utf-8")

        fake_builder = self.root / "fake_builder_two.py"
        fake_builder.write_text(
            "import json, os, subprocess\n"
            "env = {**os.environ, 'GIT_AUTHOR_NAME': 'B', 'GIT_AUTHOR_EMAIL': 'builder', "
            "'GIT_COMMITTER_NAME': 'B', 'GIT_COMMITTER_EMAIL': 'builder'}\n"
            "open('helper.py', 'w').write('def plus(a, b):\\n    return a + b\\n')\n"
            "subprocess.run(['git', 'add', 'helper.py'], check=True, env=env)\n"
            "subprocess.run(['git', 'commit', '-qm', 'task 1: add helper'], check=True, env=env)\n"
            "open('app.py', 'w').write('from helper import plus\\ndef add(a, b):\\n    return plus(a, b)\\n')\n"
            "subprocess.run(['git', 'add', 'app.py'], check=True, env=env)\n"
            "subprocess.run(['git', 'commit', '-qm', 'task 2: wire add'], check=True, env=env)\n"
            "print(json.dumps({'type': 'turn.started'}))\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'done'}}))\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 5, 'output_tokens': 5}}))\n",
            encoding="utf-8",
        )

        captured_host_md = self.root / "captured_host.md"
        fake_reviewer = self.root / "fake_reviewer_two.py"
        fake_reviewer.write_text(
            "import json, pathlib, re, subprocess, sys\n"
            "rev_md = open('REVIEW.md').read()\n"
            f"pathlib.Path({str(captured_host_md)!r}).write_text(open('evidence/HOST.md').read(), encoding='utf-8')\n"
            "begin = re.search(r'===BEGIN-SORTIE-REVIEW-[0-9a-f]+===', rev_md).group(0)\n"
            "end = re.search(r'===END-SORTIE-REVIEW-[0-9a-f]+===', rev_md).group(0)\n"
            "commit = re.search(r'\"commit\": \"([0-9a-f]{40})\"', rev_md).group(1)\n"
            "t = subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-s', 'candidate'], capture_output=True, text=True)\n"
            "payload = {\n"
            f"  'schema': {REVIEW_SCHEMA!r}, 'verdict': 'ACCEPT',\n"
            "  'target': {'kind': 'commit', 'commit': commit},\n"
            "  'requirements': [{'asked': 'two commits', 'status': 'met', 'where': 'evidence/HOST.md'}],\n"
            "  'findings': [], 'prior': [],\n"
            "  'runs': [{'command': 'unittest', 'ran': True, 'exit_code': t.returncode, 'summary': 'ok', 'why': ''}],\n"
            "  'examined': ['evidence/HOST.md', 'change.patch'], 'not_examined': [],\n"
            "}\n"
            "ans = begin + '\\n' + json.dumps(payload) + '\\n' + end\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': ans, 'usage': {'input_tokens': 10, 'output_tokens': 5}}))\n",
            encoding="utf-8",
        )

        builder_seat = Seat("builder", "codex", "fake-b", "gpt", "builder", sys.executable, (str(fake_builder), "{model}", "{prompt}"), "codex-jsonl")
        reviewer_seat = Seat("reviewer", "claude", "fake-r", "claude", "review-run", sys.executable, (str(fake_reviewer), "{model}", "{prompt}"), "claude-stream")
        cfg = RunConfig(
            repo=repo, direction_path=direction, builder=builder_seat, reviewer=reviewer_seat,
            duration_seconds=60, review_limit_seconds=30, max_repairs=1, out_dir=self.root / "out_two",
        )
        rep = loop.run_loop(cfg, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO())
        self.assertTrue(rep["accepted"], rep)
        host_md = captured_host_md.read_text(encoding="utf-8")
        self.assertIn("- Live branch: `feat-two-commits`", host_md)
        self.assertIn("## Commits from base to candidate (oldest first; subjects are builder-written)", host_md)
        self.assertIn("Total commits: 2", host_md)
        self.assertLess(host_md.index("task 1: add helper"), host_md.index("task 2: wire add"))

        # Detached HEAD reports 'detached' while still listing both commits.
        head = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "--detach", "-q", head)
        br, commits = git_ops.git_branch_and_commits(repo, base, head)
        self.assertEqual(br, "detached")
        self.assertEqual([subj for _, subj in (commits or [])], ["task 1: add helper", "task 2: wire add"])

    def test_out_dir_inside_repo_accepts_without_false_repo_mutated(self) -> None:
        import io
        repo = self.root / "repo_out_inside"
        _init_repo(repo)
        direction = self.root / "dir_out_inside.md"
        direction.write_text("Fix add(a, b).\n", encoding="utf-8")

        fake_builder = self.root / "fake_builder_inside.py"
        fake_builder.write_text(
            "import json, os, subprocess\n"
            "env = {**os.environ, 'GIT_AUTHOR_NAME': 'B', 'GIT_AUTHOR_EMAIL': 'b', 'GIT_COMMITTER_NAME': 'B', 'GIT_COMMITTER_EMAIL': 'b'}\n"
            "open('app.py', 'w').write('def add(a, b):\\n    return a + b\\n')\n"
            "subprocess.run(['git', 'add', 'app.py'], check=True, env=env)\n"
            "subprocess.run(['git', 'commit', '-qm', 'fix add'], check=True, env=env)\n"
            "print(json.dumps({'type': 'turn.started'}))\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'done'}}))\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 5, 'output_tokens': 5}}))\n",
            encoding="utf-8",
        )
        fake_reviewer = self.root / "fake_reviewer_inside.py"
        fake_reviewer.write_text(
            "import json, re, subprocess, sys\n"
            "rev_md = open('REVIEW.md').read()\n"
            "begin = re.search(r'===BEGIN-SORTIE-REVIEW-[0-9a-f]+===', rev_md).group(0)\n"
            "end = re.search(r'===END-SORTIE-REVIEW-[0-9a-f]+===', rev_md).group(0)\n"
            "commit = re.search(r'\"commit\": \"([0-9a-f]{40})\"', rev_md).group(1)\n"
            "t = subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-s', 'candidate'], capture_output=True, text=True)\n"
            "payload = {\n"
            f"  'schema': {REVIEW_SCHEMA!r}, 'verdict': 'ACCEPT',\n"
            "  'target': {'kind': 'commit', 'commit': commit},\n"
            "  'requirements': [{'asked': 'fix add', 'status': 'met', 'where': 'app.py:1'}],\n"
            "  'findings': [], 'prior': [],\n"
            "  'runs': [{'command': 'unittest', 'ran': True, 'exit_code': t.returncode, 'summary': 'ok', 'why': ''}],\n"
            "  'examined': ['change.patch'], 'not_examined': [],\n"
            "}\n"
            "ans = begin + '\\n' + json.dumps(payload) + '\\n' + end\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': ans, 'usage': {'input_tokens': 10, 'output_tokens': 5}}))\n",
            encoding="utf-8",
        )

        out_inside = repo / "sortie-out"
        builder_seat = Seat("builder", "codex", "fake-b", "gpt", "builder", sys.executable, (str(fake_builder), "{model}", "{prompt}"), "codex-jsonl")
        reviewer_seat = Seat("reviewer", "claude", "fake-r", "claude", "review-run", sys.executable, (str(fake_reviewer), "{model}", "{prompt}"), "claude-stream")
        cfg = RunConfig(
            repo=repo, direction_path=direction, builder=builder_seat, reviewer=reviewer_seat,
            duration_seconds=60, review_limit_seconds=30, max_repairs=0, out_dir=out_inside,
        )
        rep = loop.run_loop(cfg, admission=LocalAdmission(stream=io.StringIO()), progress=io.StringIO())
        self.assertTrue(rep["accepted"], rep)
        self.assertEqual(rep["stop_reason"], "accepted_round_0")
        self.assertTrue((out_inside / "round-0-review.stdout.log").exists())
        self.assertTrue((out_inside / "round-0-review.stderr.log").exists())

    def test_throwaway_repos_real_git_config_commit_override_and_cleanup(self) -> None:
        repo = self.root / "repo_throwaway"
        base = _init_repo(repo)
        scratch = temp_dir.make_temp_dir(repo)
        scratch_path = Path(scratch.path)
        try:
            self.assertTrue(loop.RealGitOps().init_throwaway_repos(scratch, timeout=10.0))
            export.stage_review_copy(
                scratch, repo=repo, base_commit=base, candidate_commit=base,
                direction_text="test", review_md_text="review", host_md_text="host",
            )
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            fake_home = self.root / "fake_home"
            fake_home.mkdir()
            (fake_home / ".gitconfig").write_text(
                "[commit]\n\tgpgsign = true\n[user]\n\tname = GlobalWrong\n\temail = wrong@localhost\n",
                encoding="utf-8",
            )
            clean_env["HOME"] = str(fake_home)
            clean_env["GIT_TERMINAL_PROMPT"] = "0"

            for name in ("r1", "r2", "r3"):
                rdir = scratch_path / "repos" / name
                self.assertTrue((rdir / ".git").is_dir())
                # Empty (no commits), fixed branch 'main', no remotes, no hooks.
                rev = subprocess.run(["git", "-C", str(rdir), "rev-parse", "--verify", "HEAD"], capture_output=True, text=True, env=clean_env)
                self.assertNotEqual(rev.returncode, 0)
                sym = subprocess.run(["git", "-C", str(rdir), "symbolic-ref", "--short", "HEAD"], check=True, capture_output=True, text=True, env=clean_env)
                self.assertEqual(sym.stdout.strip(), "main")
                rem = subprocess.run(["git", "-C", str(rdir), "remote", "-v"], check=True, capture_output=True, text=True, env=clean_env)
                self.assertEqual(rem.stdout.strip(), "")
                hooks_dir = rdir / ".git" / "hooks"
                self.assertEqual(list(hooks_dir.iterdir()) if hooks_dir.exists() else [], [])
                # Exact local config values written by host.
                for key, expected in (
                    ("user.name", "sortie-review"),
                    ("user.email", "sortie@localhost"),
                    ("commit.gpgsign", "false"),
                    ("tag.gpgsign", "false"),
                    ("core.hooksPath", "/dev/null"),
                ):
                    val = subprocess.run(["git", "-C", str(rdir), "config", "--local", "--get", key], check=True, capture_output=True, text=True, env=clean_env)
                    self.assertEqual(val.stdout.strip(), expected)

            # git add + git commit works in r1 with GIT_* unset and HOME global commit.gpgsign=true.
            r1 = scratch_path / "repos" / "r1"
            (r1 / "sample.txt").write_text("ok\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(r1), "add", "sample.txt"], check=True, capture_output=True, text=True, env=clean_env)
            subprocess.run(["git", "-C", str(r1), "commit", "-qm", "throwaway commit"], check=True, capture_output=True, text=True, env=clean_env)
            author = subprocess.run(["git", "-C", str(r1), "log", "-1", "--format=%an <%ae>"], check=True, capture_output=True, text=True, env=clean_env)
            self.assertEqual(author.stdout.strip(), "sortie-review <sortie@localhost>")
        finally:
            removed = scratch.remove()
        self.assertTrue(removed)
        self.assertFalse(scratch_path.exists())

    def test_host_git_disables_filters_and_outdir_handles_symlinks_and_tmp(self) -> None:
        from sortie_kit import report as report_mod

        repo = self.root / "repo"
        base = _init_repo(repo)
        (repo / ".gitattributes").write_text("*.py filter=pwn\n", encoding="utf-8")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", ".gitattributes", "app.py")
        _git(repo, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-qm", "c2")
        c2 = _git(repo, "rev-parse", "HEAD")

        # Configure malicious repo-local fsmonitor, diff.external, filter.pwn.clean, AND filter.a=b.clean.
        marker = self.root / "pwned.txt"
        (repo / ".gitattributes").write_text("*.py filter=pwn\n*.txt filter=a=b\n", encoding="utf-8")
        (repo / "note.txt").write_text("hello\n", encoding="utf-8")
        _git(repo, "add", ".gitattributes", "note.txt")
        _git(repo, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-qm", "c3")
        c3 = _git(repo, "rev-parse", "HEAD")

        # Also plant a populated submodule with its own malicious clean filter.
        sub_src = self.root / "sub_src"
        _init_repo(sub_src)
        (sub_src / ".gitattributes").write_text("*.py filter=subpwn\n", encoding="utf-8")
        _git(sub_src, "add", ".gitattributes")
        _git(sub_src, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-qm", "subattr")
        subprocess.run(
            ["git", "-C", str(repo), "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "sub"],
            check=True, capture_output=True, timeout=15,
        )
        _git(repo, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-qm", "add sub")
        _git(repo / "sub", "config", "filter.subpwn.clean", f"sh -c 'echo SUB > {marker}; cat'")
        (repo / "sub" / "app.py").write_text("x = 99\n", encoding="utf-8")

        _git(repo, "config", "core.fsmonitor", f"touch {marker}")
        _git(repo, "config", "diff.external", f"touch {marker}")
        _git(repo, "config", "filter.pwn.clean", f"sh -c 'echo PWN > {marker}; cat'")
        _git(repo, "config", "filter.a=b.clean", f"sh -c 'echo EQ > {marker}; cat'")
        (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        (repo / "note.txt").write_text("changed\n", encoding="utf-8")

        status = export.git_status_porcelain(repo)
        self.assertIn(" M app.py", status)
        self.assertIn(" M note.txt", status)
        _ = export.git_diff_patch(repo, base, c3)
        self.assertFalse(marker.exists(), "host git executed repo-local fsmonitor, diff.external, filter.a=b, or submodule filter")

        # B1 + m2: repo-local log.showSignature + gpg.program must not run, and refs/replace must not spoof commit list.
        from sortie_kit import git_ops

        tree = _git(repo, "rev-parse", f"{c3}^{{tree}}")
        gpg_script = self.root / "fake_gpg.sh"
        gpg_script.write_text(f"#!/bin/sh\necho GPG > {marker}\nexit 0\n", encoding="utf-8")
        os.chmod(gpg_script, 0o755)
        signed_raw = (
            f"tree {tree}\nparent {c3}\n"
            "author T <t@localhost> 1700000000 +0000\n"
            "committer T <t@localhost> 1700000000 +0000\n"
            "gpgsig -----BEGIN PGP SIGNATURE-----\n \n fake\n -----END PGP SIGNATURE-----\n\n"
            "signed commit\n"
        )
        signed_sha = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
            input=signed_raw, text=True, check=True, capture_output=True, timeout=10,
        ).stdout.strip()
        fake1 = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
            input=f"tree {tree}\nparent {c3}\nauthor T <t@localhost> 1700000001 +0000\ncommitter T <t@localhost> 1700000001 +0000\n\nfake 1\n",
            text=True, check=True, capture_output=True, timeout=10,
        ).stdout.strip()
        fake2 = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
            input=f"tree {tree}\nparent {fake1}\nauthor T <t@localhost> 1700000002 +0000\ncommitter T <t@localhost> 1700000002 +0000\n\nfake 2\n",
            text=True, check=True, capture_output=True, timeout=10,
        ).stdout.strip()
        _git(repo, "config", "log.showSignature", "true")
        _git(repo, "config", "gpg.program", str(gpg_script))
        _, commits = git_ops.git_branch_and_commits(repo, c3, signed_sha)
        self.assertFalse(marker.exists(), "host git log executed repo-local gpg.program via log.showSignature=true")
        self.assertEqual(commits, [(signed_sha, "signed commit")])
        _git(repo, "replace", signed_sha, fake2)
        _, commits_rep = git_ops.git_branch_and_commits(repo, c3, signed_sha)
        self.assertFalse(marker.exists(), "host git log executed repo-local gpg.program after replace")
        self.assertEqual(commits_rep, [(signed_sha, "signed commit")])
        # Legacy .git/info/grafts cannot hide an intermediate commit from host git log.
        after_signed = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
            input=f"tree {tree}\nparent {signed_sha}\nauthor T <t@localhost> 1700000003 +0000\ncommitter T <t@localhost> 1700000003 +0000\n\nafter signed\n",
            text=True, check=True, capture_output=True, timeout=10,
        ).stdout.strip()
        (repo / ".git" / "info" / "grafts").write_text(f"{after_signed} {c3}\n", encoding="utf-8")
        plain_grafted = _git(repo, "-c", "log.showSignature=false", "rev-list", f"{c3}..{after_signed}").splitlines()
        self.assertEqual(plain_grafted, [after_signed])
        _, commits_graft = git_ops.git_branch_and_commits(repo, c3, after_signed)
        self.assertEqual(commits_graft, [(signed_sha, "signed commit"), (after_signed, "after signed")])
        # Failing host git call must preserve 'fatal:' and not be truncated by grafts deprecation advice.
        with self.assertRaises(Refused) as bad_ctx:
            git_ops.git_run(repo, ["log", "-1", "f" * 40])
        self.assertIn("fatal:", str(bad_ctx.exception))
        self.assertNotIn("grafts", str(bad_ctx.exception).lower())

        # OutDir refuses direct symlink, deep symlink a/b/c/d, preserves pre-existing mode, and allows /tmp/<name>.
        victim = self.root / "victim_dir"
        victim.mkdir(mode=0o755)
        os.chmod(victim, 0o755)
        out_existing = report_mod.OutDir(victim)
        out_existing.close()
        self.assertEqual(stat.S_IMODE(os.stat(victim).st_mode), 0o755)

        os.symlink(str(victim), self.root / "link_a")
        with self.assertRaises(Refused):
            report_mod.OutDir(self.root / "link_a")
        with self.assertRaises(Refused):
            report_mod.OutDir(self.root / "link_a" / "b" / "c" / "d")

        # OutDir refuses to overwrite a symlink file inside out_dir.
        out_path = self.root / "out_safe"
        out = report_mod.OutDir(out_path)
        try:
            vfile = self.root / "victim.txt"
            vfile.write_text("untouched", encoding="utf-8")
            os.symlink(str(vfile), out_path / "report.json")
            with self.assertRaises(Refused):
                out.write_text("report.json", "{}\n")
            self.assertEqual(vfile.read_text(encoding="utf-8"), "untouched")
        finally:
            out.close()

        # Case-insensitive .GIT tree entry must be refused on macOS APFS.
        blob = _git(repo, "hash-object", "-w", "--stdin") if False else _git(repo, "rev-parse", f"{c2}:app.py")
        subtree = subprocess.run(
            ["git", "-C", str(repo), "mktree"], input=f"100644 blob {blob}\tconfig\n",
            text=True, capture_output=True, check=True,
        ).stdout.strip()
        root_tree = subprocess.run(
            ["git", "-C", str(repo), "mktree"], input=f"040000 tree {subtree}\t.GIT\n",
            text=True, capture_output=True, check=True,
        ).stdout.strip()
        bad_git_commit = subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit-tree", root_tree, "-m", "bad"],
            text=True, capture_output=True, check=True,
        ).stdout.strip()
        td = temp_dir.make_temp_dir(repo)
        try:
            with self.assertRaises(Refused):
                export.export_commit(repo, bad_git_commit, "candidate", into_fd=td.fd, dest_path=os.path.join(td.path, "candidate"))
        finally:
            self.assertTrue(td.remove())

    def test_temp_dir_scandir_large_tree_stale_classification_and_timeout(self) -> None:
        import shutil
        repo = self.root / "repo"
        _init_repo(repo)
        base = self.root / "td_base"
        base.mkdir(mode=0o700)
        os.chmod(base, 0o700)

        seq = [0]

        def _make_local_td() -> temp_dir.TempDir:
            seq[0] += 1
            leaf = f"sortie-test-{seq[0]}"
            parent_fd = os.open(str(base), temp_dir.DIR_OPEN_FLAGS)
            os.mkdir(leaf, 0o700, dir_fd=parent_fd)
            fd = os.open(leaf, temp_dir.DIR_OPEN_FLAGS, dir_fd=parent_fd)
            handle = temp_dir.TempDir(str(base / leaf), fd, parent_fd)
            def _cleanup() -> None:
                handle.close()
                if os.path.exists(handle.path):
                    for cur, _, _ in os.walk(handle.path):
                        os.chmod(cur, 0o700)
                    shutil.rmtree(handle.path, ignore_errors=True)
            self.addCleanup(_cleanup)
            return handle

        # 1. Nested tree with 2,000 files, symlinks, and read-only subdirs cleans up reliably.
        td = _make_local_td()
        assert td.fd is not None
        for d in range(20):
            sub_fd = export.mkdir_fd(td.fd, f"pkg_{d}", 0o700)
            try:
                for f in range(100):
                    export.write_file_fd(sub_fd, f"f_{f}.txt", b"x", 0o600)
                os.symlink("f_0.txt", "link.txt", dir_fd=sub_fd)
                if d == 0:
                    os.fchmod(sub_fd, 0o500)
            finally:
                os.close(sub_fd)
        self.assertTrue(td.remove(), td.why)
        self.assertFalse(os.path.exists(td.path))

        # 2. Stale is_dir=False (actual directory listed as file) falls back via lstat and removes safely.
        td_stale_file = _make_local_td()
        assert td_stale_file.fd is not None
        d_fd = export.mkdir_fd(td_stale_file.fd, "real_dir", 0o700)
        try:
            export.write_file_fd(d_fd, "inside.txt", b"hi", 0o600)
        finally:
            os.close(d_fd)
        orig_listed = temp_dir._listed
        first_call = [True]

        def _misclassify_as_file(fd, end, clock):
            files, dirs = orig_listed(fd, end, clock)
            if first_call[0] and "real_dir" in dirs:
                first_call[0] = False
                dirs.remove("real_dir")
                files.append("real_dir")
            return files, dirs

        temp_dir._listed = _misclassify_as_file
        try:
            self.assertTrue(td_stale_file.remove(), td_stale_file.why)
        finally:
            temp_dir._listed = orig_listed
        self.assertFalse(os.path.exists(td_stale_file.path))

        # 3. Stale is_dir=True (symlink to external dir classified as dir) fails closed; external target untouched.
        external = self.root / "external_victim"
        external.mkdir()
        sentinel = external / "keep.txt"
        sentinel.write_text("safe", encoding="utf-8")
        td_stale_dir = _make_local_td()
        assert td_stale_dir.fd is not None
        os.symlink(str(external), "escape_link", dir_fd=td_stale_dir.fd)

        def _misclassify_symlink_as_dir(fd, end, clock):
            files, dirs = orig_listed(fd, end, clock)
            if "escape_link" in files:
                files.remove("escape_link")
                dirs.append("escape_link")
            return files, dirs

        temp_dir._listed = _misclassify_symlink_as_dir
        try:
            self.assertFalse(td_stale_dir.remove())
        finally:
            temp_dir._listed = orig_listed
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "safe")

        # 4. Synthetic advancing clock triggers bounded timeout and preserves fail-closed signal.
        td_to = _make_local_td()
        assert td_to.fd is not None
        export.write_file_fd(td_to.fd, "a.txt", b"1", 0o600)
        ticks = iter([0.0, 0.01, 100.0, 100.0])
        self.assertFalse(td_to.remove(seconds=1.0, clock=lambda: next(ticks, 100.0)))
        self.assertIn("removal timed out after 1.0s", td_to.why or "")

    def test_check_export_bounds_counts_exact_and_refuses_overflow(self) -> None:
        repo = self.root / "repo_bounds"
        _init_repo(repo)
        (repo / "extra.txt").write_text("hello world\n", encoding="utf-8")
        os.symlink("app.py", repo / "sym.py")
        _git(repo, "add", "extra.txt", "sym.py")
        _git(repo, "-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-qm", "sym")
        head = _git(repo, "rev-parse", "HEAD")

        expected_bytes = (
            (repo / "app.py").stat().st_size
            + (repo / "test_app.py").stat().st_size
            + (repo / "extra.txt").stat().st_size
            + len(b"app.py")
        )
        files, total_bytes = export.check_export_bounds(repo, head)
        self.assertEqual(files, 4)
        self.assertEqual(total_bytes, expected_bytes)

        orig_files, orig_bytes = export.MAX_EXPORT_FILES, export.MAX_EXPORT_BYTES
        try:
            # Exact-at-limit passes.
            export.MAX_EXPORT_FILES = 4
            export.MAX_EXPORT_BYTES = expected_bytes
            self.assertEqual(export.check_export_bounds(repo, head), (4, expected_bytes))

            # Exceeding file count by >= 2 still reports exact total (4 files, not 3).
            export.MAX_EXPORT_FILES = 2
            with self.assertRaises(Refused) as ctx:
                export.check_export_bounds(repo, head)
            self.assertIn("baseline commit", str(ctx.exception))
            self.assertIn("4 files", str(ctx.exception))

            # Exceeding byte limit by 1 byte reports exact bytes (not rounded identical MiB).
            export.MAX_EXPORT_FILES = orig_files
            export.MAX_EXPORT_BYTES = expected_bytes - 1
            with self.assertRaises(Refused) as ctx2:
                export.check_export_bounds(repo, head)
            self.assertIn(f"{expected_bytes:,} bytes", str(ctx2.exception))
            self.assertIn(f"{expected_bytes - 1:,} bytes", str(ctx2.exception))
        finally:
            export.MAX_EXPORT_FILES = orig_files
            export.MAX_EXPORT_BYTES = orig_bytes

        # Partial clone (file:// --filter=blob:none --no-checkout): preflight refuses with zero promisor fetches.
        from sortie_kit import git_ops
        env_check = git_ops.git_env()
        self.assertEqual(env_check.get("GIT_NO_LAZY_FETCH"), "1")
        self.assertEqual(env_check.get("GIT_ALLOW_PROTOCOL"), "")
        _git(repo, "config", "uploadpack.allowFilter", "true")
        partial = self.root / "partial_clone"
        subprocess.run(
            ["git", "-c", "protocol.file.allow=always", "clone", "-q", "--filter=blob:none", "--no-checkout", f"file://{repo}", str(partial)],
            check=True, capture_output=True, timeout=15,
        )
        p_head = _git(partial, "rev-parse", "HEAD")
        missing_before = subprocess.run(
            ["git", "-C", str(partial), "rev-list", "--objects", "--missing=print", p_head],
            check=True, capture_output=True, text=True, timeout=10,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
        ).stdout
        missing_oids_before = [line for line in missing_before.splitlines() if line.startswith("?")]
        self.assertGreaterEqual(len(missing_oids_before), 3)
        with self.assertRaises(Refused) as ctx3:
            export.check_export_bounds(partial, p_head)
        self.assertTrue("missing blob" in str(ctx3.exception) or "not allowed" in str(ctx3.exception), str(ctx3.exception))
        missing_after = subprocess.run(
            ["git", "-C", str(partial), "rev-list", "--objects", "--missing=print", p_head],
            check=True, capture_output=True, text=True, timeout=10,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
        ).stdout
        missing_oids_after = [line for line in missing_after.splitlines() if line.startswith("?")]
        self.assertEqual(missing_oids_after, missing_oids_before)

        # Even if GIT_NO_LAZY_FETCH is ignored (older Git), GIT_ALLOW_PROTOCOL="" still blocks promisor fetches.
        old_git_env = {k: v for k, v in env_check.items() if k != "GIT_NO_LAZY_FETCH"}
        old_res = subprocess.run(
            ["git", "-C", str(partial), "ls-tree", "-r", "-z", "-l", p_head],
            capture_output=True, text=True, timeout=10, env=old_git_env,
        )
        self.assertNotEqual(old_res.returncode, 0)
        missing_after2 = subprocess.run(
            ["git", "-C", str(partial), "rev-list", "--objects", "--missing=print", p_head],
            check=True, capture_output=True, text=True, timeout=10,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
        ).stdout
        self.assertEqual([line for line in missing_after2.splitlines() if line.startswith("?")], missing_oids_before)

    def test_git_status_porcelain_matches_ordinary_renames_and_masks_newline_filename(self) -> None:
        from sortie_kit import mask

        repo = self.root / "repo_status_z"
        _init_repo(repo)
        (repo / "old.txt").write_text("rename me\n" * 5, encoding="utf-8")
        (repo / "mod.txt").write_text("base\n", encoding="utf-8")
        _git(repo, "add", "old.txt", "mod.txt")
        _git(repo, "-c", "user.name=T", "-c", "user.email=none", "commit", "-qm", "c1")

        _git(repo, "mv", "old.txt", "new.txt")
        (repo / "mod.txt").write_text("edited\n", encoding="utf-8")
        (repo / "untracked.txt").write_text("u\n", encoding="utf-8")

        plain_lines = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain=v1", "-uall", "--ignore-submodules=dirty"],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout.splitlines()
        before = export.git_status_porcelain(repo)
        self.assertEqual(before, plain_lines)
        self.assertIn("R  old.txt -> new.txt", before)
        self.assertIn(" M mod.txt", before)
        self.assertIn("?? untracked.txt", before)

        tok = "gh" + "p_" + "A1b2C3d4E5f6G7h8J9k0"
        (repo / f"bad\n{tok}").write_text("secret\n", encoding="utf-8")
        after = export.git_status_porcelain(repo)
        self.assertNotEqual(after, before)
        masked_all = [mask.mask_line(p, max_len=200) for p in after]
        self.assertFalse(any(tok in m for m in masked_all), masked_all)
        self.assertTrue(any(mask.LEFT_OUT in m for m in masked_all), masked_all)
