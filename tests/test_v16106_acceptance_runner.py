"""Regression tests for the acceptance runner itself."""
import io
import sys
from unittest.mock import patch
import unittest

from scripts.run_ui_tests import accepted, capture_unhandled_exceptions


def outcome(action):
    class Example(unittest.TestCase):
        def test_outcome(self):
            action(self)

    suite = unittest.TestSuite([Example('test_outcome')])
    return unittest.TextTestRunner(stream=io.StringIO()).run(suite)


class AcceptanceRunnerTests(unittest.TestCase):
    def test_success_is_accepted(self):
        self.assertTrue(accepted(outcome(lambda case: case.assertEqual(1, 1))))

    def test_empty_suite_is_rejected(self):
        result = unittest.TextTestRunner(stream=io.StringIO()).run(unittest.TestSuite())
        self.assertFalse(accepted(result))

    def test_skipped_suite_is_rejected(self):
        self.assertFalse(accepted(outcome(lambda case: case.skipTest("synthetic skip"))))

    def test_failed_suite_is_rejected(self):
        self.assertFalse(accepted(outcome(lambda case: case.fail("synthetic failure"))))

    def test_expected_failure_is_rejected(self):
        class Example(unittest.TestCase):
            @unittest.expectedFailure
            def runTest(self):
                self.fail("synthetic expected failure")

        result = unittest.TextTestRunner(stream=io.StringIO()).run(unittest.TestSuite([Example()]))
        self.assertFalse(accepted(result))


    def test_callback_exception_is_recorded_even_when_suite_passes(self):
        previous = sys.excepthook
        with patch("scripts.run_ui_tests.traceback.print_exception") as printer:
            with capture_unhandled_exceptions() as errors:
                error = RuntimeError("synthetic Qt callback")
                sys.excepthook(type(error), error, None)
                self.assertEqual(errors, ["synthetic Qt callback"])
            printer.assert_called_once_with(type(error), error, None)
        self.assertIs(sys.excepthook, previous)

    def test_callback_capture_restores_hook_on_failure(self):
        previous = sys.excepthook
        def fail_inside_capture():
            with capture_unhandled_exceptions():
                raise ValueError("synthetic failure")

        with self.assertRaisesRegex(ValueError, "synthetic failure"):
            fail_inside_capture()
        self.assertIs(sys.excepthook, previous)
