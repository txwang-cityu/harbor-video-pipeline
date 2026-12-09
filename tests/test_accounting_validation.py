"""Physical request counters must be finite and lossless; no provider calls."""
import json
from pathlib import Path
import tempfile
import unittest

from harbor_video.accounting import append_requests, summarize, mark_unknown, resolve_unknown


class AccountingValidationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "requests.jsonl"

    def test_invalid_token_values_are_rejected_before_any_append(self):
        for value in (True, False, -1, .5, 1.0, float("nan"), float("inf"), float("-inf"), "1"):
            with self.subTest(value=repr(value)):
                with self.assertRaisesRegex(ValueError, "Invalid input_tokens"):
                    append_requests(self.path, [{"physical_request_id": "request", "input_tokens": value}], "sut", "turn")
                self.assertFalse(self.path.exists())

    def test_cost_allows_finite_fractions_only(self):
        for value in (True, -1, float("nan"), float("inf"), float("-inf"), "1"):
            with self.subTest(value=repr(value)):
                with self.assertRaisesRegex(ValueError, "Invalid cost_usd"):
                    append_requests(self.path, [{"physical_request_id": "request", "cost_usd": value}], "sut", "turn")
        append_requests(self.path, [{"physical_request_id": "request", "cost_usd": .125}], "sut", "turn")
        self.assertEqual(summarize(self.path)["cost_usd"], .125)

    def test_sut_and_auxiliary_requests_are_separate_and_replay_is_idempotent(self):
        sut = {"physical_request_id": "sut-1", "input_tokens": 10, "cache_read_tokens": 4,
               "output_tokens": 3, "reasoning_tokens": 2, "cost_usd": None}
        aux = {"physical_request_id": "checker-1", "input_tokens": 1000, "output_tokens": 100}
        append_requests(self.path, [sut], "sut", "turn")
        append_requests(self.path, [sut], "sut", "turn")
        append_requests(self.path, [aux], "operation_checker", "turn")
        result = summarize(self.path)
        self.assertEqual(result["n_input_tokens"], 10)
        self.assertEqual(result["n_output_tokens"], 3)
        self.assertEqual(result["reasoning_tokens"], 2)
        self.assertEqual(result["physical_requests"], 1)
        self.assertEqual(result["auxiliary_requests"], 1)
        self.assertIsNone(result["cost_usd"])
        self.assertEqual(len(self.path.read_text().splitlines()), 2)
        with self.assertRaisesRegex(ValueError, "Conflicting duplicate"):
            append_requests(self.path, [{**sut, "input_tokens": 11}], "sut", "turn")

    def test_unknown_execution_does_not_invent_a_physical_request(self):
        mark_unknown(self.path, "attempt-1", "sut")
        mark_unknown(self.path, "attempt-1", "sut")
        self.assertFalse(self.path.exists())
        result = summarize(self.path)
        self.assertIsNone(result["physical_requests"])
        self.assertEqual(result["known_physical_requests"], 0)
        self.assertFalse(result["complete"])
        for key in ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd",
                    "cache_write_tokens", "reasoning_tokens"):
            self.assertIsNone(result[key])
        self.assertEqual(result["unresolved_sut_attempts"], [
            {"attempt_id": "attempt-1", "role": "sut", "status": "outcome_unknown"}])
        marker = self.path.parent / "unreported_attempts.json"
        self.assertEqual(len(json.loads(marker.read_text())["attempts"]), 1)

    def test_unknown_to_reported_recovery_is_idempotent(self):
        existing = {"physical_request_id": "prior", "input_tokens": 10, "output_tokens": 2,
                    "cache_read_tokens": 3, "cost_usd": .1}
        recovered = {"physical_request_id": "recovered", "input_tokens": 20, "output_tokens": 5,
                     "cache_read_tokens": 4, "cost_usd": .2}
        append_requests(self.path, [existing], "sut", "turn-1")
        mark_unknown(self.path, "attempt-2", "sut")
        mark_unknown(self.path, "attempt-2", "sut", "usage_unreported")
        pending = summarize(self.path)
        self.assertEqual(pending["known_physical_requests"], 1)
        self.assertEqual(pending["known_totals"]["input_tokens"], 10)
        self.assertIsNone(pending["n_input_tokens"])
        # Simulate a crash between writing validated physical rows and clearing
        # the separate uncertainty marker; replay must not double count.
        append_requests(self.path, [recovered], "sut", "turn-2")
        self.assertIsNone(summarize(self.path)["physical_requests"])
        append_requests(self.path, [recovered], "sut", "turn-2")
        resolve_unknown(self.path, "attempt-2")
        resolve_unknown(self.path, "attempt-2")
        resolved = summarize(self.path)
        self.assertEqual(resolved["unresolved_sut_attempts"], [])
        self.assertEqual(resolved["physical_requests"], 2)
        self.assertEqual(resolved["n_input_tokens"], 30)
        self.assertEqual(resolved["n_output_tokens"], 7)
        self.assertAlmostEqual(resolved["cost_usd"], .3)
        self.assertEqual(len(self.path.read_text().splitlines()), 2)

    def test_auxiliary_unknown_does_not_mask_known_sut_usage(self):
        append_requests(self.path, [{"physical_request_id": "sut", "input_tokens": 7}], "sut", "t")
        mark_unknown(self.path, "checker", "operation_checker")
        mark_unknown(self.path, "grader", "final_grader", "usage_unreported")
        result = summarize(self.path)
        self.assertEqual(result["physical_requests"], 1)
        self.assertEqual(result["n_input_tokens"], 7)
        self.assertEqual(len(result["auxiliary_unknown_attempts"]), 2)
        self.assertIsNone(result["auxiliary_requests"])
        self.assertEqual(result["known_auxiliary_requests"], 0)
        resolve_unknown(self.path, "checker")
        self.assertEqual(len(summarize(self.path)["auxiliary_unknown_attempts"]), 1)

    def test_unknown_attempt_role_cannot_change(self):
        mark_unknown(self.path, "attempt", "sut")
        with self.assertRaisesRegex(ValueError, "cannot change accounting role"):
            mark_unknown(self.path, "attempt", "operation_checker")
        resolve_unknown(self.path, "nonexistent")
        self.assertEqual(len(summarize(self.path)["unresolved_sut_attempts"]), 1)

    def test_known_subtotals_preserve_observed_categories(self):
        append_requests(self.path, [{"physical_request_id": "known", "input_tokens": 5},
                                    {"physical_request_id": "partial", "output_tokens": 2}], "sut", "t")
        result = summarize(self.path)
        self.assertIsNone(result["n_input_tokens"])
        self.assertEqual(result["known_totals"]["input_tokens"], 5)
        self.assertEqual(result["known_totals"]["output_tokens"], 2)
        self.assertIsNone(result["known_totals"]["cost_usd"])

    def test_missing_usage_is_null_and_reasoning_is_inclusive(self):
        self.assertIsNone(summarize(self.path)["n_input_tokens"])
        with self.assertRaisesRegex(ValueError, "Reasoning must be a subset"):
            append_requests(self.path, [{"physical_request_id": "r", "output_tokens": 1, "reasoning_tokens": 2}], "sut", "t")
        append_requests(self.path, [{"physical_request_id": "r", "output_tokens": 2, "reasoning_tokens": 2}], "sut", "t")
        self.assertEqual(summarize(self.path)["n_output_tokens"], 2)
        self.assertIsNone(summarize(self.path)["n_input_tokens"])


if __name__ == "__main__":
    unittest.main()
