"""No providers: exercise strict media, gate, immutable commits and blind grades."""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from harbor_video.dataset import compile_dataset
from harbor_video.fixtures import create_fixture
from harbor_video.vendor import controller as c, gating, natural
from harbor_video.vendor.media_primitives import ffmpeg


class DatasetProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            ffmpeg()
        except RuntimeError as exc:
            raise unittest.SkipTest(str(exc))
        cls.temporary = tempfile.TemporaryDirectory(prefix="harbor-protocol-tests-")
        cls.root = Path(cls.temporary.name)
        cls.dataset = create_fixture(cls.root / "dataset")

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(dir=self.root, prefix="test-"))

    def make_job(self, mode="single"):
        result = compile_dataset(self.dataset, self.work / "plan", mode=mode)
        plan = Path(result["plan"])
        if mode == "single":
            c.create_job(plan, "synthetic_01", self.work / "job", "fixture", "generic",
                         "synthetic-no-model", "none", "fixture-v1")
        else:
            c.create_chain_job(plan, "synthetic", self.work / "job", "fixture", "generic",
                               "synthetic-no-model", "none", "fixture-v1")
        return plan, self.work / "job"

    def answer(self, job, request):
        state, _ = c.current(job)
        sid = state.get("runtime_id") or "synthetic-session-01"
        event = job / "private" / (request["turn_id"] + "-events.jsonl")
        event.write_text(json.dumps({"session_id": sid}) + "\n")
        c.bind_runtime(job, event, "generic")
        destination = job / "public/workspace/outbox" / request["turn_id"]
        destination.mkdir(parents=True, exist_ok=True)
        images = []
        if request["kind"] == "fine":
            shutil.copyfile(self.dataset / "assets/input.png", destination / "guidance.png")
            images = ["guidance.png"]
        answer = destination / "answer.json"
        c.put(answer, {"question_id": request["question_id"],
                       "text": "Place the tool on the left.", "images": images})
        c.submit(job, request["turn_id"], answer)
        # A replay cannot replace the original answer and safely completes.
        c.submit(job, request["turn_id"], answer)
        return answer

    def checker(self, payload):
        return {"judgments": [{"operation_id": row["operation_id"],
                               "present": row["operation_id"] == "operation_001",
                               "support_quote": "Place the tool" if row["operation_id"] == "operation_001" else "",
                               "reason": "Synthetic routing fixture."}
                              for row in payload["operations"]]}

    def test_single_pipeline_media_gating_grading_report(self):
        plan, job = self.make_job()
        self.assertTrue(c.read(plan)["synthetic_fixture"])
        calls = []
        def checker(payload):
            calls.append(payload)
            self.assertEqual(set(payload), {"answer_text", "operations"})
            return self.checker(payload)
        released = []
        while True:
            route = gating.route(job, checker)
            self.assertFalse(route.get("pending"), route)
            if route.get("complete"):
                break
            if route.get("skipped"):
                continue
            request = c.next_turn(job)
            released.append(request)
            rendered = natural.render(request, job / "public/observations", self.work / "attachments",
                                      self.work / "workspace")
            self.assertNotIn(request["question_id"], rendered["prompt"])
            self.assertNotIn("reference_answer", rendered["prompt"])
            self.answer(job, request)
        self.assertEqual(len(released), 3)
        self.assertEqual(len(calls), 1)
        self.assertEqual(released[-1]["observation"]["interval_s"], [2, 4])
        omitted = c.read(job / "private/commits/q_0003/record.json")
        self.assertFalse(omitted["asked"])
        self.assertFalse(omitted["attempted"])
        self.assertEqual(omitted["score"], 0)
        self.assertFalse((job / "public/observations/turns/q_0003").exists())
        exchange = self.work / "grading"
        c.export_grading(job, exchange)
        cases = [json.loads(line) for line in (exchange / "judge/cases.jsonl").read_text().splitlines()]
        results = []
        for case in cases:
            criteria = []
            for point in case["criteria"]:
                row = {"criterion_id": point["criterion_id"], "credit": 1, "reason": "Synthetic structural test."}
                if case["kind"] == "coarse":
                    row["quotes"] = ["Place the tool"]
                else:
                    row["visual_support"] = "Synthetic fixture image is present; this is not an evaluation."
                criteria.append(row)
            results.append({"case_id": case["case_id"], "criteria": criteria})
        result_path = exchange / "results.jsonl"
        result_path.write_text("".join(json.dumps(row) + "\n" for row in results))
        c.import_grading(exchange, result_path)
        report = c.report(plan, [job])
        # All five videos are planned, so a one-video run remains provisional.
        self.assertFalse(report["metrics"]["primary_complete"])
        self.assertEqual(report["metrics"]["resolved_question_count"], 4)
        self.assertEqual(report["metrics"]["equal_domain_mean"], .75)
        self.assertEqual(report["metrics"]["missing_question_count"], 16)

    def test_chain_same_sid_and_previous_video_tail(self):
        plan, job = self.make_job("domain_chain")
        count = 0
        while True:
            route = gating.route(job, self.checker)
            self.assertFalse(route.get("pending"), route)
            if route.get("complete"):
                break
            if route.get("skipped"):
                continue
            request = c.next_turn(job)
            sequence = request["task_sequence"]
            if sequence["new_task"] and sequence["position"] > 1:
                self.assertEqual(request["previous_task_completion"]["observation"]["interval_s"], [4, 5])
            self.answer(job, request)
            count += 1
        self.assertEqual(count, 15)
        state, _ = c.current(job)
        self.assertEqual(state["position"], 20)
        self.assertEqual(state["runtime_id"], "synthetic-session-01")
        self.assertEqual(len(c.read(plan)["chain_orders"]["synthetic"]), 5)

    def test_checker_uncertainty_remains_pending(self):
        _, job = self.make_job()
        self.answer(job, c.next_turn(job))
        route = gating.route(job, lambda payload: {"judgments": []})
        self.assertTrue(route["pending"])
        self.assertEqual(c.current(job)[0]["position"], 1)
        self.assertFalse((job / "private/commits/q_0002/record.json").exists())
        self.assertFalse((job / "public/observations/turns/q_0002").exists())

    def test_changed_session_is_rejected(self):
        _, job = self.make_job()
        self.answer(job, c.next_turn(job))
        gating.route(job, self.checker)
        c.next_turn(job)
        events = job / "private/wrong-session.jsonl"
        events.write_text(json.dumps({"session_id": "different-session"}) + "\n")
        with self.assertRaisesRegex(ValueError, "different conversation"):
            c.bind_runtime(job, events, "generic")

    def test_fixture_marker_is_bound_to_manifest(self):
        dataset = self.work / "copied-dataset"
        shutil.copytree(self.dataset, dataset)
        manifest = c.read(dataset / "manifest.json")
        manifest["extra_description"] = "Changed release"
        c.put(dataset / "manifest.json", manifest)
        result = compile_dataset(dataset, self.work / "compiled")
        self.assertFalse(c.read(result["plan"])["synthetic_fixture"])

    def test_compiler_rejects_missing_selected_asset(self):
        dataset = self.work / "copied-dataset"
        shutil.copytree(self.dataset, dataset)
        (dataset / "assets/reference.png").unlink()
        with self.assertRaisesRegex(ValueError, "selected dataset media is unavailable"):
            compile_dataset(dataset, self.work / "compiled")

    def test_infrastructure_remains_null(self):
        from harbor_video.vendor.grading import aggregate
        report = aggregate([{"question_id": "q", "status": "infrastructure_error", "score": None}],
                           {"q": {"domain": "d", "video_id": "v", "kind": "coarse"}})
        self.assertIsNone(report["equal_domain_mean"])
        self.assertEqual(report["resolved_question_count"], 0)

    def test_equal_cutoff_preserves_annotation_order(self):
        original = c.read(self.dataset / "annotations/synthetic/synthetic_01.json")
        original["items"][1]["cut_s"] = original["items"][0]["cut_s"]
        result = c.validate_document(original)
        self.assertEqual([q["id"] for q in original["items"]], [q["id"] for q in result["items"]])


if __name__ == "__main__":
    unittest.main()
