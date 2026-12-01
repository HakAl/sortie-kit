"""Two-tier test runner for sortie-kit v2.

    python3 tests/run_suites.py                  fast pure unit tests (tests/unit/)
    python3 tests/run_suites.py --integration    real git & process-group smoke tests (tests/integration/)
    python3 tests/run_suites.py --all            both unit and integration tiers
    python3 tests/run_suites.py test_mask        targeted unit test module/class/method
    python3 tests/run_suites.py --list           list discovered tests without running

Unit mode installs runtime behavioral guards that block real subprocesses and
real time.sleep() calls so accidental slowness fails immediately.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

sys.dont_write_bytecode = True
TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
UNIT_DIR = TESTS / "unit"
INTEGRATION_DIR = TESTS / "integration"
SCRATCH = ROOT / ".scratch" / "suite"


def _setup_paths(extra_dirs: list[Path]) -> None:
    src = str(ROOT / "src")
    paths = [str(d) for d in extra_dirs] + [str(TESTS), src]
    for p in reversed(paths):
        if p not in sys.path:
            sys.path.insert(0, p)
    existing = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p and p != src]
    os.environ["PYTHONPATH"] = os.pathsep.join([src] + existing)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


def _isolate_integration_env() -> None:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    empty = SCRATCH / "empty-gitconfig"
    hooks = SCRATCH / "empty-hooks"
    home = SCRATCH / "empty-home"
    empty.write_bytes(b"")
    hooks.mkdir(exist_ok=True)
    home.mkdir(mode=0o700, exist_ok=True)
    for name in tuple(os.environ):
        if name.startswith("GIT_") or name in (
            "SSH_AUTH_SOCK",
            "SSH_AGENT_PID",
            "SSH_ASKPASS",
            "DISPLAY",
            "XDG_CONFIG_HOME",
        ):
            del os.environ[name]
    os.environ.update(
        HOME=str(home),
        SSH_ASKPASS_REQUIRE="never",
        GIT_CONFIG_GLOBAL=str(empty),
        GIT_CONFIG_SYSTEM=str(empty),
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_COUNT="2",
        GIT_CONFIG_KEY_0="commit.gpgsign",
        GIT_CONFIG_VALUE_0="false",
        GIT_CONFIG_KEY_1="core.hooksPath",
        GIT_CONFIG_VALUE_1=str(hooks),
    )


def _install_unit_runtime_guards() -> tuple[object, object, object, object]:
    """Block real subprocesses and wall-clock sleeps during unit tests."""
    orig_popen_init = subprocess.Popen.__init__
    orig_run = subprocess.run
    orig_system = os.system
    orig_sleep = time.sleep

    def _forbid_popen_init(self, *args, **kwargs):
        raise AssertionError("Unit test attempted to spawn a real subprocess; inject a fake runner or move to tests/integration/")

    def _forbid_subproc(*args, **kwargs):
        raise AssertionError("Unit test attempted to spawn a real subprocess; inject a fake runner or move to tests/integration/")

    def _forbid_sleep(seconds):
        raise AssertionError(f"Unit test attempted real time.sleep({seconds}); inject a fake clock or move to tests/integration/")

    subprocess.Popen.__init__ = _forbid_popen_init  # type: ignore[method-assign]
    subprocess.run = _forbid_subproc  # type: ignore[assignment]
    os.system = _forbid_subproc  # type: ignore[assignment]
    time.sleep = _forbid_sleep  # type: ignore[assignment]
    return orig_popen_init, orig_run, orig_system, orig_sleep


def _restore_runtime_guards(saved: tuple[object, object, object, object]) -> None:
    orig_popen_init, orig_run, orig_system, orig_sleep = saved
    subprocess.Popen.__init__ = orig_popen_init  # type: ignore[method-assign]
    subprocess.run = orig_run  # type: ignore[assignment]
    os.system = orig_system  # type: ignore[assignment]
    time.sleep = orig_sleep  # type: ignore[assignment]


def _flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


def _run_tier(label: str, directory: Path, names: list[str], *, quiet: bool, listing: bool, guard: bool) -> int:
    if not directory.is_dir():
        print(f"[{label}] directory not found: {directory}", file=sys.stderr)
        return 1
    _setup_paths([directory])
    saved = _install_unit_runtime_guards() if guard else None
    try:
        if not guard:
            _isolate_integration_env()
        loader = unittest.TestLoader()
        if names:
            tests = list(_flatten(loader.loadTestsFromNames(names)))
        else:
            tests = list(_flatten(loader.discover(str(directory), pattern="test_*.py", top_level_dir=str(directory))))
        ids = [t.id() for t in tests]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if listing:
            print("\n".join(ids))
        print(f"[{label}] Python {sys.version.split()[0]}: {len(tests)} tests", flush=True)
        if dupes:
            print(f"[{label}] duplicate test IDs:\n  " + "\n  ".join(dupes), file=sys.stderr)
            return 1
        if loader.errors:
            print("\n".join(loader.errors), file=sys.stderr)
            return 1
        if listing:
            return 0 if tests else 1
        if not tests:
            print(f"[{label}] no tests found", file=sys.stderr)
            return 1
        t0 = time.monotonic()
        result = unittest.TextTestRunner(verbosity=1 if quiet else 2).run(unittest.TestSuite(tests))
        elapsed = time.monotonic() - t0
        print(f"[{label}] finished {result.testsRun} tests in {elapsed:.2f}s", flush=True)
        return 0 if result.wasSuccessful() and result.testsRun == len(tests) else 1
    finally:
        if saved is not None:
            _restore_runtime_guards(saved)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    listing = "--list" in args
    quiet = "--quiet" in args
    want_integration = "--integration" in args
    want_all = "--all" in args
    flags = {"--list", "--quiet", "--integration", "--all"}
    names = [a for a in args if a not in flags]
    if any(a.startswith("-") for a in names):
        print(__doc__, file=sys.stderr)
        return 2
    if want_all and names:
        print("Cannot combine --all with explicit test names", file=sys.stderr)
        return 2
    if want_all:
        rc1 = _run_tier("unit", UNIT_DIR, [], quiet=quiet, listing=listing, guard=True)
        rc2 = _run_tier("integration", INTEGRATION_DIR, [], quiet=quiet, listing=listing, guard=False)
        return 0 if (rc1 == 0 and rc2 == 0) else 1
    if want_integration:
        return _run_tier("integration", INTEGRATION_DIR, names, quiet=quiet, listing=listing, guard=False)
    return _run_tier("unit", UNIT_DIR, names, quiet=quiet, listing=listing, guard=True)


if __name__ == "__main__":
    sys.exit(main())
