"""
run_tests.py — Job Hunt Engine v4 test runner (BUILD-PLAN Step 12).

Discovers every tests/test_*.py, runs each as an isolated subprocess, and
aggregates pass/fail. A test "passes" iff its process exits 0 — the v4
convention (each test file has a main() returning an exit code).

  python run_tests.py                  offline suite — every test except golden
  python run_tests.py --with-golden    also runs test_golden.py (live API, costs credits)
  python run_tests.py -v               stream each test's own output

test_golden.py is excluded by default: it calls the live Anthropic API, so
it needs credits and a key and cannot run in CI. It stays a deliberate,
manual calibration gate. Everything else is offline and deterministic.

Exit code: 0 iff every selected test passed — this is what CI checks.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TESTS_DIR = ROOT / "tests"

# Needs the live Anthropic API — excluded from the default run and from CI.
LIVE_API_TESTS = {"test_golden.py"}


def discover(with_golden: bool) -> list[Path]:
    """All tests/test_*.py, sorted; golden excluded unless asked for."""
    files = sorted(TESTS_DIR.glob("test_*.py"))
    if not with_golden:
        files = [f for f in files if f.name not in LIVE_API_TESTS]
    return files


def run_one(path: Path, verbose: bool) -> tuple[bool, float]:
    """Run one test file as a subprocess. Returns (passed, seconds)."""
    t0 = time.time()
    proc = subprocess.run(
        [sys.executable, str(path)],
        cwd=ROOT,
        capture_output=not verbose,
        text=True,
    )
    elapsed = time.time() - t0
    passed = proc.returncode == 0
    if not passed and not verbose:
        # On failure, surface the captured output so the cause is visible.
        if proc.stdout:
            print(proc.stdout.rstrip())
        if proc.stderr:
            print(proc.stderr.rstrip())
    return passed, elapsed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the Job Hunt Engine v4 test suite.")
    parser.add_argument("--with-golden", action="store_true",
                        help="also run test_golden.py (live API, costs credits)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="stream each test's own output")
    args = parser.parse_args(argv)

    tests = discover(args.with_golden)
    if not tests:
        print("no tests found under tests/.")
        return 1

    print(f"running {len(tests)} test file(s)"
          f"{' (incl. golden — live API)' if args.with_golden else ''}\n")

    results: list[tuple[str, bool, float]] = []
    for path in tests:
        print(f"\u2500\u2500 {path.name} " + "\u2500" * (40 - len(path.name)))
        passed, elapsed = run_one(path, args.verbose)
        results.append((path.name, passed, elapsed))
        print(f"   {'PASS' if passed else 'FAIL'}  ({elapsed:.1f}s)\n")

    passed_n = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    total_time = sum(t for _, _, t in results)

    print("=" * 52)
    print(f"{passed_n}/{total} test files passed   ({total_time:.1f}s total)")
    if passed_n != total:
        print("\nFAILED:")
        for name, ok, _ in results:
            if not ok:
                print(f"  - {name}")
        return 1
    print("ALL TESTS GREEN")
    return 0


if __name__ == "__main__":
    sys.exit(main())
