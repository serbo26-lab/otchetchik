"""Run the Windows UI acceptance suite with deadlock diagnostics.

Qt modal dialogs and layout recursion can otherwise stall an unattended runner.
Print the current test name, then dump all thread stacks and fail if a test
suite exceeds the watchdog, rather than publishing an unverified executable.
"""
from __future__ import annotations

import argparse
import faulthandler
import sys
import unittest
from contextlib import contextmanager
import traceback


def accepted(result: unittest.TestResult) -> bool:
    """No empty, skipped or expected-failure suite may certify a build."""
    return (result.testsRun > 0 and result.wasSuccessful()
            and not result.skipped and not result.expectedFailures)


@contextmanager
def capture_unhandled_exceptions():
    """Qt slot exceptions otherwise print a traceback but leave unittest green."""
    errors = []
    previous = sys.excepthook

    def record(exc_type, exc, tb):
        errors.append(str(exc))
        traceback.print_exception(exc_type, exc, tb)

    sys.excepthook = record
    try:
        yield errors
    finally:
        sys.excepthook = previous


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pattern", default="test_*.py")
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()
    faulthandler.enable()
    faulthandler.dump_traceback_later(args.timeout, repeat=False, exit=True)
    try:
        suite = unittest.defaultTestLoader.discover("tests", pattern=args.pattern)
        with capture_unhandled_exceptions() as errors:
            result = unittest.TextTestRunner(verbosity=2).run(suite)
        if errors:
            print(f"Unhandled callback exceptions: {len(errors)}", file=sys.stderr)
            return 1
        if not accepted(result):
            print("Acceptance requires nonempty tests without skips or expected failures.", file=sys.stderr)
            return 1
        return 0
    finally:
        faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":
    sys.exit(main())
