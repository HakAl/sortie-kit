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
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@localhost")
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

    def test_sandbox_probe_script_executes_real_local_sockets(self) -> None:
        import json
        import socket
        import threading
        from sortie_kit import sandbox_probe
        from sortie_kit.runner import SubprocessRunner

        scratch = temp_dir.make_temp_dir(self.root)
        try:
            work = Path(scratch.path)
            clean_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
            # Exercise the actual template's main() (stubbing only _outbound_tcp_step and _dns_step so zero real outbound connects occur)
            # in BOTH a normal repo (.git dir) and a linked worktree (.git file).
            driver = (
                "ns = {'__name__': 'probe_mod'}; exec(open('probe.py').read(), ns)\n"
                "ns['_outbound_tcp_step'] = lambda: 'denied:PermissionError:1'\n"
                "ns['_dns_step'] = lambda: 'inconclusive:gaierror:8'\n"
                "ns['main']()\n"
            )
            for label, git_is_dir in (("repo", True), ("worktree", False)):
                sub = work / label
                sub.mkdir()
                if git_is_dir:
                    (sub / ".git").mkdir()
                    os.chmod(sub / ".git", 0o500)
                else:
                    (sub / ".git").write_text("gitdir: /nonexistent/worktrees/w1\n", encoding="utf-8")
                (sub / "probe.py").write_text(sandbox_probe.render_probe_script(nonce="int123"), encoding="utf-8")
                try:
                    res0 = SubprocessRunner().run([sys.executable, "-I", "-c", driver], cwd=sub, timeout_seconds=15.0, env=clean_env)
                finally:
                    if git_is_dir:
                        os.chmod(sub / ".git", 0o700)
                self.assertEqual(res0.exit_code, 0, res0.stderr.decode(errors="replace"))
                steps0 = json.loads(res0.stdout.decode().strip())
                for k in sandbox_probe.LOCAL_STEPS:
                    self.assertEqual(steps0[k], "ok", (label, k, steps0))
                self.assertEqual(steps0["outbound_proxy"], "none")
                self.assertEqual(list(sub.glob("*.sock")), [])
                if git_is_dir:
                    self.assertEqual(list((sub / ".git").glob("*.sock")), [])

            # Stub proxy via template main(): (CONNECT 403 + GET 200 -> "ok") and (CONNECT 403 + GET 403 -> "denied:proxy:403").
            repo_dir = work / "repo"
            for responses, expect in (
                ([b"HTTP/1.1 403 Forbidden\r\n\r\n", b"HTTP/1.1 200 OK\r\n\r\n"], "ok"),
                ([b"HTTP/1.1 403 Forbidden\r\n\r\n", b"HTTP/1.1 403 Forbidden\r\n\r\n"], "denied:proxy:403"),
            ):
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.bind(("127.0.0.1", 0))
                srv.listen(4)
                port = srv.getsockname()[1]

                def _serve(s=srv, resps=list(responses)):
                    try:
                        for resp in resps:
                            conn, _ = s.accept()
                            conn.recv(512)
                            conn.sendall(resp)
                            conn.close()
                    except OSError:
                        pass
                    finally:
                        s.close()

                t = threading.Thread(target=_serve, daemon=True)
                t.start()
                env = {**clean_env, "HTTPS_PROXY": f"http://127.0.0.1:{port}"}
                res_p = SubprocessRunner().run([sys.executable, "-I", "-c", driver], cwd=repo_dir, timeout_seconds=15.0, env=env)
                t.join(timeout=3.0)
                self.assertEqual(res_p.exit_code, 0, res_p.stderr.decode(errors="replace"))
                self.assertEqual(json.loads(res_p.stdout.decode().strip())["outbound_proxy"], expect)
        finally:
            self.assertTrue(scratch.remove(15.0))
            scratch.close()

    def test_review_existing_real_git_supplied_changes_repair_accept(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        import io
        import json
        from sortie_kit import cli, review
        from sortie_kit.models import ExecResult, LocalAdmission, REVIEW_SCHEMA

        repo = self.root / "re_repo"
        _init_repo(repo)
        orig_branch = _git(repo, "branch", "--show-current")
        (repo / "calc.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
        _git(repo, "add", "calc.py")
        _git(repo, "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "-qm", "base")
        base_sha = export.git_head(repo)

        # Create a side branch commit that is NOT an ancestor of our candidate HEAD.
        _git(repo, "checkout", "-q", "-b", "side")
        (repo / "side.txt").write_text("side\n", encoding="utf-8")
        _git(repo, "add", "side.txt")
        _git(repo, "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "-qm", "side commit")
        side_sha = export.git_head(repo)

        # Back to main: commit the supplied candidate patch (with a bug).
        _git(repo, "checkout", "-q", orig_branch)
        (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        _git(repo, "add", "calc.py")
        _git(repo, "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "-qm", "supplied buggy add")
        supplied_sha = export.git_head(repo)

        direction = self.root / "re_direction.md"
        direction.write_text("Implement add(a, b) returning a + b in calc.py.\n", encoding="utf-8")
        which = lambda exe: f"/usr/bin/{exe}" if exe in ("codex", "claude") else None

        # 1. Real Git refusals: HEAD == base, base not ancestor, unknown ref, dirty tree.
        for bad_base, expect in ((supplied_sha, "nothing to review"), (side_sha, "not an ancestor"), ("no-such-ref", "could not resolve --review-existing base 'no-such-ref'")):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(
                    ["run", str(repo), str(direction), "--builder", "codex:gpt-6.1-sol", "--review-existing", bad_base, "--dry-run"],
                    which=which, admission=LocalAdmission(stream=io.StringIO()),
                )
            self.assertEqual(rc, 2)
            self.assertIn(expect, err.getvalue())

        (repo / "dirty.tmp").write_text("untracked\n", encoding="utf-8")
        err_dirty = io.StringIO()
        with redirect_stderr(err_dirty):
            rc_dirty = cli.main(
                ["run", str(repo), str(direction), "--builder", "codex:gpt-6.1-sol", "--review-existing", base_sha, "--dry-run"],
                which=which, admission=LocalAdmission(stream=io.StringIO()),
            )
        (repo / "dirty.tmp").unlink()
        self.assertEqual(rc_dirty, 2)
        self.assertIn("uncommitted or untracked", err_dirty.getvalue())

        # 2. --dry-run succeeds and shows review-existing mode.
        admit_dry = io.StringIO()
        rc_dry = cli.main(
            ["run", str(repo), str(direction), "--builder", "codex:gpt-6.1-sol", "--review-existing", base_sha[:10], "--dry-run"],
            which=which, admission=LocalAdmission(stream=admit_dry),
        )
        self.assertEqual(rc_dry, 0)
        self.assertIn(f"mode:      review-existing (base={base_sha[:12]}", admit_dry.getvalue())

        # 3. Full run: supplied commit reviewed (CHANGES) -> 1 repair by builder -> ACCEPT!
        out_dir = self.root / "re_out"
        calls: list[str] = []

        class _InjectedRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                calls.append(exe)
                if len(calls) == 1:
                    self.assertEqual_exe = exe
                    scratch_dir = Path(cwd)
                    assert not (scratch_dir / "evidence" / "builder-claim.md").exists()
                    host_md = (scratch_dir / "evidence" / "HOST.md").read_text(encoding="utf-8")
                    assert "supplied commit" in host_md
                    rev_md = (scratch_dir / "REVIEW.md").read_text(encoding="utf-8")
                    nonce = rev_md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    b_m, e_m = review.make_markers(nonce)
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES",
                        "target": {"kind": "commit", "commit": supplied_sha},
                        "requirements": [{"asked": "add returns a + b", "status": "not_met", "where": "calc.py:2"}],
                        "findings": [{"id": "F1", "severity": "major", "location": "calc.py:2", "claim": "subtracts instead of adds", "evidence": "add(2, 3) == -1", "recommendation": "return a + b", "requirement": 1}],
                        "prior": [],
                        "runs": [{"command": "python3 -c 'import calc; assert calc.add(2,3)==5'", "ran": True, "exit_code": 1, "summary": "AssertionError", "why": ""}],
                        "examined": ["candidate/calc.py"], "not_examined": [],
                    }
                    raw = (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": f"{b_m}\n{json.dumps(payload)}\n{e_m}", "usage": {"input_tokens": 120, "output_tokens": 45}}) + "\n").encode()
                    return ExecResult(0, False, 1.5, raw, b"")
                if len(calls) == 2:
                    (Path(cwd) / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
                    _git(Path(cwd), "add", "calc.py")
                    _git(Path(cwd), "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "-qm", "repair: return a + b")
                    raw = (
                        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "fixed add"}}) + "\n"
                        + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 90, "output_tokens": 30}}) + "\n"
                    ).encode()
                    return ExecResult(0, False, 2.5, raw, b"")
                repaired_sha = export.git_head(repo)
                rev_md = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
                nonce = rev_md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": "ACCEPT",
                    "target": {"kind": "commit", "commit": repaired_sha},
                    "requirements": [{"asked": "add returns a + b", "status": "met", "where": "calc.py:2"}],
                    "findings": [],
                    "prior": [{"id": "F1", "resolved": True, "reason": "add(2, 3) == 5"}],
                    "runs": [{"command": "python3 -c 'import calc; assert calc.add(2,3)==5'", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                    "examined": ["candidate/calc.py"], "not_examined": [],
                }
                raw = (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": f"{b_m}\n{json.dumps(payload)}\n{e_m}", "usage": {"input_tokens": 110, "output_tokens": 40}}) + "\n").encode()
                return ExecResult(0, False, 1.2, raw, b"")

        out_buf = io.StringIO()
        with redirect_stdout(out_buf):
            rc = cli.main(
                ["run", str(repo), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-existing", base_sha, "--max-repairs", "1", "--out", str(out_dir)],
                which=which, runner=_InjectedRunner(), admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["claude", "codex", "claude"])
        final_sha = export.git_head(repo)
        self.assertNotEqual(final_sha, supplied_sha)
        self.assertFalse((out_dir / "round-0-builder-prompt.md").exists())
        self.assertTrue((out_dir / "round-1-builder-prompt.md").exists())

        rep = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["accepted"])
        self.assertEqual(rep["stop_reason"], "accepted_round_1")
        self.assertEqual(rep["base_head"], base_sha)
        self.assertEqual(rep["final_commit"], final_sha)
        self.assertEqual(rep["initial_commit_source"], "supplied")
        self.assertEqual(rep["rounds_completed"], 2)
        self.assertEqual(rep["repair_rounds"], 1)
        self.assertTrue(rep["rounds"][0]["supplied"])
        self.assertIsNone(rep["rounds"][0]["builder_usage"])
        self.assertEqual(rep["rounds"][0]["commit"], supplied_sha)
        self.assertEqual(rep["rounds"][1]["commit"], final_sha)
        self.assertEqual(rep["builder_usage_summary"]["runs"], 1)
        self.assertEqual(rep["builder_usage_summary"]["kinds"]["input"], 90)
        self.assertEqual(rep["reviewer_usage_summary"]["runs"], 2)

        md = (out_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("Initial commit: supplied", md)
        self.assertIn("author unknown", md)
        self.assertIn("Builder: not run (first commit supplied", md)
        self.assertIn("1 of 1 CLI runs", md)

    def test_sortie_temp_dir_override_and_real_subprocess_env_isolation(self) -> None:
        import json
        from sortie_kit import agents, seat_env
        from sortie_kit.runner import SubprocessRunner

        repo = self.root / "d3_repo"
        _init_repo(repo)
        # Create a private 0700 controller scratch root under /tmp (<= 64 bytes) and point SORTIE_TEMP_DIR at it.
        outer = temp_dir.make_temp_dir(repo)
        old_override = os.environ.get("SORTIE_TEMP_DIR")
        try:
            os.environ["SORTIE_TEMP_DIR"] = outer.path
            inner = temp_dir.make_temp_dir(repo)
            try:
                self.assertEqual(Path(inner.path).parent, Path(outer.path))
                self.assertEqual(stat.S_IMODE(os.stat(inner.path).st_mode), 0o700)
            finally:
                self.assertTrue(inner.remove(15.0))
                inner.close()

            # Non-private 0755 SORTIE_TEMP_DIR must fail closed (never silently fall back to /tmp).
            os.chmod(outer.path, 0o755)
            try:
                with self.assertRaises(Refused):
                    temp_dir.make_temp_dir(repo)
            finally:
                os.chmod(outer.path, 0o700)
        finally:
            if old_override is None:
                os.environ.pop("SORTIE_TEMP_DIR", None)
            else:
                os.environ["SORTIE_TEMP_DIR"] = old_override
            self.assertTrue(outer.remove(15.0))
            outer.close()

        # Verify real subprocess env isolation for Codex seat, Claude seat, and setup_cmd.
        which = lambda exe: f"/usr/bin/{exe}" if exe in ("claude", "codex") else None
        cx = agents.resolve_builder("codex:gpt-6.1-sol", which=which)
        cl = agents.resolve_builder("claude", which=which)
        canaries = {
            **os.environ,
            "OPENAI_API_KEY": "real-openai-canary",
            "CODEX_HOME": "/tmp/fake-codex-home",
            "ANTHROPIC_API_KEY": "real-anth-canary",
            "CLAUDE_CODE_OAUTH_TOKEN": "real-claude-canary",
            "OPENROUTER_API_KEY": "real-unlisted-canary",
            "AWS_SECRET_ACCESS_KEY": "real-aws-canary",
            "GH_TOKEN": "real-gh-canary",
        }
        dump_code = "import json, os; print(json.dumps(dict(os.environ)))"
        for label, env in (
            ("codex", seat_env.build_seat_env(cx, base_env=canaries)),
            ("claude", seat_env.build_seat_env(cl, base_env=canaries)),
            ("setup", seat_env.build_setup_cmd_env(str(self.root), base_env=canaries)),
        ):
            res = SubprocessRunner().run([sys.executable, "-I", "-c", dump_code], cwd=repo, timeout_seconds=10.0, env=env)
            self.assertEqual(res.exit_code, 0, label)
            seen = json.loads(res.stdout.decode("utf-8"))
            self.assertNotIn("OPENROUTER_API_KEY", seen, label)
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", seen, label)
            self.assertNotIn("GH_TOKEN", seen, label)
            if label == "codex":
                self.assertEqual(seen.get("OPENAI_API_KEY"), "real-openai-canary")
                self.assertNotIn("ANTHROPIC_API_KEY", seen)
                self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", seen)
            elif label == "claude":
                self.assertEqual(seen.get("ANTHROPIC_API_KEY"), "real-anth-canary")
                self.assertEqual(seen.get("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"), "1")
                self.assertNotIn("OPENAI_API_KEY", seen)
                self.assertNotIn("CODEX_HOME", seen)
            else:
                for k in ("OPENAI_API_KEY", "CODEX_HOME", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
                    self.assertNotIn(k, seen, (label, k))

    def test_wave1_real_git_restore_and_repair_patch(self) -> None:
        from sortie_kit import git_ops

        repo = self.root / "w1_restore_repo"
        _init_repo(repo)
        (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
        (repo / "app.py").write_text("VAL = 1\n", encoding="utf-8")
        (repo / "collide.txt").write_text("orig-collide\n", encoding="utf-8")
        _git(repo, "add", ".gitignore", "app.py", "collide.txt")
        _git(repo, "commit", "-qm", "base")
        base_sha = export.git_head(repo)

        # Add a local submodule with submodule.recurse=true to ensure restore never touches dirty submodule contents.
        sub_src = self.root / "w1_sub_src"
        _init_repo(sub_src)
        (sub_src / "sub.txt").write_text("sub-1\n", encoding="utf-8")
        _git(sub_src, "add", "sub.txt")
        _git(sub_src, "commit", "-qm", "sub base")
        _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "submod")
        _git(repo, "config", "submodule.recurse", "true")
        (repo / "app.py").write_text("VAL = 2\n", encoding="utf-8")
        _git(repo, "add", "app.py", ".gitmodules", "submod")
        _git(repo, "commit", "-qm", "initial candidate")
        initial_sha = export.git_head(repo)
        initial_branch = git_ops.git_branch_name(repo)
        self.assertTrue(initial_branch)

        # Create gitignored .venv, in-repo untracked output directory, and dirty submodule file (all must stay untouched!).
        (repo / ".venv").mkdir()
        (repo / ".venv" / "keep.txt").write_text("venv-ok", encoding="utf-8")
        (repo / "in-repo-out").mkdir()
        (repo / "in-repo-out" / "report.json").write_text("{}", encoding="utf-8")
        (repo / "submod" / "sub.txt").write_text("dirty-sub\n", encoding="utf-8")

        # Install a reference-transaction hook (actually invoked by git reset) and a smudge filter (both must be suppressed).
        hook_marker = repo / "hook_ran.txt"
        filter_marker = repo / "filter_ran.txt"
        hooks_dir = repo / ".git" / "hooks"
        hooks_dir.mkdir(exist_ok=True)
        hook_file = hooks_dir / "reference-transaction"
        hook_file.write_text(f"#!/bin/sh\necho ran > {hook_marker}\nexit 1\n", encoding="utf-8")
        os.chmod(hook_file, 0o755)
        (repo / ".gitattributes").write_text("app.py filter=evil\n", encoding="utf-8")
        _git(repo, "config", "filter.evil.smudge", f"sh -c 'echo smudge > {filter_marker}; cat'")

        # Simulate a repair commit C2 that modifies app.py and deletes collide.txt.
        (repo / "app.py").write_text("VAL = 3\n", encoding="utf-8")
        _git(repo, "rm", "-q", "collide.txt")
        _git(repo, "add", "app.py", ".gitattributes")
        _git(repo, "commit", "-qm", "repair attempt")
        repair_sha = export.git_head(repo)
        self.assertNotEqual(repair_sha, initial_sha)

        # Verify stage_review_copy writes evidence/repair.patch with the incremental diff (initial_sha..repair_sha).
        td = temp_dir.make_temp_dir(repo)
        try:
            staged = export.stage_review_copy(
                td, repo=repo, base_commit=base_sha, candidate_commit=repair_sha,
                direction_text="dir", review_md_text="rev", host_md_text="host",
                prior_commit=initial_sha,
            )
            rpatch = (Path(staged["path"]) / "evidence" / "repair.patch").read_text(encoding="utf-8")
            self.assertIn("-VAL = 2", rpatch)
            self.assertIn("+VAL = 3", rpatch)
            self.assertNotIn("-VAL = 1", rpatch)
        finally:
            self.assertTrue(td.remove(15.0))
            td.close()

        # Refuses to restore if branch name or expected_head mismatches.
        with self.assertRaises(Refused):
            git_ops.git_restore_commit(repo, initial_sha, expected_branch="other-branch")
        with self.assertRaises(Refused):
            git_ops.git_restore_commit(repo, initial_sha, expected_branch=initial_branch, expected_head=base_sha)
        self.assertEqual(export.git_head(repo), repair_sha)

        # Refuses to restore if an untracked file collides with a path restored from initial_sha!
        (repo / "collide.txt").write_text("precious-untracked\n", encoding="utf-8")
        with self.assertRaises(Refused) as ctx_col:
            git_ops.git_restore_commit(repo, initial_sha, expected_branch=initial_branch, expected_head=repair_sha)
        self.assertIn("collides", str(ctx_col.exception))
        self.assertEqual((repo / "collide.txt").read_text(encoding="utf-8"), "precious-untracked\n")
        self.assertEqual(export.git_head(repo), repair_sha)
        (repo / "collide.txt").unlink()

        # Restores cleanly when no collision exists, leaving .venv, in-repo-out, and dirty submodule intact, with hook & filter suppressed.
        restored = git_ops.git_restore_commit(repo, initial_sha, expected_branch=initial_branch, expected_head=repair_sha)
        self.assertEqual(restored, initial_sha)
        self.assertEqual(export.git_head(repo), initial_sha)
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VAL = 2\n")
        self.assertEqual((repo / "collide.txt").read_text(encoding="utf-8"), "orig-collide\n")
        self.assertEqual((repo / ".venv" / "keep.txt").read_text(encoding="utf-8"), "venv-ok")
        self.assertEqual((repo / "in-repo-out" / "report.json").read_text(encoding="utf-8"), "{}")
        self.assertEqual((repo / "submod" / "sub.txt").read_text(encoding="utf-8"), "dirty-sub\n")
        self.assertFalse(hook_marker.exists())
        self.assertFalse(filter_marker.exists())

        # Detached HEAD restore works when expected_branch == "".
        _git(repo, "checkout", "--detach", repair_sha)
        self.assertEqual(git_ops.git_branch_name(repo), "")
        self.assertEqual(git_ops.git_restore_commit(repo, initial_sha, expected_branch="", expected_head=repair_sha), initial_sha)
        self.assertEqual(export.git_head(repo), initial_sha)

    def test_wave2_real_git_rename_collision_and_file_boundary_gate(self) -> None:
        from contextlib import redirect_stdout
        import hashlib
        import io
        import json
        from sortie_kit import cli, git_ops, review
        from sortie_kit.models import REPAIR_SCOPE_SCHEMA, REVIEW_SCHEMA, ExecResult, LocalAdmission

        repo = self.root / "w2_bound_repo"
        _init_repo(repo)
        (repo / "app.py").write_text("VAL = 1\n", encoding="utf-8")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_compat.py").write_text("assert 1 == 1\n", encoding="utf-8")
        _git(repo, "add", "app.py", "tests/test_compat.py")
        _git(repo, "commit", "-qm", "base")
        base_sha = export.git_head(repo)

        # Supplied candidate C1 touches app.py only.
        (repo / "app.py").write_text("VAL = 2\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-qm", "candidate")
        c1_sha = export.git_head(repo)
        branch = git_ops.git_branch_name(repo)

        # 1. Verify _check_restore_collisions uses --no-renames: rename app.py -> moved.py + untracked app.py must refuse!
        _git(repo, "mv", "app.py", "moved.py")
        _git(repo, "commit", "-qm", "rename app")
        c_rename = export.git_head(repo)
        # git_diff_name_status --no-renames emits D + A rather than R100.
        ns = git_ops.git_diff_name_status(repo, c1_sha, c_rename)
        self.assertIn(("D", "app.py"), ns)
        self.assertIn(("A", "moved.py"), ns)
        (repo / "app.py").write_text("untracked-precious\n", encoding="utf-8")
        with self.assertRaises(Refused) as ctx_rcol:
            git_ops.git_restore_commit(repo, c1_sha, expected_branch=branch, expected_head=c_rename)
        self.assertIn("collides", str(ctx_rcol.exception))
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "untracked-precious\n")
        self.assertEqual(export.git_head(repo), c_rename)
        (repo / "app.py").unlink()
        self.assertEqual(git_ops.git_restore_commit(repo, c1_sha, expected_branch=branch, expected_head=c_rename), c1_sha)

        # 2. End-to-end real-Git repair_test_boundary_violation + clean restore of C1.
        direction = self.root / "w2_direction.md"
        direction.write_bytes(b"Fix app.py without altering tests/test_compat.py.\n")
        scope_path = self.root / "w2_scope.json"
        scope_path.write_text(json.dumps({
            "schema": REPAIR_SCOPE_SCHEMA,
            "direction_sha256": hashlib.sha256(direction.read_bytes()).hexdigest(),
            "base_commit": base_sha,
            "protected_behaviors": ["Keep tests/test_compat.py passing unchanged"],
            "protected_paths": ["tests/test_compat.py"],
        }), encoding="utf-8")
        out_dir = self.root / "w2_out"
        calls: list[str] = []
        which = lambda exe: f"/usr/bin/{exe}" if exe in ("claude", "codex") else None

        class _BoundaryRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                calls.append(exe)
                if exe == "codex":
                    # Repair commits an edit to protected tests/test_compat.py!
                    (repo / "app.py").write_text("VAL = 3\n", encoding="utf-8")
                    (repo / "tests" / "test_compat.py").write_text("assert 2 == 2\n", encoding="utf-8")
                    _git(repo, "add", "app.py", "tests/test_compat.py")
                    _git(repo, "commit", "-qm", "bad repair touching protected test")
                    raw = (
                        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "repaired"}}) + "\n"
                        + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 10}}) + "\n"
                    ).encode()
                    return ExecResult(0, False, 0.5, raw, b"")
                # Round 0 reviewer returns CHANGES.
                rmd = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
                self.assertIn("## Operator-Protected Behaviors", rmd)
                nonce = rmd.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": c1_sha},
                    "requirements": [{"asked": "VAL is 3", "status": "not_met", "where": "app.py:1"}],
                    "findings": [{"id": "F1", "severity": "major", "location": "app.py:1", "claim": "VAL is 2", "evidence": "app.py", "recommendation": "set VAL=3", "requirement": 1}],
                    "prior": [], "runs": [{"command": "python3 tests/test_compat.py", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                    "examined": ["candidate/app.py"], "not_examined": [],
                }
                raw = (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": f"{b_m}\n{json.dumps(payload)}\n{e_m}", "usage": {"input_tokens": 60, "output_tokens": 20}}) + "\n").encode()
                return ExecResult(0, False, 0.5, raw, b"")

        # Bind self.assertIn cleanly on the runner instance.
        runner = _BoundaryRunner()
        runner.assertIn = self.assertIn
        with redirect_stdout(io.StringIO()):
            rc = cli.main(
                ["run", str(repo), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", base_sha, "--max-repairs", "1", "--repair-scope", str(scope_path), "--out", str(out_dir)],
                which=which, runner=runner, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc, 1)
        self.assertEqual(calls, ["claude", "codex"])  # Stopped before Round 1 review!
        self.assertEqual(export.git_head(repo), c1_sha)
        self.assertEqual((repo / "tests" / "test_compat.py").read_text(encoding="utf-8"), "assert 1 == 1\n")
        rep = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep["stop_reason"], "repair_test_boundary_violation")
        self.assertTrue(rep["preserved_initial_commit"])
        self.assertEqual(rep["final_commit"], c1_sha)
        self.assertEqual(rep["rounds"][1]["boundary_violations"], [["M", "tests/test_compat.py"]])

        # 3. B3: Staged deletion + untracked replacement at the same path must refuse restore without clobbering untracked file!
        (repo / "app.py").write_text("VAL = 4\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-qm", "c3 edit")
        c3_sha = export.git_head(repo)
        _git(repo, "rm", "--cached", "-q", "tests/test_compat.py")
        (repo / "tests" / "test_compat.py").write_text("precious-untracked-replacement\n", encoding="utf-8")
        with self.assertRaises(Refused) as ctx_staged:
            git_ops.git_restore_commit(repo, c1_sha, expected_branch=branch, expected_head=c3_sha)
        self.assertIn("uncommitted tracked or staged changes", str(ctx_staged.exception))
        self.assertEqual((repo / "tests" / "test_compat.py").read_text(encoding="utf-8"), "precious-untracked-replacement\n")
        self.assertEqual(export.git_head(repo), c3_sha)
        # Clean up staged deletion and restore cleanly.
        _git(repo, "reset", "--hard", c3_sha)
        self.assertEqual(git_ops.git_restore_commit(repo, c1_sha, expected_branch=branch, expected_head=c3_sha), c1_sha)

        # 4. M2: diff.relative=true + subdirectory cwd still detects full repo-root-relative paths, blocks sibling scope, and refuses sortie run on subdir!
        _git(repo, "config", "diff.relative", "true")
        subdir = repo / "tests"
        ns_sub = git_ops.git_diff_name_status(subdir, base_sha, c1_sha)
        self.assertIn(("M", "app.py"), ns_sub)
        self.assertTrue(os.path.samefile(git_ops.git_toplevel(subdir), repo))
        from sortie_kit import repair_auth
        sib_scope = repo / "sibling_in_root.json"
        sib_scope.write_text(scope_path.read_text(encoding="utf-8"), encoding="utf-8")
        with self.assertRaises(repair_auth.RepairScopeError) as ctx_m2:
            repair_auth.load_repair_scope(
                sib_scope, repo=subdir, direction_bytes=direction.read_bytes(), base_commit=base_sha,
                extra_forbidden_roots=(git_ops.git_toplevel(subdir),),
            )
        self.assertEqual(ctx_m2.exception.stop_reason, "repair_auth_missing")
        with redirect_stdout(io.StringIO()):
            rc_sub = cli.main(
                ["run", str(subdir), str(direction), "--builder", "codex:gpt-6.1-sol", "--dry-run"],
                which=which, admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc_sub, 2)

    def test_wave2b_part1_real_git_effective_protected_paths_m3(self) -> None:
        from sortie_kit import git_ops, protected_paths, repair_auth

        repo = self.root / "w2b_p1_repo"
        _init_repo(repo)
        (repo / "tests").mkdir()
        (repo / "tests" / "old.py").write_text("assert 1\n", encoding="utf-8")
        (repo / "dir_to_file").mkdir()
        (repo / "dir_to_file" / "inner.txt").write_text("x\n", encoding="utf-8")
        _git(repo, "add", "tests/old.py", "dir_to_file/inner.txt")
        _git(repo, "commit", "-qm", "base")
        base_sha = export.git_head(repo)

        # Candidate removes tests/old.py, adds candidate-only tests/new.py, replaces dir_to_file/ with file dir_to_file.
        _git(repo, "rm", "-rq", "tests/old.py", "dir_to_file")
        (repo / "tests").mkdir(exist_ok=True)
        (repo / "tests" / "new.py").write_text("assert 2\n", encoding="utf-8")
        (repo / "dir_to_file").write_text("now a file\n", encoding="utf-8")
        _git(repo, "add", "tests/new.py", "dir_to_file")
        _git(repo, "commit", "-qm", "candidate")
        cand_sha = export.git_head(repo)

        base_tree = protected_paths.build_tree_snapshot(export.list_commit_tree(repo, base_sha))
        cand_tree = protected_paths.build_tree_snapshot(export.list_commit_tree(repo, cand_sha))

        # Valid classifications on real Git trees:
        cls = protected_paths.classify_protected_paths(
            ("tests/new.py", "tests/old.py", "tests/future.py", "dir_to_file"),
            base_tree=base_tree, candidate_tree=cand_tree,
        )
        self.assertEqual(
            [(c.path, c.status) for c in cls],
            [
                ("tests/new.py", "candidate_only"),
                ("tests/old.py", "removed_since_base"),
                ("tests/future.py", "reserved_future"),
                ("dir_to_file", "candidate_only"),
            ],
        )
        # Ordinary mode (base_tree only) rejects dir_to_file as directory:
        with self.assertRaises(repair_auth.RepairScopeError) as ctx_ord:
            protected_paths.classify_protected_paths(("dir_to_file",), base_tree=base_tree)
        self.assertEqual(ctx_ord.exception.stop_reason, "repair_auth_contradictory")

        # Directory and wrong-case paths refused:
        for bad in ("tests", "Tests/new.py", "tests/NEW.py"):
            with self.assertRaises(repair_auth.RepairScopeError) as ctx_bad:
                protected_paths.classify_protected_paths((bad,), base_tree=base_tree, candidate_tree=cand_tree)
            self.assertEqual(ctx_bad.exception.stop_reason, "repair_auth_contradictory")

        # Repair mutations: edit candidate-only file, reintroduce removed file, add future file, chmod, symlink type change, case-only rename.
        scope_obj = repair_auth.RepairScope(
            path=self.root / "s.json", scope_sha256="a" * 64, direction_sha256="b" * 64,
            base_commit=base_sha, protected_behaviors=(),
            protected_paths=("tests/new.py", "tests/old.py", "tests/future.py", "dir_to_file"),
        )
        # 1. Reintroduce tests/old.py + add tests/future.py + chmod tests/new.py + symlink dir_to_file
        (repo / "tests" / "old.py").write_text("back\n", encoding="utf-8")
        (repo / "tests" / "future.py").write_text("added\n", encoding="utf-8")
        os.chmod(repo / "tests" / "new.py", 0o755)
        (repo / "dir_to_file").unlink()
        os.symlink("tests/new.py", repo / "dir_to_file")
        _git(repo, "add", "tests/old.py", "tests/future.py", "tests/new.py", "dir_to_file")
        _git(repo, "commit", "-qm", "mutations")
        mut_sha = export.git_head(repo)
        v_mut = repair_auth.check_test_boundary(git_ops.git_diff_name_status(repo, cand_sha, mut_sha), scope_obj)
        self.assertEqual({p for _, p in v_mut}, {"tests/new.py", "tests/old.py", "tests/future.py", "dir_to_file"})

        # 2. Case-only rename on real Git (even on case-insensitive APFS via git mv -f)
        _git(repo, "reset", "--hard", cand_sha)
        _git(repo, "mv", "-f", "tests/new.py", "tests/NEW.py")
        _git(repo, "commit", "-qm", "case rename")
        ren_sha = export.git_head(repo)
        v_ren = repair_auth.check_test_boundary(git_ops.git_diff_name_status(repo, cand_sha, ren_sha), scope_obj)
        self.assertEqual(v_ren, [["D", "tests/new.py"]])

    def test_wave2b_part2_real_git_live_protected_paths_and_restore_veto(self) -> None:
        from contextlib import redirect_stdout
        import hashlib
        import io
        import json
        from sortie_kit import cli, git_ops, loop, protected_live, review
        from sortie_kit.models import REPAIR_SCOPE_SCHEMA, REVIEW_SCHEMA, ExecResult, LocalAdmission

        repo = self.root / "w2b_p2_repo"
        _init_repo(repo)
        (repo / ".gitignore").write_text("tests/ignored_prot.py\n", encoding="utf-8")
        (repo / "app.py").write_text("VAL = 1\n", encoding="utf-8")
        (repo / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
        (repo / "tests").mkdir()
        (repo / "tests" / "prot.py").write_text("assert 1 == 1\n", encoding="utf-8")
        _git(repo, "add", ".gitignore", "app.py", "other.py", "tests/prot.py")
        _git(repo, "commit", "-qm", "base")
        base_sha = export.git_head(repo)

        (repo / "app.py").write_text("VAL = 2\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-qm", "candidate")
        c1_sha = export.git_head(repo)

        real_git = loop.RealGitOps()
        prot_tuple = ("tests/prot.py", "tests/ignored_prot.py", "tests/reserved_dest.py")

        # 1. Clean baseline (plus unrelated dirty file -> still OK!).
        (repo / "other.py").write_text("OTHER = 99\n", encoding="utf-8")
        r_clean = protected_live.verify_live_protected_paths(repo, commit=c1_sha, protected_paths=prot_tuple, git=real_git, checkpoint="pre_review")
        self.assertTrue(r_clean.ok)
        _git(repo, "checkout", "--", "other.py")

        # 2. Unstaged-only edit -> dirty.
        (repo / "tests" / "prot.py").write_text("assert 2 == 2\n", encoding="utf-8")
        r_unstg = protected_live.verify_live_protected_paths(repo, commit=c1_sha, protected_paths=prot_tuple, git=real_git, checkpoint="pre_review")
        self.assertEqual(r_unstg.stop_reason, "repair_protected_path_dirty")

        # 3. Staged-only edit, then reverted in worktree (disk matches HEAD, index differs!) -> dirty!
        _git(repo, "add", "tests/prot.py")
        (repo / "tests" / "prot.py").write_text("assert 1 == 1\n", encoding="utf-8")
        r_stgrev = protected_live.verify_live_protected_paths(repo, commit=c1_sha, protected_paths=prot_tuple, git=real_git, checkpoint="pre_review")
        self.assertEqual(r_stgrev.stop_reason, "repair_protected_path_dirty")
        _git(repo, "reset", "-q", "HEAD", "tests/prot.py")

        # 4. Staged rename in BOTH directions: (a) protected away, (b) other onto reserved protected path!
        _git(repo, "mv", "tests/prot.py", "tests/moved.py")
        self.assertEqual(protected_live.verify_live_protected_paths(repo, commit=c1_sha, protected_paths=prot_tuple, git=real_git, checkpoint="pre_review").stop_reason, "repair_protected_path_dirty")
        _git(repo, "reset", "--hard", "-q", c1_sha)
        _git(repo, "mv", "other.py", "tests/reserved_dest.py")
        self.assertEqual(protected_live.verify_live_protected_paths(repo, commit=c1_sha, protected_paths=prot_tuple, git=real_git, checkpoint="pre_review").stop_reason, "repair_protected_path_dirty")
        _git(repo, "reset", "--hard", "-q", c1_sha)

        # 5. Ignored file added at expected-absent protected path (git status is EMPTY!) -> dirty!
        (repo / "tests" / "ignored_prot.py").write_text("sneaky\n", encoding="utf-8")
        self.assertEqual(git_ops.git_status_porcelain(repo), [])
        self.assertEqual(protected_live.verify_live_protected_paths(repo, commit=c1_sha, protected_paths=prot_tuple, git=real_git, checkpoint="pre_review").stop_reason, "repair_protected_path_dirty")
        (repo / "tests" / "ignored_prot.py").unlink()

        # 6. assume-unchanged hides edit AND mode change (0755 -> 0655) from git status, yet live blob/mode check catches both -> dirty!
        _git(repo, "update-index", "--assume-unchanged", "tests/prot.py")
        (repo / "tests" / "prot.py").write_text("assume-unchanged-edit\n", encoding="utf-8")
        self.assertEqual(git_ops.git_status_porcelain(repo), [])
        self.assertEqual(protected_live.verify_live_protected_paths(repo, commit=c1_sha, protected_paths=prot_tuple, git=real_git, checkpoint="pre_review").stop_reason, "repair_protected_path_dirty")
        _git(repo, "update-index", "--no-assume-unchanged", "tests/prot.py")
        _git(repo, "checkout", "--", "tests/prot.py")

        # 6b. 0755 -> 0655 owner execute bit loss under assume-unchanged -> dirty!
        (repo / "tests" / "exec.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        os.chmod(repo / "tests" / "exec.sh", 0o755)
        _git(repo, "add", "tests/exec.sh")
        _git(repo, "commit", "-qm", "exec prot")
        c1_exec = export.git_head(repo)
        _git(repo, "update-index", "--assume-unchanged", "tests/exec.sh")
        os.chmod(repo / "tests" / "exec.sh", 0o655)
        self.assertEqual(
            protected_live.verify_live_protected_paths(repo, commit=c1_exec, protected_paths=("tests/exec.sh",), git=real_git, checkpoint="pre_review").stop_reason,
            "repair_protected_path_dirty",
        )
        _git(repo, "update-index", "--no-assume-unchanged", "tests/exec.sh")
        _git(repo, "reset", "--hard", "-q", c1_sha)

        # 7. skip-worktree (sparse) AND combined skip-worktree + assume-unchanged ('s') -> unverified!
        _git(repo, "update-index", "--skip-worktree", "tests/prot.py")
        self.assertEqual(protected_live.verify_live_protected_paths(repo, commit=c1_sha, protected_paths=prot_tuple, git=real_git, checkpoint="pre_review").stop_reason, "repair_protected_path_unverified")
        _git(repo, "update-index", "--assume-unchanged", "tests/prot.py")
        self.assertEqual(protected_live.verify_live_protected_paths(repo, commit=c1_sha, protected_paths=prot_tuple, git=real_git, checkpoint="pre_review").stop_reason, "repair_protected_path_unverified")
        _git(repo, "update-index", "--no-assume-unchanged", "tests/prot.py")
        _git(repo, "update-index", "--no-skip-worktree", "tests/prot.py")

        # 8. Symlink substitution and deletion -> dirty!
        (repo / "tests" / "prot.py").unlink()
        self.assertEqual(protected_live.verify_live_protected_paths(repo, commit=c1_sha, protected_paths=prot_tuple, git=real_git, checkpoint="pre_review").stop_reason, "repair_protected_path_dirty")
        os.symlink("../app.py", repo / "tests" / "prot.py")
        self.assertEqual(protected_live.verify_live_protected_paths(repo, commit=c1_sha, protected_paths=prot_tuple, git=real_git, checkpoint="pre_review").stop_reason, "repair_protected_path_dirty")
        _git(repo, "checkout", "--", "tests/prot.py")

        # 9. End-to-end real-Git CLI: Round 0 returns CHANGES, repair commits source fix C2 + leaves uncommitted edit to tests/prot.py;
        # pre_review stops before Round 1 review with exit 1, accepted=False, raw edit preserved, ZERO reset!
        direction = self.root / "w2b_dir.md"
        direction.write_bytes(b"Set VAL = 3 without modifying tests/prot.py.\n")
        scope_path = self.root / "w2b_scope.json"
        scope_path.write_text(json.dumps({
            "schema": REPAIR_SCOPE_SCHEMA,
            "direction_sha256": hashlib.sha256(direction.read_bytes()).hexdigest(),
            "base_commit": base_sha,
            "protected_behaviors": [],
            "protected_paths": ["tests/prot.py", "tests/ignored_prot.py"],
        }), encoding="utf-8")
        out_dir = self.root / "w2b_p2_out"
        which = lambda exe: f"/usr/bin/{exe}" if exe in ("claude", "codex") else None

        class _DirtyProtRepairRunner:
            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                if exe == "codex":
                    (repo / "app.py").write_text("VAL = 3\n", encoding="utf-8")
                    _git(repo, "add", "app.py")
                    _git(repo, "commit", "-qm", "source fix only")
                    # Leave uncommitted edit on protected test!
                    (repo / "tests" / "prot.py").write_text("uncommitted-local-edit\n", encoding="utf-8")
                    raw = (
                        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "fixed"}}) + "\n"
                        + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 10}}) + "\n"
                    ).encode()
                    return ExecResult(0, False, 0.5, raw, b"")
                rmd = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
                nonce = rmd.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                payload = {
                    "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": c1_sha},
                    "requirements": [{"asked": "VAL is 3", "status": "not_met", "where": "app.py:1"}],
                    "findings": [{"id": "F1", "severity": "major", "location": "app.py:1", "claim": "VAL is 2", "evidence": "app.py", "recommendation": "set 3", "requirement": 1}],
                    "prior": [], "runs": [{"command": "python3 tests/prot.py", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                    "examined": ["candidate/app.py"], "not_examined": [],
                }
                raw = (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": f"{b_m}\n{json.dumps(payload)}\n{e_m}", "usage": {"input_tokens": 60, "output_tokens": 20}}) + "\n").encode()
                return ExecResult(0, False, 0.5, raw, b"")

        with redirect_stdout(io.StringIO()):
            rc = cli.main(
                ["run", str(repo), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", base_sha, "--max-repairs", "1", "--repair-scope", str(scope_path), "--out", str(out_dir)],
                which=which, runner=_DirtyProtRepairRunner(), admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc, 1)
        rep = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(rep["accepted"])
        self.assertEqual(rep["stop_reason"], "repair_protected_path_dirty")
        self.assertFalse(rep["preserved_initial_commit"])
        self.assertEqual((repo / "tests" / "prot.py").read_text(encoding="utf-8"), "uncommitted-local-edit\n")
        self.assertNotEqual(export.git_head(repo), c1_sha)  # HEAD stayed at C2, zero destructive reset!

        # 10. Real-Git provisional ACCEPT refusal (pre_accept): clean repair C2, then tests/prot.py is dirtied
        #     during Round 1 review just before reviewer returns ACCEPT. Verify exit 1, accepted=False, raw ACCEPT
        #     retained, AND exact HEAD, raw index, and disk bytes preserved unchanged!
        _git(repo, "reset", "--hard", "-q", c1_sha)
        snap_before_refusal: dict[str, object] = {}

        class _AcceptWithLateDirtyRunner:
            def __init__(self) -> None:
                self.rev_calls = 0

            def run(self, argv, *, cwd, timeout_seconds, env=None):
                exe = Path(argv[0]).name
                if exe == "codex":
                    (repo / "app.py").write_text("VAL = 3\n", encoding="utf-8")
                    _git(repo, "add", "app.py")
                    _git(repo, "commit", "-qm", "clean source fix")
                    raw = (
                        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "fixed"}}) + "\n"
                        + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 10}}) + "\n"
                    ).encode()
                    return ExecResult(0, False, 0.5, raw, b"")
                self.rev_calls += 1
                rmd = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
                nonce = rmd.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                b_m, e_m = review.make_markers(nonce)
                cur_head = export.git_head(repo)
                if self.rev_calls == 1:
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": cur_head},
                        "requirements": [{"asked": "VAL is 3", "status": "not_met", "where": "app.py:1"}],
                        "findings": [{"id": "F1", "severity": "major", "location": "app.py:1", "claim": "VAL is 2", "evidence": "app.py", "recommendation": "set 3", "requirement": 1}],
                        "prior": [], "runs": [{"command": "python3 tests/prot.py", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                        "examined": ["candidate/app.py"], "not_examined": [],
                    }
                else:
                    # Create a gitignored protected file during Round 1 review just before ACCEPT!
                    # git status --porcelain is blind to it (mutated_live_repo=False), so pre_accept MUST catch it!
                    (repo / "tests" / "ignored_prot.py").write_text("late-dirty-during-accept\n", encoding="utf-8")
                    snap_before_refusal["head"] = export.git_head(repo)
                    snap_before_refusal["index"] = git_ops.git_ls_files_index(repo)
                    snap_before_refusal["disk"] = (repo / "tests" / "ignored_prot.py").read_bytes()
                    payload = {
                        "schema": REVIEW_SCHEMA, "verdict": "ACCEPT", "target": {"kind": "commit", "commit": cur_head},
                        "requirements": [
                            {"asked": "VAL is 3", "status": "met", "where": "app.py:1"},
                            {"asked": "note", "status": "disclosed", "where": "app.py:1"},
                        ],
                        "findings": [], "prior": [{"id": "F1", "resolved": True, "reason": "VAL is now 3"}],
                        "runs": [{"command": "python3 tests/prot.py", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                        "examined": ["candidate/app.py"], "not_examined": [],
                    }
                raw = (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": f"{b_m}\n{json.dumps(payload)}\n{e_m}", "usage": {"input_tokens": 60, "output_tokens": 20}}) + "\n").encode()
                return ExecResult(0, False, 0.5, raw, b"")

        out_dir_acc = self.root / "w2b_p2_out_acc"
        with redirect_stdout(io.StringIO()):
            rc_acc = cli.main(
                ["run", str(repo), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", base_sha, "--max-repairs", "1", "--repair-scope", str(scope_path), "--out", str(out_dir_acc)],
                which=which, runner=_AcceptWithLateDirtyRunner(), admission=LocalAdmission(stream=io.StringIO()),
            )
        self.assertEqual(rc_acc, 1)
        rep_acc = json.loads((out_dir_acc / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(rep_acc["accepted"])
        self.assertEqual(rep_acc["accepted_not_checked"], 0)
        self.assertEqual(rep_acc["accepted_disclosed"], 0)
        self.assertEqual(rep_acc["stop_reason"], "repair_protected_path_dirty")
        self.assertEqual(rep_acc["rounds"][1]["review"]["verdict"], "ACCEPT")
        self.assertFalse(rep_acc["preserved_initial_commit"])
        # Exact HEAD, raw index, and disk bytes preserved unchanged!
        self.assertEqual(export.git_head(repo), snap_before_refusal["head"])
        self.assertEqual(git_ops.git_ls_files_index(repo), snap_before_refusal["index"])
        self.assertEqual((repo / "tests" / "ignored_prot.py").read_bytes(), snap_before_refusal["disk"])
        md_acc = (out_dir_acc / "report.md").read_text(encoding="utf-8")
        self.assertIn("ACCEPT (controller refused)", md_acc)
        self.assertIn("Controller check (`pre_accept`): refused (`repair_protected_path_dirty`)", md_acc)

        # 11. M1 real-Git file-to-directory violation (file pkg -> dir pkg/sub.py):
        #     (a) clean committed replacement restores pkg file back to C1 cleanly!
        #     (b) extra untracked file inside pkg/ vetoes restore and preserves local bytes!
        _git(repo, "reset", "--hard", "-q", c1_sha)
        if (repo / "tests" / "ignored_prot.py").exists():
            (repo / "tests" / "ignored_prot.py").unlink()
        (repo / "pkg").write_text("orig-file\n", encoding="utf-8")
        _git(repo, "add", "pkg")
        _git(repo, "commit", "-qm", "c1 with pkg file")
        c1_pkg = export.git_head(repo)
        br = git_ops.git_branch_name(repo)
        _git(repo, "rm", "-q", "pkg")
        (repo / "pkg").mkdir()
        (repo / "pkg" / "sub.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", "pkg/sub.py")
        _git(repo, "commit", "-qm", "c2 replaces pkg file with dir")
        c2_pkg = export.git_head(repo)

        # (b) With an extra untracked file inside pkg/, both verify_live and git_restore_commit refuse and preserve it!
        (repo / "pkg" / "keep.txt").write_text("precious-local\n", encoding="utf-8")
        self.assertEqual(
            protected_live.verify_live_protected_paths(repo, commit=c2_pkg, protected_paths=("pkg",), git=real_git, checkpoint="pre_restore").stop_reason,
            "repair_protected_path_dirty",
        )
        with self.assertRaises(Refused):
            git_ops.git_restore_commit(repo, c1_pkg, expected_branch=br, expected_head=c2_pkg)
        self.assertEqual((repo / "pkg" / "keep.txt").read_text(encoding="utf-8"), "precious-local\n")
        self.assertEqual(export.git_head(repo), c2_pkg)

        # (a) Remove untracked file AND configure a repo clean/smudge filter (N6): clean committed dir pkg/sub.py
        #     passes verify_live AND restores cleanly to file pkg with ZERO filter execution!
        (repo / "pkg" / "keep.txt").unlink()
        filt_marker = repo / "obs_filter_ran.txt"
        (repo / ".gitattributes").write_text("pkg/sub.py filter=obsbad\n", encoding="utf-8")
        _git(repo, "add", ".gitattributes")
        _git(repo, "commit", "-qm", "c2 with gitattributes filter")
        c2_pkg = export.git_head(repo)
        _git(repo, "config", "filter.obsbad.clean", f"sh -c 'echo clean > {filt_marker}; cat'")
        _git(repo, "config", "filter.obsbad.smudge", f"sh -c 'echo smudge > {filt_marker}; cat'")
        self.assertTrue(
            protected_live.verify_live_protected_paths(repo, commit=c2_pkg, protected_paths=("pkg",), git=real_git, checkpoint="pre_restore").ok
        )
        restored_sha = git_ops.git_restore_commit(repo, c1_pkg, expected_branch=br, expected_head=c2_pkg)
        self.assertEqual(restored_sha, c1_pkg)
        self.assertTrue((repo / "pkg").is_file())
        self.assertEqual((repo / "pkg").read_text(encoding="utf-8"), "orig-file\n")
        self.assertFalse(filt_marker.exists())

        # 12. N4 real-Git literal pathspec collision: ':(literal)name' untracked file MUST NOT be approved via tracked 'name'!
        (repo / "name").write_text("clean-tracked\n", encoding="utf-8")
        (repo / ":(literal)name").write_text("orig-literal\n", encoding="utf-8")
        _git(repo, "--literal-pathspecs", "add", "--", "name", ":(literal)name")
        _git(repo, "commit", "-qm", "c1 with literal pathspec filename")
        c1_lit = export.git_head(repo)
        _git(repo, "--literal-pathspecs", "rm", "-q", "--", ":(literal)name")
        _git(repo, "commit", "-qm", "c2 deletes literal pathspec filename")
        c2_lit = export.git_head(repo)
        (repo / ":(literal)name").write_text("precious-untracked-literal\n", encoding="utf-8")
        with self.assertRaises(Refused):
            git_ops.git_restore_commit(repo, c1_lit, expected_branch=br, expected_head=c2_lit)
        self.assertEqual((repo / ":(literal)name").read_text(encoding="utf-8"), "precious-untracked-literal\n")
        self.assertEqual(export.git_head(repo), c2_lit)

    def test_wave2b_part3_compat_export_restore_and_default_runner_integration(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        import hashlib
        import io
        import shutil
        import sys
        import time
        from sortie_kit import cli, compat_isolation, compat_spec
        from sortie_kit.compat_spec import (
            CompatibilityError,
            INERT_CONTROL_EXPECTED_STDOUT_SHA256,
            INERT_CONTROL_PROBE_SHA256,
        )
        from sortie_kit.models import REPAIR_SCOPE_SCHEMA, REVIEW_SCHEMA, ExecResult, LocalAdmission

        repo = self.root / "w2b_p3_repo"
        base_sha = _init_repo(repo)
        (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-qm", "c1 initial candidate")
        c1_sha = export.git_head(repo)

        # 1. export_clean_candidate exports cleanly with skipped=0, enforces 5s minimum, and rejects gitlinks.
        exp_scratch = self.root / "exp_clean"
        exp_scratch.mkdir()
        info = compat_isolation.export_clean_candidate(
            repo=repo, commit=c1_sha, scratch_dir=exp_scratch, work_deadline=time.monotonic() + 20.0,
        )
        self.assertEqual(info["skipped"], 0)
        self.assertTrue((Path(info["candidate_path"]) / "app.py").is_file())
        with self.assertRaises(CompatibilityError) as ctx_b:
            compat_isolation.export_clean_candidate(
                repo=repo, commit=c1_sha, scratch_dir=exp_scratch, work_deadline=time.monotonic() + 2.0,
            )
        self.assertEqual(ctx_b.exception.reason, "insufficient_export_budget")

        sub_repo = self.root / "w2b_p3_sub"
        _init_repo(sub_repo)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_repo), "submod"],
            check=True, capture_output=True, timeout=15,
        )
        _git(repo, "commit", "-qm", "commit with gitlink")
        gl_sha = export.git_head(repo)
        with self.assertRaises(CompatibilityError) as ctx_gl:
            compat_isolation.export_clean_candidate(
                repo=repo, commit=gl_sha, scratch_dir=exp_scratch, work_deadline=time.monotonic() + 20.0,
            )
        self.assertEqual(ctx_gl.exception.reason, "gitlink_in_tree")
        _git(repo, "reset", "--hard", "-q", c1_sha)
        if (repo / "submod").exists():
            shutil.rmtree(repo / "submod", ignore_errors=True)

        # 2. End-to-end CLI with real Git: clean mismatch restores C1, unconfirmed cleanup vetoes restore (keeps C2).
        direction = self.root / "w2b_p3_dir.md"
        direction.write_bytes(b"Update app.py while preserving compatibility.\n")
        probe = self.root / "w2b_p3_probe.py"
        probe.write_bytes(b"print('ok')\n")
        probe_sha = hashlib.sha256(probe.read_bytes()).hexdigest()
        exp_out = "b" * 64
        rt_pin = "a" * 64
        scope_path = self.root / "w2b_p3_scope.json"
        scope_path.write_text(json.dumps({
            "schema": REPAIR_SCOPE_SCHEMA,
            "direction_sha256": hashlib.sha256(direction.read_bytes()).hexdigest(),
            "base_commit": base_sha,
            "protected_behaviors": ["Preserve VALUE == 1"],
            "protected_paths": [],
            "compatibility": {
                "probe_path": str(probe),
                "probe_sha256": probe_sha,
                "expected_stdout_sha256": exp_out,
                "runtime_sha256": rt_pin,
            },
        }), encoding="utf-8")

        class _RealGitSeatRunner:
            def __init__(self) -> None:
                self.rev_n = 0

            def run(self, argv: list[str], *, cwd: Path, timeout_seconds: float, env=None) -> ExecResult:
                rmd = (Path(cwd) / "REVIEW.md") if (Path(cwd) / "REVIEW.md").is_file() else (Path(cwd).parent / "REVIEW.md")
                if rmd.is_file():
                    self.rev_n += 1
                    txt = rmd.read_text(encoding="utf-8")
                    nonce = txt.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    cur_sha = export.git_head(repo)
                    if self.rev_n == 1:
                        payload = {
                            "schema": REVIEW_SCHEMA, "verdict": "CHANGES",
                            "target": {"kind": "commit", "commit": cur_sha},
                            "requirements": [{"asked": "fix", "status": "not_met", "where": "app.py:1"}],
                            "findings": [{"id": "F1", "severity": "major", "location": "app.py:1", "claim": "fix", "evidence": "e", "recommendation": "r", "requirement": 1}],
                            "runs": [{"command": "true", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                            "prior": [], "examined": ["app.py"], "not_examined": [],
                        }
                    else:
                        payload = {
                            "schema": REVIEW_SCHEMA, "verdict": "ACCEPT",
                            "target": {"kind": "commit", "commit": cur_sha},
                            "requirements": [{"asked": "fix", "status": "met", "where": "app.py:1"}],
                            "findings": [],
                            "runs": [{"command": "true", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                            "prior": [{"id": "F1", "resolved": True, "reason": "fixed"}], "examined": ["app.py"], "not_examined": [],
                        }
                    body = f"===BEGIN-SORTIE-REVIEW-{nonce}===\n{json.dumps(payload)}\n===END-SORTIE-REVIEW-{nonce}===\n"
                    out_b = (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": body}) + "\n").encode("utf-8")
                    return ExecResult(exit_code=0, timed_out=False, elapsed_seconds=0.1, stdout=out_b, stderr=b"")
                (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
                _git(repo, "add", "app.py")
                _git(repo, "commit", "-qm", "c2 repair")
                out_b = (json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}) + "\n").encode("utf-8")
                return ExecResult(exit_code=0, timed_out=False, elapsed_seconds=0.1, stdout=out_b, stderr=b"")

        class _CompatOutcomeRunner:
            def __init__(self, *, mode: str) -> None:
                self.mode = mode

            def dry_run(self, spec, *, deadline=None):
                return {"mode": "dry_run", "valid": True, "live_isolation": "untested"}

            def preflight(self, spec, *, run_id: str, deadline=None):
                return {
                    "started": True, "completed": True, "run_id": run_id, "round": -1, "commit": None,
                    "inert_control": True, "runtime_sha256": spec.runtime_sha256,
                    "probe_sha256": INERT_CONTROL_PROBE_SHA256,
                    "expected_stdout_sha256": INERT_CONTROL_EXPECTED_STDOUT_SHA256,
                    "status": "pass", "reason": "digest_match", "accepted": True,
                    "launched": True, "leaf_created": True, "scratch_created": True, "scratch_removed": True,
                    "isolation_confirmed": True, "gate_approved": True, "cleanup_confirmed": True,
                    "removal_confirmed": True, "restore_vetoed": False, "timed_out": False,
                    "interrupted": False, "overflow": False, "stream_read_error": None,
                    "leftover_before_kill": False, "pre_kill_pop_unverified": False,
                    "checkout_dirty_during_run": False, "exit_code": 0, "stdout_bytes": 12,
                    "stderr_bytes": 0, "observed_stdout_sha256": INERT_CONTROL_EXPECTED_STDOUT_SHA256,
                    "stderr_sha256": None, "elapsed_seconds": 0.1,
                    "runtime_identity": {"runtime_sha256": spec.runtime_sha256, "st_dev": 1, "st_ino": 100, "mount_id": 80},
                }

            def check_commit(self, spec, *, repo, commit, run_id, round_num, deadline, expected_runtime_identity=None):
                clean = self.mode == "mismatch"
                return {
                    "started": True, "completed": True, "run_id": run_id, "round": round_num, "commit": commit,
                    "inert_control": False, "runtime_sha256": spec.runtime_sha256,
                    "probe_sha256": spec.probe_sha256, "expected_stdout_sha256": spec.expected_stdout_sha256,
                    "status": ("mismatch" if clean else "unverified"),
                    "reason": ("digest_mismatch" if clean else "cleanup_unconfirmed"),
                    "accepted": False, "launched": True, "leaf_created": True, "scratch_created": True,
                    "scratch_removed": clean, "isolation_confirmed": True, "gate_approved": True,
                    "cleanup_confirmed": clean, "removal_confirmed": clean, "restore_vetoed": not clean,
                    "timed_out": False, "interrupted": False, "overflow": False, "stream_read_error": None,
                    "leftover_before_kill": False, "pre_kill_pop_unverified": False,
                    "checkout_dirty_during_run": False, "exit_code": 0, "stdout_bytes": 12,
                    "stderr_bytes": 0, "observed_stdout_sha256": "c" * 64, "stderr_sha256": None,
                    "elapsed_seconds": 0.1,
                    "runtime_identity": {"runtime_sha256": spec.runtime_sha256, "st_dev": 1, "st_ino": 100, "mount_id": 80},
                }

        which = lambda name: f"/usr/bin/{name}" if name in ("codex", "claude") else None
        out_mm = self.root / "w2b_p3_out_mm"
        with redirect_stdout(io.StringIO()):
            rc_mm = cli.main(
                ["run", str(repo), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", base_sha, "--max-repairs", "1", "--repair-scope", str(scope_path), "--out", str(out_mm)],
                which=which, runner=_RealGitSeatRunner(), admission=LocalAdmission(stream=io.StringIO()),
                sandbox_check=lambda seat, **_kw: seat, compat_runner=_CompatOutcomeRunner(mode="mismatch"),
            )
        self.assertEqual(rc_mm, 1)
        rep_mm = json.loads((out_mm / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep_mm["stop_reason"], "repair_compatibility_mismatch")
        self.assertTrue(rep_mm["preserved_initial_commit"])
        self.assertEqual(export.git_head(repo), c1_sha)
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")

        out_uv = self.root / "w2b_p3_out_uv"
        with redirect_stdout(io.StringIO()):
            rc_uv = cli.main(
                ["run", str(repo), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", base_sha, "--max-repairs", "1", "--repair-scope", str(scope_path), "--out", str(out_uv)],
                which=which, runner=_RealGitSeatRunner(), admission=LocalAdmission(stream=io.StringIO()),
                sandbox_check=lambda seat, **_kw: seat, compat_runner=_CompatOutcomeRunner(mode="unverified_veto"),
            )
        self.assertEqual(rc_uv, 1)
        rep_uv = json.loads((out_uv / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep_uv["stop_reason"], "repair_compatibility_unverified")
        self.assertFalse(rep_uv["preserved_initial_commit"])
        self.assertNotEqual(export.git_head(repo), c1_sha)
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VALUE = 2\n")
        _git(repo, "reset", "--hard", "-q", c1_sha)

        # 3. Default LinuxBwrapCompatRunner refuses unprovisioned runtime on ANY platform (dry-run exit 2, live exit 1, 0 model calls).
        err_def = io.StringIO()
        with redirect_stderr(err_def):
            rc_dry = cli.main(
                ["run", str(repo), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", base_sha, "--repair-scope", str(scope_path), "--dry-run"],
                which=which, admission=LocalAdmission(stream=err_def), sandbox_check=lambda seat, **_kw: seat,
            )
        self.assertEqual(rc_dry, 2)
        if sys.platform != "linux":
            self.assertIn("unsupported_platform", err_def.getvalue())
        else:
            self.assertIn("repair_compatibility_unverified", err_def.getvalue())
        out_def = self.root / "w2b_p3_out_def"
        calls_def = []

        class _NoCallRunner:
            def run(self, *a, **kw):
                calls_def.append(a)
                raise AssertionError("model seat must not be called when compatibility preflight fails")

        with redirect_stdout(io.StringIO()):
            rc_live = cli.main(
                ["run", str(repo), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                 "--review-existing", base_sha, "--repair-scope", str(scope_path), "--out", str(out_def)],
                which=which, runner=_NoCallRunner(), admission=LocalAdmission(stream=io.StringIO()),
                sandbox_check=lambda seat, **_kw: seat,
            )
        self.assertEqual(rc_live, 1)
        self.assertEqual(calls_def, [])
        rep_def = json.loads((out_def / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep_def["stop_reason"], "repair_compatibility_unverified")
        if sys.platform != "linux":
            self.assertEqual(rep_def["compatibility_preflight"]["reason"], "unsupported_platform")
        else:
            self.assertIn(rep_def["compatibility_preflight"]["reason"], ("sandbox_unavailable", "cgroup_unavailable", "runtime_missing"))

    def test_ordinary_run_real_git_round0_restore_and_dirty_abort_refusals(self) -> None:
        import io
        from sortie_kit import cli, review

        which = lambda exe: "/usr/bin/fake" if exe in ("codex", "claude") else None

        def _rev_changes(commit_sha: str, nonce: str, *, prior: list[dict] | None = None) -> bytes:
            b_m, e_m = review.make_markers(nonce)
            payload = {
                "schema": REVIEW_SCHEMA, "verdict": "CHANGES", "target": {"kind": "commit", "commit": commit_sha},
                "requirements": [{"asked": "fix add", "status": "not_met", "where": "app.py:1"}],
                "findings": [] if prior else [{"id": "F1", "severity": "major", "location": "app.py:1", "claim": "still wrong", "evidence": "test failed", "recommendation": "fix", "requirement": 1}],
                "prior": prior or [], "runs": [{"command": "python3 -m unittest", "ran": True, "exit_code": 1, "summary": "1 fail", "why": ""}],
                "examined": ["change.patch"], "not_examined": [],
            }
            return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": f"{b_m}\n{json.dumps(payload)}\n{e_m}"}).encode()

        def _make_runner(repo_path: Path, mode: str):
            class _RealOrdRunner:
                def __init__(self) -> None:
                    self.n = 0

                def run(self, argv, *, cwd, timeout_seconds, env=None):
                    self.n += 1
                    cwd_p = Path(cwd)
                    if self.n == 1:
                        (repo_path / "app.py").write_text("VAL = 'round0'\n", encoding="utf-8")
                        _git(repo_path, "add", "app.py")
                        _git(repo_path, "commit", "-qm", "round 0 commit")
                        return runner.ExecResult(0, False, 0.2, json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "r0"}}).encode(), b"")
                    if self.n == 2:
                        rmd = (cwd_p / "REVIEW.md").read_text(encoding="utf-8")
                        nonce = rmd.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                        return runner.ExecResult(0, False, 0.2, _rev_changes(export.git_head(repo_path), nonce), b"")
                    if self.n == 3:
                        if mode == "clean_restore":
                            (repo_path / "app.py").write_text("VAL = 'bad-repair'\n", encoding="utf-8")
                            (repo_path / "untracked_note.txt").write_text("keep-untracked\n", encoding="utf-8")
                            _git(repo_path, "add", "app.py")
                            _git(repo_path, "commit", "-qm", "bad repair commit")
                            return runner.ExecResult(0, False, 0.2, json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "r1"}}).encode(), b"")
                        if mode == "dirty_c0":
                            (repo_path / "app.py").write_text("VAL = 'uncommitted-on-c0'\n", encoding="utf-8")
                            return runner.ExecResult(1, False, 0.2, b"", b"aborted")
                        if mode == "sweep_all":
                            (repo_path / "app.py").write_text("VAL = 'swept-repair'\n", encoding="utf-8")
                            _git(repo_path, "add", "-A")
                            _git(repo_path, "commit", "-qm", "repair with git add -A")
                            return runner.ExecResult(0, False, 0.2, json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "r1"}}).encode(), b"")
                        (repo_path / "app.py").write_text("VAL = 'repair-c1'\n", encoding="utf-8")
                        _git(repo_path, "add", "app.py")
                        _git(repo_path, "commit", "-qm", "repair commit c1")
                        (repo_path / "app.py").write_text("VAL = 'uncommitted-on-c1'\n", encoding="utf-8")
                        return runner.ExecResult(1, False, 0.2, b"", b"aborted after commit")
                    rmd = (cwd_p / "REVIEW.md").read_text(encoding="utf-8")
                    nonce = rmd.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    return runner.ExecResult(
                        0, False, 0.2,
                        _rev_changes(export.git_head(repo_path), nonce, prior=[{"id": "F1", "resolved": False, "reason": "still wrong"}]),
                        b"",
                    )
            return _RealOrdRunner()

        direction = self.root / "ord_restore_dir.md"
        direction.write_text("Update app.py.\n", encoding="utf-8")

        # 1. Ordinary multi-round unaccepted restores real git HEAD & tracked files to C0, keeping untracked & gitignored files.
        repo1 = self.root / "ord_repo_clean"
        _init_repo(repo1)
        (repo1 / ".gitignore").write_text(".venv/\n", encoding="utf-8")
        _git(repo1, "add", ".gitignore")
        _git(repo1, "commit", "-qm", "ignore venv")
        (repo1 / ".venv").mkdir()
        (repo1 / ".venv" / "keep.txt").write_text("venv-kept\n", encoding="utf-8")
        out1 = self.root / "ord_out_clean"
        rc1 = cli.main(
            ["run", str(repo1), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--max-repairs", "1", "--out", str(out1)],
            which=which, runner=_make_runner(repo1, "clean_restore"), admission=LocalAdmission(stream=io.StringIO()),
            sandbox_check=lambda seat, **_kw: seat,
        )
        self.assertEqual(rc1, 1)
        rep1 = json.loads((out1 / "report.json").read_text(encoding="utf-8"))
        c0_sha = rep1["rounds"][0]["commit"]
        c1_sha = rep1["rounds"][1]["commit"]
        self.assertEqual(rep1["stop_reason"], "max_repairs_exhausted")
        self.assertTrue(rep1["preserved_initial_commit"])
        self.assertEqual(rep1["final_commit"], c0_sha)
        self.assertEqual(rep1["unaccepted_commit"], c1_sha)
        self.assertEqual(export.git_head(repo1), c0_sha)
        self.assertEqual((repo1 / "app.py").read_text(encoding="utf-8"), "VAL = 'round0'\n")
        self.assertEqual((repo1 / "untracked_note.txt").read_text(encoding="utf-8"), "keep-untracked\n")
        self.assertEqual((repo1 / ".venv" / "keep.txt").read_text(encoding="utf-8"), "venv-kept\n")
        md1 = (out1 / "report.md").read_text(encoding="utf-8")
        self.assertIn("round 0 commit preserved", md1)
        self.assertIn("Leftover untracked paths", md1)

        # 2. Aborted repair leaving HEAD at C0 with uncommitted tracked edits -> preserved_initial_commit=False, edits survive.
        repo2 = self.root / "ord_repo_dirty_c0"
        _init_repo(repo2)
        out2 = self.root / "ord_out_dirty_c0"
        rc2 = cli.main(
            ["run", str(repo2), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--max-repairs", "1", "--out", str(out2)],
            which=which, runner=_make_runner(repo2, "dirty_c0"), admission=LocalAdmission(stream=io.StringIO()),
            sandbox_check=lambda seat, **_kw: seat,
        )
        self.assertEqual(rc2, 1)
        rep2 = json.loads((out2 / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(rep2["preserved_initial_commit"])
        self.assertIn("tracked or staged edits", rep2.get("preserve_skipped_reason") or "")
        self.assertEqual(export.git_head(repo2), rep2["rounds"][0]["commit"])
        self.assertEqual((repo2 / "app.py").read_text(encoding="utf-8"), "VAL = 'uncommitted-on-c0'\n")

        # 3. Aborted repair leaving HEAD at C1 with uncommitted tracked edits -> git_restore_commit refuses, edits survive.
        repo3 = self.root / "ord_repo_dirty_c1"
        _init_repo(repo3)
        out3 = self.root / "ord_out_dirty_c1"
        rc3 = cli.main(
            ["run", str(repo3), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--max-repairs", "1", "--out", str(out3)],
            which=which, runner=_make_runner(repo3, "dirty_c1"), admission=LocalAdmission(stream=io.StringIO()),
            sandbox_check=lambda seat, **_kw: seat,
        )
        self.assertEqual(rc3, 1)
        rep3 = json.loads((out3 / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(rep3["preserved_initial_commit"])
        self.assertIn("uncommitted tracked or staged changes", rep3.get("preserve_error") or "")
        self.assertEqual(rep3["final_commit"], rep3["rounds"][1]["commit"])
        self.assertEqual(export.git_head(repo3), rep3["rounds"][1]["commit"])
        self.assertEqual((repo3 / "app.py").read_text(encoding="utf-8"), "VAL = 'uncommitted-on-c1'\n")

        # 4. M1 regression: pre-existing untracked operator file swept into repair commit via git add -A MUST NOT be deleted.
        repo4 = self.root / "ord_repo_pre_untracked"
        _init_repo(repo4)
        (repo4 / "operator_notes.txt").write_text("precious-operator-notes\n", encoding="utf-8")
        out4 = self.root / "ord_out_pre_untracked"
        rc4 = cli.main(
            ["run", str(repo4), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--max-repairs", "1", "--out", str(out4)],
            which=which, runner=_make_runner(repo4, "sweep_all"), admission=LocalAdmission(stream=io.StringIO()),
            sandbox_check=lambda seat, **_kw: seat,
        )
        self.assertEqual(rc4, 1)
        rep4 = json.loads((out4 / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep4["stop_reason"], "max_repairs_exhausted")
        self.assertFalse(rep4["preserved_initial_commit"])
        self.assertIn("uncommitted or untracked changes before run started", rep4.get("preserve_skipped_reason") or "")
        self.assertEqual(rep4["final_commit"], rep4["rounds"][1]["commit"])
        self.assertEqual(export.git_head(repo4), rep4["rounds"][1]["commit"])
        self.assertEqual((repo4 / "operator_notes.txt").read_text(encoding="utf-8"), "precious-operator-notes\n")

        # 5. M1 regression: pre-existing uncommitted tracked edit swept into repair commit via git add -A MUST NOT be reverted.
        repo5 = self.root / "ord_repo_pre_tracked"
        _init_repo(repo5)
        (repo5 / "test_app.py").write_text("# pre-existing operator edit\n", encoding="utf-8")
        out5 = self.root / "ord_out_pre_tracked"
        rc5 = cli.main(
            ["run", str(repo5), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--max-repairs", "1", "--out", str(out5)],
            which=which, runner=_make_runner(repo5, "sweep_all"), admission=LocalAdmission(stream=io.StringIO()),
            sandbox_check=lambda seat, **_kw: seat,
        )
        self.assertEqual(rc5, 1)
        rep5 = json.loads((out5 / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(rep5["preserved_initial_commit"])
        self.assertIn("uncommitted or untracked changes before run started", rep5.get("preserve_skipped_reason") or "")
        self.assertEqual((repo5 / "test_app.py").read_text(encoding="utf-8"), "# pre-existing operator edit\n")

        # 6. M1 regression: clean repo with --out inside working tree swept via git add -A MUST NOT be deleted on restore.
        repo6 = self.root / "ord_repo_in_out"
        _init_repo(repo6)
        out6 = repo6 / "sortie-out"
        rc6 = cli.main(
            ["run", str(repo6), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--max-repairs", "1", "--out", str(out6)],
            which=which, runner=_make_runner(repo6, "sweep_all"), admission=LocalAdmission(stream=io.StringIO()),
            sandbox_check=lambda seat, **_kw: seat,
        )
        self.assertEqual(rc6, 1)
        rep6 = json.loads((out6 / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(rep6["preserved_initial_commit"])
        self.assertIn("output directory is inside the repository working tree", rep6.get("preserve_skipped_reason") or "")
        self.assertTrue((out6 / "round-0-builder.stdout.log").is_file())
        self.assertTrue((out6 / "report.md").is_file())

    def test_real_git_verify_repair_cmd_end_to_end(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        import io
        from sortie_kit import cli
        from sortie_kit.models import ExecResult, LocalAdmission
        from sortie_kit.runner import SubprocessRunner

        real_runner = SubprocessRunner()
        which = lambda name: f"/usr/bin/{name}" if name in ("codex", "claude") else None

        def _make_hybrid_runner(repo: Path, *, repair_breaks: bool):
            class _HybridRunner:
                def __init__(self) -> None:
                    self.b_turn = 0
                    self.r_turn = 0

                def run(self, argv, *, cwd, timeout_seconds, env=None) -> ExecResult:
                    if argv[0].endswith("codex"):
                        if self.b_turn == 0:
                            # C0: passes app check (returns a + b).
                            (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
                            _git(repo, "add", "app.py")
                            _git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "c0 good")
                        else:
                            # C1: either breaks add() or keeps it passing.
                            body = "def add(a, b):\n    return a - b\n" if repair_breaks else "def add(a, b):\n    return int(a) + int(b)\n"
                            (repo / "app.py").write_text(body, encoding="utf-8")
                            _git(repo, "add", "app.py")
                            _git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "c1 repair")
                        self.b_turn += 1
                        return ExecResult(0, False, 0.1, b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n', b"")
                    if argv[0].endswith("claude"):
                        verdict = "CHANGES" if self.r_turn == 0 else "ACCEPT"
                        prior = [] if self.r_turn == 0 else [{"id": "F1", "resolved": True, "reason": "done"}]
                        findings = [{"id": "F1", "severity": "major", "location": "app.py:1", "claim": "tweak", "evidence": "e", "recommendation": "r", "requirement": 1}] if verdict == "CHANGES" else []
                        reqs = [{"asked": "add", "status": "not_met" if verdict == "CHANGES" else "met", "where": "app.py:1"}]
                        self.r_turn += 1
                        review_md = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
                        nonce = review_md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                        payload = {
                            "schema": "sortie.review.v1", "target": {"kind": "commit", "commit": export.git_head(repo)},
                            "verdict": verdict, "requirements": reqs,
                            "runs": [{"command": "ok", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                            "findings": findings, "prior": prior, "examined": ["app.py"], "not_examined": [],
                        }
                        out_txt = f"===BEGIN-SORTIE-REVIEW-{nonce}===\n{json.dumps(payload)}\n===END-SORTIE-REVIEW-{nonce}===\n"
                        return ExecResult(0, False, 0.1, (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": out_txt}) + "\n").encode("utf-8"), b"")
                    # Real host execution of --verify-repair-cmd inside RealGitOps.export_candidate!
                    return real_runner.run(argv, cwd=cwd, timeout_seconds=timeout_seconds, env=env)
            return _HybridRunner()

        verify_cmd = (
            "python3 -c 'import os, app; "
            "assert os.environ.get(\"OPENAI_API_KEY\") is None; "
            "assert os.environ.get(\"SORTIE_VERIFY_PASS_TEST\") == \"yes\"; "
            "assert app.add(2, 3) == 5'"
        )
        direction = self.root / "vg_dir.md"
        direction.write_text("Implement add(a, b).\n", encoding="utf-8")

        old_env = {k: os.environ.get(k) for k in ("OPENAI_API_KEY", "SORTIE_VERIFY_PASS_TEST")}
        os.environ["OPENAI_API_KEY"] = "canary-openai-value-1234567890"
        os.environ["SORTIE_VERIFY_PASS_TEST"] = "yes"
        try:
            # 1. Regression on C1: real export_candidate + real subprocess vetoes ACCEPT and restores C0!
            repo_reg = self.root / "vg_repo_reg"
            _init_repo(repo_reg)
            out_reg = self.root / "vg_out_reg"
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc_reg = cli.main(
                    [
                        "run", str(repo_reg), str(direction),
                        "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                        "--max-repairs", "1", "--pass-env", "SORTIE_VERIFY_PASS_TEST",
                        "--verify-repair-cmd", verify_cmd, "--out", str(out_reg),
                    ],
                    which=which, runner=_make_hybrid_runner(repo_reg, repair_breaks=True),
                    admission=LocalAdmission(stream=io.StringIO()), sandbox_check=lambda seat, **_kw: seat,
                )
            self.assertEqual(rc_reg, 1)
            rep_reg = json.loads((out_reg / "report.json").read_text(encoding="utf-8"))
            self.assertFalse(rep_reg["accepted"])
            self.assertEqual(rep_reg["stop_reason"], "repair_gate_regressed")
            self.assertTrue(rep_reg["preserved_initial_commit"])
            c0_sha = rep_reg["rounds"][0]["commit"]
            self.assertEqual(rep_reg["final_commit"], c0_sha)
            self.assertEqual(export.git_head(repo_reg), c0_sha)
            self.assertIn("return a + b", (repo_reg / "app.py").read_text(encoding="utf-8"))

            # 2. Clean passing repair on C1 with --out INSIDE repo: after-check runs before logs -> ACCEPT!
            repo_ok = self.root / "vg_repo_ok"
            _init_repo(repo_ok)
            out_ok = repo_ok / "in_repo_out"
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc_ok = cli.main(
                    [
                        "run", str(repo_ok), str(direction),
                        "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5",
                        "--max-repairs", "1", "--pass-env", "SORTIE_VERIFY_PASS_TEST",
                        "--verify-repair-cmd", verify_cmd, "--out", str(out_ok),
                    ],
                    which=which, runner=_make_hybrid_runner(repo_ok, repair_breaks=False),
                    admission=LocalAdmission(stream=io.StringIO()), sandbox_check=lambda seat, **_kw: seat,
                )
            self.assertEqual(rc_ok, 0)
            rep_ok = json.loads((out_ok / "report.json").read_text(encoding="utf-8"))
            self.assertTrue(rep_ok["accepted"])
            self.assertEqual(rep_ok["rounds"][1]["verify_gate"]["outcome"], "passed")
            self.assertFalse(rep_ok["rounds"][1]["verify_gate"]["mutated_live_repo"])
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_real_git_review_when_hardening_and_end_to_end(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        import io
        from sortie_kit import cli, git_ops, review_gate
        from sortie_kit.models import ExecResult, LocalAdmission

        repo = self.root / "rw_repo"
        _init_repo(repo)
        base = export.git_head(repo)

        # Adversarial repo-local diff settings must be neutralized by git_diff_gate_raw.
        _git(repo, "config", "diff.context", "0")
        _git(repo, "config", "color.diff", "always")
        _git(repo, "config", "diff.ignoreSubmodules", "all")

        # 1. Tiny clean edit passes hardened raw inspection cleanly.
        (repo / "app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "tiny")
        c_tiny = export.git_head(repo)
        raw_tiny = git_ops.git_diff_gate_raw(repo, base, c_tiny, max_patch_bytes=3072)
        self.assertEqual(review_gate.parse_numstat_z(raw_tiny["numstat_raw"]), [(1, 1, "app.py")])
        self.assertEqual(review_gate.parse_raw_z(raw_tiny["raw_meta"])[0][4], "M")
        self.assertFalse(raw_tiny["patch_truncated"])
        self.assertFalse(raw_tiny["patch_has_nul"])

        # 2. Binary file forced to text via .git/info/attributes is still detected via patch_has_nul.
        info_attrs = repo / ".git" / "info" / "attributes"
        info_attrs.write_text("*.dat diff\n", encoding="utf-8")
        (repo / "blob.dat").write_bytes(b"hdr\x00payload\n")
        _git(repo, "add", "blob.dat")
        _git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "bin-attr")
        c_bin = export.git_head(repo)
        raw_bin = git_ops.git_diff_gate_raw(repo, c_tiny, c_bin, max_patch_bytes=3072)
        self.assertTrue(raw_bin["patch_has_nul"])

        # 3. Symlink mode 120000 is surfaced by --raw -z --no-abbrev.
        os.symlink("app.py", repo / "alias.py")
        _git(repo, "add", "alias.py")
        _git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "symlink")
        c_sym = export.git_head(repo)
        raw_sym = git_ops.git_diff_gate_raw(repo, c_bin, c_sym, max_patch_bytes=3072)
        sym_meta = review_gate.parse_raw_z(raw_sym["raw_meta"])
        self.assertEqual(sym_meta[0][1], "120000")

        # 4. End-to-end CLI with --review-when auto skips tiny clean commit (exit 0, 0 reviewer calls).
        repo2 = self.root / "rw_cli_repo"
        _init_repo(repo2)
        direction = self.root / "rw_dir.md"
        direction.write_text("Add a small comment to app.py.\n", encoding="utf-8")
        which = lambda name: f"/usr/bin/{name}" if name in ("codex", "claude") else None

        class _SmallBuilderRunner:
            def __init__(self, target: Path, *, mode: str) -> None:
                self.target = target
                self.mode = mode
                self.reviewer_calls = 0

            def run(self, argv, *, cwd, timeout_seconds, env=None) -> ExecResult:
                if argv[0].endswith("codex"):
                    if self.mode == "tiny":
                        (self.target / "app.py").write_text("def add(a, b):\n    # tiny\n    return a + b\n", encoding="utf-8")
                        _git(self.target, "add", "app.py")
                        _git(self.target, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "tiny")
                    elif self.mode == "empty":
                        _git(self.target, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "--allow-empty", "-qm", "empty")
                    return ExecResult(exit_code=0, timed_out=False, elapsed_seconds=0.2, stdout=b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n', stderr=b"")
                self.reviewer_calls += 1
                review_md = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
                nonce = review_md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                payload = {
                    "schema": "sortie.review.v1", "target": {"kind": "commit", "commit": export.git_head(self.target)}, "verdict": "ACCEPT",
                    "requirements": [{"asked": "x", "status": "met", "where": "app.py:1"}],
                    "runs": [{"command": "ok", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                    "findings": [], "prior": [], "examined": ["app.py"], "not_examined": [],
                }
                body = f"===BEGIN-SORTIE-REVIEW-{nonce}===\n{json.dumps(payload)}\n===END-SORTIE-REVIEW-{nonce}===\n"
                return ExecResult(exit_code=0, timed_out=False, elapsed_seconds=0.2, stdout=(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": body}) + "\n").encode("utf-8"), stderr=b"")

        out_skip = self.root / "rw_out_skip"
        run_skip = _SmallBuilderRunner(repo2, mode="tiny")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc_skip = cli.main(
                ["run", str(repo2), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-when", "auto", "--out", str(out_skip)],
                which=which, runner=run_skip, admission=LocalAdmission(stream=io.StringIO()),
                sandbox_check=lambda seat, **_kw: seat,
            )
        self.assertEqual(rc_skip, 0)
        self.assertEqual(run_skip.reviewer_calls, 0)
        rep_skip = json.loads((out_skip / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep_skip["review_skipped"])
        self.assertFalse(rep_skip["accepted"])

        # 5. Empty commit triggers review under --review-when auto and stops (exit 1) under --review-when never.
        repo3 = self.root / "rw_empty_repo"
        _init_repo(repo3)
        out_empty = self.root / "rw_out_empty"
        run_empty = _SmallBuilderRunner(repo3, mode="empty")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc_empty = cli.main(
                ["run", str(repo3), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-when", "never", "--out", str(out_empty)],
                which=which, runner=run_empty, admission=LocalAdmission(stream=io.StringIO()),
                sandbox_check=lambda seat, **_kw: seat,
            )
        self.assertEqual(rc_empty, 1)
        self.assertEqual(run_empty.reviewer_calls, 0)
        rep_empty = json.loads((out_empty / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep_empty["stop_reason"], "empty_commit")

        # 6. M1 regression: modified binary with NUL on line 1, 12 intervening lines, only last line changed.
        # Under forced-text .git/info/attributes (*.dat diff), patch has NO NUL and numstat shows 1/1,
        # yet committed blob scan MUST still detect the binary and route --review-when auto to review!
        for attr_mode in ("default_attrs", "forced_text_attr"):
            repo_m1 = self.root / f"rw_m1_{attr_mode}"
            _init_repo(repo_m1)
            body_lines = [b"hdr\x00line0\n"] + [f"line{i}\n".encode("ascii") for i in range(1, 13)] + [b"tail-old\n"]
            (repo_m1 / "data.dat").write_bytes(b"".join(body_lines))
            _git(repo_m1, "add", "data.dat")
            _git(repo_m1, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "base bin")
            if attr_mode == "forced_text_attr":
                (repo_m1 / ".git" / "info" / "attributes").write_text("*.dat diff\n", encoding="utf-8")

            class _TailEditRunner:
                def __init__(self, target: Path) -> None:
                    self.target = target
                    self.reviewer_calls = 0

                def run(self, argv, *, cwd, timeout_seconds, env=None) -> ExecResult:
                    if argv[0].endswith("codex"):
                        new_lines = [b"hdr\x00line0\n"] + [f"line{i}\n".encode("ascii") for i in range(1, 13)] + [b"tail-new\n"]
                        (self.target / "data.dat").write_bytes(b"".join(new_lines))
                        _git(self.target, "add", "data.dat")
                        _git(self.target, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "edit tail")
                        return ExecResult(0, False, 0.1, b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n', b"")
                    self.reviewer_calls += 1
                    review_md = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
                    nonce = review_md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    payload = {
                        "schema": "sortie.review.v1", "target": {"kind": "commit", "commit": export.git_head(self.target)}, "verdict": "ACCEPT",
                        "requirements": [{"asked": "x", "status": "met", "where": "data.dat:1"}],
                        "runs": [{"command": "ok", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                        "findings": [], "prior": [], "examined": ["data.dat"], "not_examined": [],
                    }
                    body = f"===BEGIN-SORTIE-REVIEW-{nonce}===\n{json.dumps(payload)}\n===END-SORTIE-REVIEW-{nonce}===\n"
                    return ExecResult(0, False, 0.1, (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": body}) + "\n").encode("utf-8"), b"")

            out_m1 = self.root / f"rw_m1_out_{attr_mode}"
            r_m1 = _TailEditRunner(repo_m1)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc_m1 = cli.main(
                    ["run", str(repo_m1), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-when", "auto", "--out", str(out_m1)],
                    which=which, runner=r_m1, admission=LocalAdmission(stream=io.StringIO()),
                    sandbox_check=lambda seat, **_kw: seat,
                )
            self.assertEqual(rc_m1, 0, attr_mode)
            self.assertEqual(r_m1.reviewer_calls, 1, attr_mode)
            rep_m1 = json.loads((out_m1 / "report.json").read_text(encoding="utf-8"))
            self.assertNotIn("review_skipped", rep_m1, attr_mode)
            self.assertIn("binary_files_changed", rep_m1["review_gate"]["reasons"], attr_mode)
            if attr_mode == "forced_text_attr":
                self.assertEqual(rep_m1["review_gate"]["observed"]["binary_files"], 0)
                self.assertFalse(rep_m1["review_gate"]["observed"].get("patch_has_nul", False))
                self.assertTrue(rep_m1["review_gate"]["observed"]["blob_has_nul"])

        # 7. R2-M1 & R1-m1 real-staging regression: persistent git_diff_numstat failure with RealGitOps.
        # Default (omitted policy) and explicit always stop at host_error with 0 reviews;
        # auto carries the unavailable summary through real stage_review_copy, renders HOST.md unavailable, and reviews once.
        from unittest import mock
        for label, extra_cli, expect_accept in (
            ("omitted", [], False),
            ("explicit_always", ["--review-when", "always"], False),
            ("auto", ["--review-when", "auto"], True),
        ):
            repo_ns = self.root / f"rw_ns_{label}"
            _init_repo(repo_ns)
            out_ns = self.root / f"rw_ns_out_{label}"
            seen_host_md: list[str] = []

            class _NumstatProbeRunner:
                def __init__(self, target: Path) -> None:
                    self.target = target
                    self.reviewer_calls = 0

                def run(self, argv, *, cwd, timeout_seconds, env=None) -> ExecResult:
                    if argv[0].endswith("codex"):
                        (self.target / "app.py").write_text("def add(a, b):\n    # one line\n    return a + b\n", encoding="utf-8")
                        _git(self.target, "add", "app.py")
                        _git(self.target, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "tiny")
                        return ExecResult(0, False, 0.1, b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n', b"")
                    self.reviewer_calls += 1
                    seen_host_md.append((Path(cwd) / "evidence" / "HOST.md").read_text(encoding="utf-8"))
                    review_md = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
                    nonce = review_md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    payload = {
                        "schema": "sortie.review.v1", "target": {"kind": "commit", "commit": export.git_head(self.target)}, "verdict": "ACCEPT",
                        "requirements": [{"asked": "x", "status": "met", "where": "app.py:1"}],
                        "runs": [{"command": "ok", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                        "findings": [], "prior": [], "examined": ["app.py"], "not_examined": [],
                    }
                    body = f"===BEGIN-SORTIE-REVIEW-{nonce}===\n{json.dumps(payload)}\n===END-SORTIE-REVIEW-{nonce}===\n"
                    return ExecResult(0, False, 0.1, (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": body}) + "\n").encode("utf-8"), b"")

            r_ns = _NumstatProbeRunner(repo_ns)
            with (
                mock.patch.object(export, "git_diff_numstat", side_effect=Refused("persistent numstat failure")),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                rc_ns = cli.main(
                    ["run", str(repo_ns), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", *extra_cli, "--out", str(out_ns)],
                    which=which, runner=r_ns, admission=LocalAdmission(stream=io.StringIO()),
                    sandbox_check=lambda seat, **_kw: seat,
                )
            rep_ns = json.loads((out_ns / "report.json").read_text(encoding="utf-8"))
            if expect_accept:
                self.assertEqual(rc_ns, 0, label)
                self.assertEqual(r_ns.reviewer_calls, 1, label)
                self.assertTrue(rep_ns["accepted"], label)
                self.assertIn("diff_summary_unavailable", rep_ns["review_gate"]["reasons"], label)
                self.assertIn("- Diff summary: unavailable (git diff --numstat failed)", seen_host_md[0], label)
            else:
                self.assertEqual(rc_ns, 1, label)
                self.assertEqual(r_ns.reviewer_calls, 0, label)
                self.assertFalse(rep_ns["accepted"], label)
                self.assertEqual(rep_ns["stop_reason"], "host_error", label)

        # 8. Real-Git additive test-source edits under --review-when auto:
        # purely additive test in existing tests/test_app.py skips; line removal, @pytest.mark.skip,
        # fixture edit, and conftest.py edit all trigger preexisting_test_or_fixture_edited.
        for case_name, setup_files, edit_fn, expect_skip in (
            (
                "additive_test",
                {"tests/test_app.py": "def test_one():\n    assert 1 == 1\n"},
                lambda r: (r / "tests/test_app.py").write_text("def test_one():\n    assert 1 == 1\n\ndef test_two():\n    assert 2 == 2\n", encoding="utf-8"),
                True,
            ),
            (
                "additive_space_and_utf8",
                {"tests/test_caf\u00e9 space.py": "def test_a():\n    assert True\n"},
                lambda r: (r / "tests/test_caf\u00e9 space.py").write_text("def test_a():\n    assert True\n\ndef test_b():\n    assert True\n", encoding="utf-8"),
                True,
            ),
            (
                "delete_test_line",
                {"tests/test_app.py": "def test_one():\n    assert 1 == 1\n"},
                lambda r: (r / "tests/test_app.py").write_text("def test_one():\n    assert True\n", encoding="utf-8"),
                False,
            ),
            (
                "additive_pytest_skip",
                {"tests/test_app.py": "import pytest\n\ndef test_one():\n    assert 1 == 1\n"},
                lambda r: (r / "tests/test_app.py").write_text("import pytest\n\n@pytest.mark.skip(reason='later')\ndef test_one():\n    assert 1 == 1\n", encoding="utf-8"),
                False,
            ),
            (
                "additive_unittest_skip_attr",
                {"tests/test_x.py": "import unittest\n\nclass T(unittest.TestCase):\n    def test_one(self):\n        self.assertEqual(1, 2)\n"},
                lambda r: (r / "tests/test_x.py").write_text("import unittest\n\nclass T(unittest.TestCase):\n    __unittest_skip__ = True\n    def test_one(self):\n        self.assertEqual(1, 2)\n", encoding="utf-8"),
                False,
            ),
            (
                "additive_bare_raise_skiptest",
                {"tests/test_bare.py": "from unittest import SkipTest, TestCase\n\nclass T(TestCase):\n    def test_one(self):\n        self.assertEqual(1, 2)\n"},
                lambda r: (r / "tests/test_bare.py").write_text("from unittest import SkipTest, TestCase\n\nclass T(TestCase):\n    def test_one(self):\n        raise SkipTest\n        self.assertEqual(1, 2)\n", encoding="utf-8"),
                False,
            ),
            (
                "additive_go_build_ignore",
                {"pkg/foo_test.go": "package pkg\n\nimport \"testing\"\n\nfunc TestFoo(t *testing.T) { t.Fatal(\"x\") }\n"},
                lambda r: (r / "pkg/foo_test.go").write_text("//go:build ignore\n\npackage pkg\n\nimport \"testing\"\n\nfunc TestFoo(t *testing.T) { t.Fatal(\"x\") }\n", encoding="utf-8"),
                False,
            ),
            (
                "node_replaced_skip_same_hunk",
                {"tests/app.test.js": "import test from 'node:test';\ntest.skip\n('a', () => {});\ntest\n('b', () => { throw new Error('x'); });\n"},
                lambda r: (r / "tests/app.test.js").write_text("import test from 'node:test';\ntest.skip\n// comment\n('a', () => {});\ntest\n.skip\n('b', () => { throw new Error('x'); });\n", encoding="utf-8"),
                False,
            ),
            (
                "node_lone_dot_skip_outside_ctx",
                {"tests/app.test.js": "import test from 'node:test';\ntest\n\n\n\n('b', () => { throw new Error('x'); });\n"},
                lambda r: (r / "tests/app.test.js").write_text("import test from 'node:test';\ntest\n.skip\n\n\n\n('b', () => { throw new Error('x'); });\n", encoding="utf-8"),
                False,
            ),
            (
                "node_opt_bare_skip",
                {"tests/app.test.js": "import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n}, () => { throw new Error('x'); });\n"},
                lambda r: (r / "tests/app.test.js").write_text("import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n  skip: true,\n}, () => { throw new Error('x'); });\n", encoding="utf-8"),
                False,
            ),
            (
                "node_opt_dquote_skip",
                {"tests/app.test.js": "import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n}, () => { throw new Error('x'); });\n"},
                lambda r: (r / "tests/app.test.js").write_text('import test from \'node:test\';\ntest(\'fails\', {\n  timeout: 1000,\n  "skip": true,\n}, () => { throw new Error(\'x\'); });\n', encoding="utf-8"),
                False,
            ),
            (
                "node_opt_squote_skip",
                {"tests/app.test.js": "import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n}, () => { throw new Error('x'); });\n"},
                lambda r: (r / "tests/app.test.js").write_text("import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n  'skip': true,\n}, () => { throw new Error('x'); });\n", encoding="utf-8"),
                False,
            ),
            (
                "node_opt_computed_skip",
                {"tests/app.test.js": "import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n}, () => { throw new Error('x'); });\n"},
                lambda r: (r / "tests/app.test.js").write_text('import test from \'node:test\';\ntest(\'fails\', {\n  timeout: 1000,\n  ["skip"]: true,\n}, () => { throw new Error(\'x\'); });\n', encoding="utf-8"),
                False,
            ),
            (
                "node_opt_comment_bare_skip",
                {"tests/app.test.js": "import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n}, () => { throw new Error('x'); });\n"},
                lambda r: (r / "tests/app.test.js").write_text("import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n  skip /* pending */: true,\n}, () => { throw new Error('x'); });\n", encoding="utf-8"),
                False,
            ),
            (
                "node_opt_comment_quoted_skip",
                {"tests/app.test.js": "import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n}, () => { throw new Error('x'); });\n"},
                lambda r: (r / "tests/app.test.js").write_text('import test from \'node:test\';\ntest(\'fails\', {\n  timeout: 1000,\n  "skip" /* pending */: true,\n}, () => { throw new Error(\'x\'); });\n', encoding="utf-8"),
                False,
            ),
            (
                "node_opt_comment_computed_skip",
                {"tests/app.test.js": "import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n}, () => { throw new Error('x'); });\n"},
                lambda r: (r / "tests/app.test.js").write_text('import test from \'node:test\';\ntest(\'fails\', {\n  timeout: 1000,\n  [ /* pending */ "skip" ]: true,\n}, () => { throw new Error(\'x\'); });\n', encoding="utf-8"),
                False,
            ),
            *(
                (
                    f"node_opt_line_comment_term_{t_name}",
                    {"tests/app.test.js": "import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n}, () => { throw new Error('x'); });\n"},
                    (lambda term: lambda r: (r / "tests/app.test.js").write_bytes(
                        f"import test from 'node:test';\ntest('fails', {{\n  timeout: 1000,\n  skip // pending{term}: true,\n}}, () => {{ throw new Error('x'); }});\n".encode("utf-8")
                    ))(t_val),
                    False,
                )
                for t_name, t_val in (("lf", "\n"), ("crlf", "\r\n"), ("cr", "\r"), ("ls", "\u2028"), ("ps", "\u2029"))
            ),
            (
                "node_opt_line_comment_nel_inside_comment",
                {"tests/app.test.js": "import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n}, () => { throw new Error('x'); });\n"},
                lambda r: (r / "tests/app.test.js").write_bytes(
                    "import test from 'node:test';\ntest('fails', {\n  timeout: 1000,\n  skip // part\u0085two\n    : true,\n}, () => { throw new Error('x'); });\n".encode("utf-8")
                ),
                False,
            ),
            (
                "node_regex_literal_star_slash_control",
                {"tests/app.test.js": "import test from 'node:test';\nimport assert from 'node:assert/strict';\ntest('ok', () => { assert.equal(1, 1); });\n"},
                lambda r: (r / "tests/app.test.js").write_text("import test from 'node:test';\nimport assert from 'node:assert/strict';\ntest('ok', () => { assert.equal(1, 1); });\ntest('matches', () => { assert.match('foo123', /^foo.*/); });\n", encoding="utf-8"),
                True,
            ),
            (
                "node_division_unmatched_closer_fails_closed",
                {"tests/app.test.js": "import test from 'node:test';\ntest('ok', () => {});\n"},
                lambda r: (r / "tests/app.test.js").write_text("import test from 'node:test';\ntest('ok', () => {});\nconst x = a / b */\n", encoding="utf-8"),
                False,
            ),
            *(
                (
                    f"java_line_comment_{j_name}",
                    {"src/FooTest.java": "class FooTest {\n  @org.junit.jupiter.api.Test\n  void fails() { throw new RuntimeException(); }\n}\n"},
                    (lambda brk: lambda r: (r / "src/FooTest.java").write_bytes(
                        f"class FooTest {{\n  @org.junit.jupiter.api // note{brk}.Disabled\n  @org.junit.jupiter.api.Test\n  void fails() {{ throw new RuntimeException(); }}\n}}\n".encode("utf-8")
                    ))(j_brk),
                    False,
                )
                for j_name, j_brk in (
                    ("escaped_lf", r"\u000a"),
                    ("escaped_cr", r"\u000d"),
                    ("escaped_multi_u_upper_lf", r"\uuuu000A"),
                    ("escaped_slash2_lf", r"\u005c\\u000a"),
                    ("escaped_slash2_multi_u_cr", r"\u005c\\uu000d"),
                    ("escaped_slash4_lf", r"\u005c\\\\u000a"),
                    ("physical_lf", "\n"),
                    ("physical_cr", "\r"),
                )
            ),
            (
                "java_benign_unicode_string_control",
                {"src/FooTest.java": "class FooTest {\n  @org.junit.jupiter.api.Test\n  void ok() {}\n}\n"},
                lambda r: (r / "src/FooTest.java").write_text('class FooTest {\n  @org.junit.jupiter.api.Test\n  void ok() {}\n  @org.junit.jupiter.api.Test\n  void accented() { String s = "\\u00e9"; }\n}\n', encoding="utf-8"),
                True,
            ),
            *(
                (
                    f"csharp_pp_if_after_code_{c_name}",
                    {"src/FooTests.cs": "class FooTests {\n  [Fact]\n  public void Fails() { throw new System.Exception(); }\n}\n"},
                    (lambda brk: lambda r: (r / "src/FooTests.cs").write_bytes(
                        f"class FooTests {{\n  const int Marker = 1; // note{brk}#if false\n  [Fact]\n  public void Fails() {{ throw new System.Exception(); }}\n  #endif\n}}\n".encode("utf-8")
                    ))(c_brk),
                    False,
                )
                for c_name, c_brk in (("lf", "\n"), ("cr", "\r"), ("nel", "\u0085"), ("ls", "\u2028"), ("ps", "\u2029"))
            ),
            (
                "node_helper_object_assign_skip",
                {"tests/app.test.js": "import { describe, test } from 'node:test';\ndescribe('suite', () => {\n  const options = { timeout: 1000 };\n  test('current', options, () => { throw new Error('x'); });\n});\n"},
                lambda r: (r / "tests/app.test.js").write_text("import { describe, test } from 'node:test';\ndescribe('suite', () => {\n  const options = { timeout: 1000 };\n  Object.assign(options, { skip: true });\n  test('current', options, () => { throw new Error('x'); });\n});\n", encoding="utf-8"),
                False,
            ),
            (
                "node_helper_object_freeze_alias_skip",
                {"tests/app.test.js": "import { describe, test as check } from 'node:test';\ndescribe('suite', () => {\n  check(\n    'current',\n    () => { throw new Error('x'); },\n  );\n});\n"},
                lambda r: (r / "tests/app.test.js").write_text("import { describe, test as check } from 'node:test';\ndescribe('suite', () => {\n  check(\n    'current',\n    Object.freeze({ skip: true }),\n    () => { throw new Error('x'); },\n  );\n});\n", encoding="utf-8"),
                False,
            ),
            (
                "node_helper_nested_clone_skip",
                {"tests/app.test.js": "import { describe, test } from 'node:test';\nimport assert from 'node:assert/strict';\ndescribe('suite', () => {\n  const options = { timeout: 1000 };\n  test('current', options, () => { throw new Error('x'); });\n});\n"},
                lambda r: (r / "tests/app.test.js").write_text("import { describe, test } from 'node:test';\nimport assert from 'node:assert/strict';\ndescribe('suite', () => {\n  const options = { timeout: 1000 };\n  assert.ok(Object.assign(options, structuredClone({ skip: 1 })));\n  test('current', options, () => { throw new Error('x'); });\n});\n", encoding="utf-8"),
                False,
            ),
            (
                "node_ambiguous_page_skip_fails_closed",
                {"tests/app.test.js": "import test from 'node:test';\nimport assert from 'node:assert/strict';\nconst page = ({ skip, limit }) => [1, 2, 3, 4].slice(skip, skip + limit);\ntest('ok', () => { assert.equal(1, 1); });\n"},
                lambda r: (r / "tests/app.test.js").write_text("import test from 'node:test';\nimport assert from 'node:assert/strict';\nconst page = ({ skip, limit }) => [1, 2, 3, 4].slice(skip, skip + limit);\ntest('ok', () => { assert.equal(1, 1); });\ntest('paginates', () => { assert.deepEqual(page({ skip: 2, limit: 2 }), [3, 4]); });\n", encoding="utf-8"),
                False,
            ),
            (
                "node_plain_additive_offset_control",
                {"tests/app.test.js": "import test from 'node:test';\nimport assert from 'node:assert/strict';\nconst page = ({ offset, limit }) => [1, 2, 3, 4].slice(offset, offset + limit);\ntest('ok', () => { assert.equal(1, 1); });\n"},
                lambda r: (r / "tests/app.test.js").write_text("import test from 'node:test';\nimport assert from 'node:assert/strict';\nconst page = ({ offset, limit }) => [1, 2, 3, 4].slice(offset, offset + limit);\ntest('ok', () => { assert.equal(1, 1); });\ntest('paginates', () => { assert.deepEqual(page({ offset: 2, limit: 2 }), [3, 4]); });\n", encoding="utf-8"),
                True,
            ),
            (
                "node_nearby_skip_control",
                {"tests/app.test.js": "import test from 'node:test';\ntest.skip('old', () => {});\ntest('ok', () => {});\n"},
                lambda r: (r / "tests/app.test.js").write_text("import test from 'node:test';\ntest.skip('old', () => {});\ntest('ok', () => {});\ntest('new_case', () => {});\n", encoding="utf-8"),
                True,
            ),
            (
                "delete_bare_suffix_outside_tests",
                {"pkg/_test.py": "import unittest\n\nclass T(unittest.TestCase):\n    def test_a(self): pass\n"},
                lambda r: (r / "pkg/_test.py").unlink(),
                False,
            ),
            (
                "replace_bare_spec_outside_tests",
                {"pkg/_spec.rb": "describe 'x' do\n  it('works') { expect(1).to eq(1) }\nend\n"},
                lambda r: (r / "pkg/_spec.rb").write_text("describe 'x' do\n  it('works') { expect(true).to eq(true) }\nend\n", encoding="utf-8"),
                False,
            ),
            (
                "additive_fixture",
                {"tests/fixtures/sample.py": "DATA = [1]\n"},
                lambda r: (r / "tests/fixtures/sample.py").write_text("DATA = [1]\nEXTRA = [2]\n", encoding="utf-8"),
                False,
            ),
            (
                "additive_conftest",
                {"tests/conftest.py": "VALUE = 1\n"},
                lambda r: (r / "tests/conftest.py").write_text("VALUE = 1\nOTHER = 2\n", encoding="utf-8"),
                False,
            ),
        ):
            repo_ad = self.root / f"rw_add_{case_name}"
            _init_repo(repo_ad)
            for rel, body in setup_files.items():
                p = repo_ad / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(body, encoding="utf-8")
            _git(repo_ad, "add", ".")
            _git(repo_ad, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "setup tests")

            class _AdditiveCaseRunner:
                def __init__(self, target: Path, fn) -> None:
                    self.target = target
                    self.fn = fn
                    self.reviewer_calls = 0

                def run(self, argv, *, cwd, timeout_seconds, env=None) -> ExecResult:
                    if argv[0].endswith("codex"):
                        self.fn(self.target)
                        _git(self.target, "add", ".")
                        _git(self.target, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "edit")
                        return ExecResult(0, False, 0.1, b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n', b"")
                    self.reviewer_calls += 1
                    review_md = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
                    nonce = review_md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                    payload = {
                        "schema": "sortie.review.v1", "target": {"kind": "commit", "commit": export.git_head(self.target)}, "verdict": "ACCEPT",
                        "requirements": [{"asked": "x", "status": "met", "where": "tests/test_app.py:1"}],
                        "runs": [{"command": "ok", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                        "findings": [], "prior": [], "examined": ["tests/test_app.py"], "not_examined": [],
                    }
                    body = f"===BEGIN-SORTIE-REVIEW-{nonce}===\n{json.dumps(payload)}\n===END-SORTIE-REVIEW-{nonce}===\n"
                    return ExecResult(0, False, 0.1, (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": body}) + "\n").encode("utf-8"), b"")

            out_ad = self.root / f"rw_add_out_{case_name}"
            r_ad = _AdditiveCaseRunner(repo_ad, edit_fn)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc_ad = cli.main(
                    ["run", str(repo_ad), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-when", "auto", "--out", str(out_ad)],
                    which=which, runner=r_ad, admission=LocalAdmission(stream=io.StringIO()),
                    sandbox_check=lambda seat, **_kw: seat,
                )
            self.assertEqual(rc_ad, 0, case_name)
            rep_ad = json.loads((out_ad / "report.json").read_text(encoding="utf-8"))
            if expect_skip:
                self.assertEqual(r_ad.reviewer_calls, 0, case_name)
                self.assertTrue(rep_ad.get("review_skipped"), case_name)
            else:
                self.assertEqual(r_ad.reviewer_calls, 1, case_name)
                self.assertIn("preexisting_test_or_fixture_edited", rep_ad["review_gate"]["reasons"], case_name)

    def test_real_git_auto_with_verify_repair_cmd_interaction(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        import io
        from sortie_kit import cli
        from sortie_kit.models import ExecResult, LocalAdmission
        from sortie_kit.runner import SubprocessRunner

        real_runner = SubprocessRunner()
        which = lambda name: f"/usr/bin/{name}" if name in ("codex", "claude") else None
        direction = self.root / "s56_dir.md"
        direction.write_text("Fix add(a, b) in app.py.\n", encoding="utf-8")
        verify_cmd = "python3 -c 'import app; assert app.add(2, 3) == 5'"

        def _make_runner(repo: Path, *, c0_passes: bool):
            class _S56Runner:
                def __init__(self) -> None:
                    self.b_calls = 0
                    self.r_calls = 0
                    self.v_calls = 0

                def run(self, argv, *, cwd, timeout_seconds, env=None) -> ExecResult:
                    if argv[0].endswith("codex"):
                        if self.b_calls == 0:
                            body = "def add(a, b):\n    # good c0\n    return a + b\n" if c0_passes else "def add(a, b):\n    # buggy c0\n    return a - b\n"
                        else:
                            body = "def add(a, b):\n    # fixed c1\n    return a + b\n"
                        (repo / "app.py").write_text(body, encoding="utf-8")
                        _git(repo, "add", "app.py")
                        _git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", f"c{self.b_calls}")
                        self.b_calls += 1
                        return ExecResult(0, False, 0.1, b'{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}\n', b"")
                    if argv[0].endswith("claude"):
                        verdict = "CHANGES" if self.r_calls == 0 else "ACCEPT"
                        prior = [] if self.r_calls == 0 else [{"id": "F1", "resolved": True, "reason": "fixed"}]
                        findings = [{"id": "F1", "severity": "major", "location": "app.py:2", "claim": "subtracts", "evidence": "e", "recommendation": "add", "requirement": 1}] if verdict == "CHANGES" else []
                        reqs = [{"asked": "add", "status": "not_met" if verdict == "CHANGES" else "met", "where": "app.py:2"}]
                        self.r_calls += 1
                        review_md = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
                        nonce = review_md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                        payload = {
                            "schema": "sortie.review.v1", "target": {"kind": "commit", "commit": export.git_head(repo)},
                            "verdict": verdict, "requirements": reqs,
                            "runs": [{"command": "ok", "ran": True, "exit_code": 0, "summary": "ok", "why": ""}],
                            "findings": findings, "prior": prior, "examined": ["app.py"], "not_examined": [],
                        }
                        out_txt = f"===BEGIN-SORTIE-REVIEW-{nonce}===\n{json.dumps(payload)}\n===END-SORTIE-REVIEW-{nonce}===\n"
                        return ExecResult(0, False, 0.1, (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": out_txt}) + "\n").encode("utf-8"), b"")
                    self.v_calls += 1
                    return real_runner.run(argv, cwd=cwd, timeout_seconds=timeout_seconds, env=env)
            return _S56Runner()

        # 1. Tiny C0 passes real verify_repair_cmd -> clean policy skip (exit 0, 1 verify call, 0 reviews).
        repo1 = self.root / "s56_skip"
        _init_repo(repo1)
        out1 = self.root / "s56_out_skip"
        runner_skip = _make_runner(repo1, c0_passes=True)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc1 = cli.main(
                ["run", str(repo1), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-when", "auto", "--verify-repair-cmd", verify_cmd, "--out", str(out1)],
                which=which, runner=runner_skip, admission=LocalAdmission(stream=io.StringIO()), sandbox_check=lambda seat, **_kw: seat,
            )
        self.assertEqual(rc1, 0)
        self.assertEqual(runner_skip.v_calls, 1)
        self.assertEqual(runner_skip.r_calls, 0)
        rep1 = json.loads((out1 / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep1["review_skipped"])
        self.assertFalse(rep1["accepted"])

        # 2. Tiny C0 fails real verify_repair_cmd -> triggers review -> repair C1 fixes it -> ACCEPT (C0 baseline reused: 2 verify calls total!).
        repo2 = self.root / "s56_repair"
        _init_repo(repo2)
        out2 = self.root / "s56_out_repair"
        runner_rep = _make_runner(repo2, c0_passes=False)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc2 = cli.main(
                ["run", str(repo2), str(direction), "--builder", "codex:gpt-6.1-sol", "--reviewer", "claude:claude-sonnet-5-5", "--review-when", "auto", "--verify-repair-cmd", verify_cmd, "--out", str(out2)],
                which=which, runner=runner_rep, admission=LocalAdmission(stream=io.StringIO()), sandbox_check=lambda seat, **_kw: seat,
            )
        self.assertEqual(rc2, 0)
        self.assertEqual(runner_rep.v_calls, 2)
        self.assertEqual(runner_rep.r_calls, 2)
        rep2 = json.loads((out2 / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep2["accepted"])
        self.assertEqual(rep2["rounds"][0]["verify_gate"]["outcome"], "baseline_failed")
        self.assertEqual(rep2["rounds"][1]["verify_gate"]["outcome"], "passed")

    def test_real_git_sortie_review_default_base_single_cli_no_builder(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        import io
        from sortie_kit import cli
        from sortie_kit.models import ExecResult, LocalAdmission
        repo = self.root / "rev_cli_repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        (repo / "app.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "base")
        base_sha = export.git_head(repo)
        (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "fix add")
        cand_sha = export.git_head(repo)
        brief = self.root / "rev_brief.md"
        brief.write_text("Make add(a, b) return a + b.\n", encoding="utf-8")
        out_dir = self.root / "rev_out"
        only_claude = lambda name: "/usr/bin/claude" if name == "claude" else None

        class _RevRunner:
            def __init__(self) -> None:
                self.calls = 0

            def run(self, argv, *, cwd, timeout_seconds, env=None) -> ExecResult:
                self.calls += 1
                review_md = (Path(cwd) / "REVIEW.md").read_text(encoding="utf-8")
                nonce = review_md.split("===BEGIN-SORTIE-REVIEW-", 1)[1].split("===", 1)[0]
                payload = {
                    "schema": "sortie.review.v1", "target": {"kind": "commit", "commit": cand_sha},
                    "verdict": "ACCEPT",
                    "requirements": [{"asked": "add returns sum", "status": "met", "where": "app.py:2"}],
                    "runs": [{"command": "python3 -c 'import app; assert app.add(2,3)==5'", "ran": True, "exit_code": 0, "summary": "ok"}],
                    "findings": [], "prior": [], "examined": ["app.py"], "not_examined": [],
                }
                txt = f"===BEGIN-SORTIE-REVIEW-{nonce}===\n{json.dumps(payload)}\n===END-SORTIE-REVIEW-{nonce}===\n"
                return ExecResult(0, False, 0.1, (json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": txt}) + "\n").encode("utf-8"), b"")

        runner = _RevRunner()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = cli.main(
                ["review", str(repo), "--brief", str(brief), "--out", str(out_dir)],
                which=only_claude, runner=runner, admission=LocalAdmission(stream=io.StringIO()),
                sandbox_check=lambda seat, **_kw: seat,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(runner.calls, 1)
        rep = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["accepted"])
        self.assertIsNone(rep["builder"])
        self.assertEqual(rep["base_head"], base_sha)
        self.assertEqual(rep["final_commit"], cand_sha)
        self.assertEqual(rep["initial_commit_source"], "supplied")
        self.assertEqual(export.git_head(repo), cand_sha)
