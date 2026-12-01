"""Architectural and speed guardrail harness for sortie-kit v2.

Run locally and in CI:
    python3 tests/check_harness.py
    python3 tests/check_harness.py --skip-unit-run   # for docs-only edits
"""
from __future__ import annotations

import ast
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src" / "sortie_kit"
UNIT_DIR = ROOT / "tests" / "unit"

MAX_FILE_LINES = 500
MAX_TOTAL_SRC_LINES = 3500
UNIT_TIMEOUT_SECONDS = 15.0

VERSIONED_FILE_RE = re.compile(r".*[-_.]v[0-9]+(?:\..+)?\Z", re.IGNORECASE)
SCHEMA_V_CONST_RE = re.compile(r"\b[A-Z0-9_]*SCHEMA_V[0-9]+\b")
SCHEMA_LITERAL_RE = re.compile(r"""["'](sortie\.[a-z0-9_-]+)\.v([0-9]+)["']""")
DASH_CHARS = ("\u2014", "\u2013")

FORBIDDEN_CALLS = {
    ("time", "sleep"),
    ("subprocess", "Popen"),
    ("subprocess", "run"),
    ("subprocess", "call"),
    ("subprocess", "check_call"),
    ("subprocess", "check_output"),
    ("os", "system"),
}


def check_file_line_caps(src_dir: Path, *, max_lines: int = MAX_FILE_LINES) -> list[str]:
    errors: list[str] = []
    if not src_dir.is_dir():
        return [f"source directory missing: {src_dir}"]
    for path in sorted(src_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        lines = len(path.read_text(encoding="utf-8").splitlines())
        if lines > max_lines:
            errors.append(f"{path.name}: {lines} lines exceeds cap of {max_lines}")
    return errors


def check_total_src_lines(src_dir: Path, *, max_total: int = MAX_TOTAL_SRC_LINES) -> list[str]:
    if not src_dir.is_dir():
        return [f"source directory missing: {src_dir}"]
    total = 0
    for path in sorted(src_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        total += len(path.read_text(encoding="utf-8").splitlines())
    if total > max_total:
        return [f"total src/sortie_kit/*.py is {total} lines, exceeds cap of {max_total}"]
    return []


def check_single_schema(src_dir: Path) -> list[str]:
    errors: list[str] = []
    if not src_dir.is_dir():
        return [f"source directory missing: {src_dir}"]
    data_dir = src_dir / "data"
    literal_versions: dict[str, set[str]] = {}
    if data_dir.is_dir():
        for path in sorted(data_dir.rglob("*.json")):
            if VERSIONED_FILE_RE.match(path.name):
                errors.append(f"versioned data schema file forbidden pre-1.0: {path.name}")
            text = path.read_text(encoding="utf-8")
            for kind, ver in SCHEMA_LITERAL_RE.findall(text):
                literal_versions.setdefault(kind, set()).add(ver)
        for path in sorted(data_dir.rglob("*.md")):
            text = path.read_text(encoding="utf-8")
            for kind, ver in SCHEMA_LITERAL_RE.findall(text):
                literal_versions.setdefault(kind, set()).add(ver)
    found_consts: set[str] = set()
    for path in sorted(src_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for match in SCHEMA_V_CONST_RE.findall(text):
            found_consts.add(match)
        for kind, ver in SCHEMA_LITERAL_RE.findall(text):
            literal_versions.setdefault(kind, set()).add(ver)
    if found_consts:
        errors.append(f"versioned schema constant(s) forbidden pre-1.0: {sorted(found_consts)}")
    for kind, vers in sorted(literal_versions.items()):
        if len(vers) > 1:
            errors.append(f"multiple schema versions for {kind}: {sorted(vers)}")
    return errors


def check_unit_purity_ast(unit_dir: Path) -> list[str]:
    errors: list[str] = []
    if not unit_dir.is_dir():
        return [f"unit test directory missing: {unit_dir}"]
    for path in sorted(unit_dir.rglob("test_*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases: dict[str, str] = {}
        direct_bad: dict[str, tuple[str, str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for item in node.names:
                    aliases[item.asname or item.name] = item.name
            elif isinstance(node, ast.ImportFrom) and node.module:
                for item in node.names:
                    pair = (node.module, item.name)
                    if pair in FORBIDDEN_CALLS:
                        direct_bad[item.asname or item.name] = pair
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                mod = aliases.get(fn.value.id, fn.value.id)
                if (mod, fn.attr) in FORBIDDEN_CALLS:
                    errors.append(f"{path.name}:{node.lineno}: forbidden unit call {mod}.{fn.attr}()")
            elif isinstance(fn, ast.Name) and fn.id in direct_bad:
                mod, attr = direct_bad[fn.id]
                errors.append(f"{path.name}:{node.lineno}: forbidden unit call {mod}.{attr}()")
    return errors


def check_no_em_dashes(root: Path) -> list[str]:
    errors: list[str] = []
    targets: list[Path] = []
    for name in ("AGENTS.md", "README.md", "SECURITY.md", "pyproject.toml"):
        p = root / name
        if p.is_file():
            targets.append(p)
    for folder in ("src", "tests", "docs", ".github"):
        d = root / folder
        if d.is_dir():
            for p in sorted(d.rglob("*")):
                if p.is_file() and "__pycache__" not in p.parts and p.suffix in (".py", ".md", ".json", ".txt", ".yml", ".yaml", ".toml"):
                    targets.append(p)
    for path in targets:
        text = path.read_text(encoding="utf-8", errors="replace")
        for idx, line in enumerate(text.splitlines(), 1):
            if any(ch in line for ch in DASH_CHARS):
                rel = path.relative_to(root)
                errors.append(f"{rel}:{idx}: contains forbidden em/en dash")
    return errors


def check_no_receipt_bloat(root: Path) -> list[str]:
    receipts_dir = root / "docs" / "receipts"
    if receipts_dir.is_dir():
        files = [p for p in receipts_dir.rglob("*") if p.is_file()]
        if files:
            return [f"docs/receipts/ contains {len(files)} committed files; keep transient receipts out of docs/"]
    return []


def check_unit_budget(root: Path, *, timeout_seconds: float = UNIT_TIMEOUT_SECONDS) -> list[str]:
    runner = root / "tests" / "run_suites.py"
    if not runner.is_file():
        return [f"test runner missing: {runner}"]
    t0 = time.monotonic()
    try:
        res = subprocess.run(
            [sys.executable, str(runner), "--quiet"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return [f"unit test suite exceeded hard wall-clock budget of {timeout_seconds:.1f}s"]
    elapsed = time.monotonic() - t0
    if res.returncode != 0:
        tail = (res.stdout + "\n" + res.stderr).strip().splitlines()[-15:]
        return [f"unit test suite failed (rc={res.returncode}, {elapsed:.2f}s):\n" + "\n".join(tail)]
    if elapsed > timeout_seconds:
        return [f"unit test suite took {elapsed:.2f}s, exceeds budget of {timeout_seconds:.1f}s"]
    return []


def run_all(root: Path = ROOT, *, skip_unit_run: bool = False) -> tuple[list[str], dict[str, int]]:
    src_dir = root / "src" / "sortie_kit"
    unit_dir = root / "tests" / "unit"
    errors: list[str] = []
    errors.extend(check_file_line_caps(src_dir))
    errors.extend(check_total_src_lines(src_dir))
    errors.extend(check_single_schema(src_dir))
    errors.extend(check_unit_purity_ast(unit_dir))
    errors.extend(check_no_em_dashes(root))
    errors.extend(check_no_receipt_bloat(root))
    if not skip_unit_run:
        errors.extend(check_unit_budget(root))
    src_files = [p for p in src_dir.rglob("*.py") if "__pycache__" not in p.parts] if src_dir.is_dir() else []
    total_lines = sum(len(p.read_text(encoding="utf-8").splitlines()) for p in src_files)
    max_file = max((len(p.read_text(encoding="utf-8").splitlines()) for p in src_files), default=0)
    stats = {"src_files": len(src_files), "src_lines": total_lines, "max_file_lines": max_file}
    return errors, stats


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    skip_unit = "--skip-unit-run" in args
    unknown = [a for a in args if a != "--skip-unit-run"]
    if unknown:
        print(__doc__, file=sys.stderr)
        return 2
    errors, stats = run_all(ROOT, skip_unit_run=skip_unit)
    print(
        f"Harness stats: {stats['src_files']} src files, {stats['src_lines']}/{MAX_TOTAL_SRC_LINES} lines, "
        f"largest file {stats['max_file_lines']}/{MAX_FILE_LINES} lines"
    )
    if errors:
        print("HARNESS CHECK FAILED:", file=sys.stderr)
        for err in errors:
            print("  - " + err, file=sys.stderr)
        return 1
    print("HARNESS CHECK PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
