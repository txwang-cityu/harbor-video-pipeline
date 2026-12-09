"""Synthetic protocol tests; no models, media, or benchmark files are accessed."""
import json
import os
import tempfile
import unittest
from pathlib import Path

try:
    from harbor_video.vendor.grading import aggregate, export_cases, make_case, validate_result, validate_results
except ImportError:
    from grading import aggregate, export_cases, make_case, validate_result, validate_results


class GradingTests(unittest.TestCase):
    def question(self, kind="coarse", weighted=False):
        points = [{"criterion_id": "point_01", "statement": "Identify the left hole."},
                  {"criterion_id": "point_02", "statement": "Show movement through it."}]
        if weighted:
            points[0]["weight"] = 3
        return {"id": "original-question", "kind": kind, "cut_s": 12,
                "question": "What should happen next?", "reference_answer": "Use the left hole.",
                "rubric" if kind == "coarse" else "criteria": points,
                "evidence_segments": [{"start_s": 3, "end_s": 7,
                                       "description": "The holes are visible.", "source_url": "private"}],
                "accepted_equivalents_and_ignored_details": "A ring or an arrow is acceptable.",
                "functional_equivalence_notes": "Either visible mark can identify the hole.",
                "answer_spec": {"marks": "Circle the hole; arrow through it.", "caption": "optional",
                                "criterion_to_panels": {"point_01": ["internal-panel"]}},
                "source_url": "must never reach judge", "graph": {"private": True},
                "parent_id": "another-question", "target_score": 0.9}

    def case(self, kind="coarse", weighted=False):
        images = {role: f"images/neutral/{role}.png" for role in ("input", "reference", "submitted")}
        return make_case("Repair the basket", self.question(kind, weighted),
                         "Use the left hole. Move through it.", images if kind == "fine" else None)

    def result(self, request, credits=(1, 0.5)):
        result = {"case_id": request["case_id"], "criteria": []}
        for point, credit in zip(request["criteria"], credits):
            row = {"criterion_id": point["criterion_id"], "credit": credit, "reason": "Useful support."}
            if credit and request["kind"] == "coarse":
                row["quotes"] = ["left hole"]
            if credit and request["kind"] == "fine":
                row["visual_support"] = "A circle encloses the left hole and an arrow enters it."
            result["criteria"].append(row)
        return result

    def test_anonymous_semantic_whitelist_and_export(self):
        request, private = self.case()
        other, _ = self.case()
        self.assertNotEqual(request["case_id"], other["case_id"])
        self.assertNotIn("original-question", json.dumps(request))
        self.assertNotIn("point_01", json.dumps(request))
        self.assertEqual(private["criterion_map"][request["criteria"][0]["criterion_id"]], "point_01")
        for field in ("source_url", "graph", "parent_id", "target_score", "cut_s"):
            self.assertNotIn(field, request)
        self.assertNotIn("source_url", request["evidence_segments"][0])
        with tempfile.TemporaryDirectory(dir=os.environ.get("PROTOCOL_TEST_TMPDIR")) as tmp:
            public, secret = Path(tmp) / "public.jsonl", Path(tmp) / "private.jsonl"
            self.assertEqual(export_cases([(request, private)], public, secret)["case_count"], 1)
            self.assertNotIn("original-question", public.read_text())
            self.assertIn("original-question", secret.read_text())
            with self.assertRaises(FileExistsError):
                export_cases([(request, private)], public, secret)

    def test_equal_and_weighted_partial_credit(self):
        request, _ = self.case()
        self.assertEqual(validate_result(request, self.result(request))["score"], 0.75)
        weighted, _ = self.case(weighted=True)
        self.assertEqual(validate_result(weighted, self.result(weighted))["score"], 0.875)
        zero_first = self.result(weighted, (0, 1))
        self.assertEqual(validate_result(weighted, zero_first)["score"], 0.25)

    def test_omitted_duplicate_unknown_and_illegal_credits(self):
        request, _ = self.case()
        mutations = []
        omitted = self.result(request); omitted["criteria"].pop(); mutations.append(omitted)
        duplicate = self.result(request); duplicate["criteria"][1] = duplicate["criteria"][0]; mutations.append(duplicate)
        unknown = self.result(request); unknown["criteria"][0]["criterion_id"] = "unknown"; mutations.append(unknown)
        wrong_case = self.result(request); wrong_case["case_id"] = "wrong"; mutations.append(wrong_case)
        malformed_id = self.result(request); malformed_id["criteria"][0]["criterion_id"] = {}; mutations.append(malformed_id)
        for credit in (0.25, -1, 2, True, "1", float("nan"), 10 ** 1000):
            bad = self.result(request); bad["criteria"][0]["credit"] = credit; mutations.append(bad)
        for bad in mutations:
            with self.subTest(result=bad), self.assertRaises(ValueError):
                validate_result(request, bad)

    def test_coarse_requires_exact_submitted_quotes(self):
        request, _ = self.case()
        for quotes in ([], [""], ["Reference-only answer"]):
            result = self.result(request); result["criteria"][0]["quotes"] = quotes
            with self.assertRaises(ValueError):
                validate_result(request, result)

    def test_fine_requires_images_and_visual_support(self):
        request, _ = self.case("fine")
        self.assertNotIn("answer_spec", request)
        self.assertNotIn("criterion_to_panels", json.dumps(request))
        self.assertNotIn("point_01", json.dumps(request))
        self.assertEqual(validate_result(request, self.result(request))["score"], 0.75)
        result = self.result(request); del result["criteria"][0]["visual_support"]
        with self.assertRaises(ValueError):
            validate_result(request, result)
        for images in (None, {"input": "input.png", "reference": "reference.png"},
                       {role: "/private/image.png" for role in ("input", "reference", "submitted")}):
            with self.assertRaises(ValueError):
                make_case("goal", self.question("fine"), "caption alone", images)

    def test_batch_exact_case_coverage(self):
        first, _ = self.case(); second, _ = self.case()
        valid = [self.result(first), self.result(second)]
        self.assertEqual(len(validate_results([first, second], valid)), 2)
        for results in (valid[:1], valid + valid[:1], valid + [{"case_id": "alien"}]):
            with self.assertRaises(ValueError):
                validate_results([first, second], results)

    def test_macro_averaging_imbalanced_domains_and_videos(self):
        expected = {"a1": {"domain": "A", "video_id": "a", "kind": "coarse"},
                    "a2": {"domain": "A", "video_id": "a", "kind": "fine"},
                    "a3": {"domain": "A", "video_id": "b", "kind": "coarse"},
                    "b1": {"domain": "B", "video_id": "c", "kind": "fine"}}
        rows = [{"question_id": q, "status": "graded", "score": score}
                for q, score in (("a1", 1), ("a2", 1), ("a3", 0), ("b1", 0))]
        report = aggregate(rows, expected)
        self.assertAlmostEqual(report["equal_domain_mean"], 0.25)
        self.assertAlmostEqual(report["equal_video_mean"], 1 / 3)
        self.assertEqual(report["pooled_question_mean"], 0.5)
        self.assertEqual(report["by_kind"]["fine"]["equal_domain_mean"], 0.5)
        self.assertTrue(report["complete"])

    def test_equal_video_counts_make_domain_and_video_means_equal(self):
        expected = {}
        rows = []
        for domain, score in (("A", 1), ("B", 0)):
            for video in range(5):
                for question in range(video + 1):
                    qid = f"{domain}-{video}-{question}"
                    expected[qid] = {"domain": domain, "video_id": str(video), "kind": "coarse"}
                    rows.append({"question_id": qid, "status": "graded", "score": score})
        report = aggregate(rows, expected)
        self.assertEqual(report["equal_domain_mean"], report["equal_video_mean"])
        self.assertEqual(report["equal_domain_mean"], 0.5)
        self.assertTrue(report["primary_complete"])

    def test_missingness_is_null_but_explicit_failure_is_zero(self):
        expected = {qid: {"domain": "A", "video_id": qid, "kind": "fine"}
                    for qid in ("ok", "failed", "waiting", "infra", "absent")}
        rows = [{"question_id": "ok", "status": "graded", "score": 1},
                {"question_id": "failed", "status": "task_failure", "score": 0},
                {"question_id": "waiting", "status": "pending", "score": None, "answer_present": True},
                {"question_id": "infra", "status": "infrastructure_error", "score": None, "attempted": False}]
        report = aggregate(rows, expected)
        self.assertEqual(report["pooled_question_mean"], 0.5)
        self.assertEqual(report["answer_coverage"], 0.4)
        self.assertEqual(report["grading_coverage"], 0.2)
        self.assertEqual(report["resolved_coverage"], 0.4)
        self.assertEqual(report["missing_question_count"], 1)
        self.assertEqual(report["pending_question_count"], 1)
        self.assertEqual(report["infrastructure_error_count"], 1)
        self.assertFalse(report["complete"])
        self.assertIsNone(next(video["mean"] for video in report["videos"] if video["video_id"] == "absent"))
        empty = aggregate([], expected)
        self.assertIsNone(empty["equal_domain_mean"])
        for bad in ([{"question_id": "ok", "status": "pending", "score": 0}],
                    [{"question_id": "ok", "status": "task_failure", "score": 1}], rows + rows[:1]):
            with self.assertRaises(ValueError):
                aggregate(bad, expected)


if __name__ == "__main__":
    unittest.main()
