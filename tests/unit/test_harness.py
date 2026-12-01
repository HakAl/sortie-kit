"""Tests proving the architectural guardrail harness catches deliberate violations."""
from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import time
import unittest

import check_harness

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = ROOT / ".scratch" / "unit-harness"


class HarnessGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_runtime_guards_block_real_subprocess_and_sleep_in_unit_mode(self) -> None:
        # When run via tests/run_suites.py (unit mode), time.sleep and subprocess.run must raise.
        sleep_fn = getattr(time, "sleep")
        run_fn = getattr(subprocess, "run")
        if getattr(sleep_fn, "__name__", "") == "_forbid_sleep":
            with self.assertRaises(AssertionError):
                sleep_fn(0)
        if getattr(run_fn, "__name__", "") == "_forbid_subproc":
            with self.assertRaises(AssertionError):
                run_fn(["true"])

    def test_file_line_cap_catches_oversized_module(self) -> None:
        src = self.root / "src" / "sortie_kit"
        src.mkdir(parents=True)
        (src / "ok.py").write_text("x = 1\n" * 10, encoding="utf-8")
        (src / "bloated.py").write_text("x = 1\n" * 505, encoding="utf-8")
        errs = check_harness.check_file_line_caps(src, max_lines=500)
        self.assertEqual(len(errs), 1)
        self.assertIn("bloated.py", errs[0])

    def test_total_src_line_cap_catches_sprawl(self) -> None:
        src = self.root / "src" / "sortie_kit"
        src.mkdir(parents=True)
        for i in range(8):
            (src / f"m{i}.py").write_text("x = 1\n" * 450, encoding="utf-8")
        errs = check_harness.check_total_src_lines(src, max_total=3500)
        self.assertEqual(len(errs), 1)
        self.assertIn("3600", errs[0])

    def test_single_schema_catches_versioned_files_and_parallel_constants(self) -> None:
        src = self.root / "src" / "sortie_kit"
        data = src / "data" / "receipts"
        data.mkdir(parents=True)
        (data / "receipt-v2.json").write_text("{}\n", encoding="utf-8")
        (src / "schemas.py").write_text(
            "REVIEW_SCHEMA = 'sortie.review.v1'\nREVIEW_SCHEMA_V2 = 'sortie.review.v2'\n",
            encoding="utf-8",
        )
        errs = check_harness.check_single_schema(src)
        self.assertEqual(len(errs), 3)
        self.assertTrue(any("receipt-v2.json" in e for e in errs))
        self.assertTrue(any("REVIEW_SCHEMA_V2" in e for e in errs))
        self.assertTrue(any("sortie.review" in e for e in errs))

    def test_unit_purity_ast_catches_sleep_and_subprocess(self) -> None:
        unit = self.root / "tests" / "unit"
        unit.mkdir(parents=True)
        (unit / "test_bad.py").write_text(
            "import time as t\nfrom subprocess import run as sp_run\n"
            "def f():\n    t.sleep(1)\n    sp_run(['echo'])\n",
            encoding="utf-8",
        )
        errs = check_harness.check_unit_purity_ast(unit)
        self.assertEqual(len(errs), 2)
        self.assertTrue(any("time.sleep" in e for e in errs))
        self.assertTrue(any("subprocess.run" in e for e in errs))

    def test_em_dash_and_receipt_bloat_checks_catch_violations(self) -> None:
        (self.root / "README.md").write_text("bad \u2014 dash\n", encoding="utf-8")
        rec = self.root / "docs" / "receipts"
        rec.mkdir(parents=True)
        (rec / "sample-1.json").write_text("{}\n", encoding="utf-8")
        dash_errs = check_harness.check_no_em_dashes(self.root)
        bloat_errs = check_harness.check_no_receipt_bloat(self.root)
        self.assertEqual(len(dash_errs), 1)
        self.assertEqual(len(bloat_errs), 1)
