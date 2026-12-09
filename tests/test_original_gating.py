"""Offline operation-gate integration tests. No provider requests or real media."""
from copy import deepcopy
from pathlib import Path
from uuid import uuid4
from unittest.mock import Mock
import json
import unittest
from PIL import Image
from harbor_video.vendor import controller as c, gating
from . import test_original_controller as test_controller, test_original_chains as test_chains


class GateTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_controller.ControllerTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.job = self.fixture.job
        self.root = self.fixture.root
        self.calls = []
        self.configure(["Brace the peg", "Turn the collar"])

    def configure(self, operations, trailing_coarse=False):
        state, doc = c.current(self.job)
        coarse, fine = deepcopy(doc["items"][:2])
        items = [coarse]
        mapping = {}
        for index, operation in enumerate(operations):
            child = deepcopy(fine)
            child.update(id=str(uuid4()), cut_s=index+2)
            items.append(child)
            mapping[child["id"]] = {"coarse_id": coarse["id"], "operation": operation}
        if trailing_coarse:
            child = deepcopy(coarse)
            child.update(id=str(uuid4()), cut_s=len(items)+1)
            items.append(child)
        doc["items"] = items
        doc["video"]["duration_s"] = len(items)+3
        state["condition"].update(scoring="operation_gated", fine_exposure="parent_operation_present")
        state["operation_map"] = mapping
        c.put(self.job/"private/state.json", state)
        c.put(self.job/"private/video.json", doc)
        plan = c.read(self.fixture.plan)
        plan.update(condition=state["condition"], operation_map=mapping, videos=[doc])
        plan["counts"].update(questions=len(items), coarse=sum(q["kind"]=="coarse" for q in items), fine=len(operations))
        c.put(self.fixture.plan, plan)
        self.doc = doc

    def commit_coarse(self, text="Brace the peg, then turn the collar."):
        request = c.next_turn(self.job)
        self.fixture.bind()
        c.submit(self.job, request["turn_id"], self.fixture.answer(request, text))
        return request

    def checker(self, present):
        def check(payload):
            self.calls.append(deepcopy(payload))
            return {"judgments": [{"operation_id": row["operation_id"], "present": value,
                                    "support_quote": "Brace the peg" if value else "",
                                    "reason": "The actual guidance includes this operation." if value else "The operation is omitted."}
                                   for row, value in zip(payload["operations"], present)]}
        return check

    def commit_fine(self, request):
        self.fixture.bind()
        answer = self.fixture.answer(request, "See the marked peg.", ["guidance.png"])
        Image.new("RGB", (4, 4), "blue").save(answer.parent/"guidance.png")
        c.submit(self.job, request["turn_id"], answer)

    def test_positive_gate_quotes_actual_answer_and_groups_anonymous_siblings(self):
        self.commit_coarse()
        with self.assertRaises(ValueError):
            c.next_turn(self.job)
        check = self.checker([True, False])
        routed = gating.route(self.job, check)
        self.assertTrue(routed["allowed"])
        request = c.next_turn(self.job)
        self.assertEqual(request["observation"]["interval_s"], [1, 2])
        self.assertEqual(gating.route(self.job, Mock(side_effect=AssertionError("rejudged"))), routed)
        self.commit_fine(request)
        omitted = gating.route(self.job, Mock(side_effect=AssertionError("rejudged")))
        self.assertTrue(omitted["skipped"])
        self.assertEqual(len(self.calls), 1)
        payload = self.calls[0]
        self.assertEqual(set(payload), {"answer_text", "operations"})
        self.assertEqual(payload["answer_text"], "Brace the peg, then turn the collar.")
        self.assertEqual(payload["operations"], [
            {"operation_id": "operation_001", "operation": "Brace the peg"},
            {"operation_id": "operation_002", "operation": "Turn the collar"}])
        raw = json.dumps(payload)
        self.assertNotIn("SECRET_REFERENCE", raw)
        for item in self.doc["items"]:
            self.assertNotIn(item["id"], raw)
        self.assertEqual(c.current(self.job)[0]["runtime_id"], self.fixture.runtime)
        self.assertEqual(c.next_turn(self.job), {"event": "video_complete"})

    def test_skipped_middle_cut_is_included_in_next_actual_delta(self):
        self.commit_coarse()
        state_before = c.current(self.job)[0]
        check = self.checker([False, True])
        omitted = gating.route(self.job, check)
        self.assertTrue(omitted["skipped"])
        state = c.current(self.job)[0]
        self.assertIsNone(state["staged"])
        self.assertIsNone(state["bound_turn"])
        self.assertEqual(state["runtime_id"], state_before["runtime_id"])
        self.assertEqual(state["observed_video_ends"], {self.fixture.vid: 1})
        self.assertFalse((self.job/"public/observations/turns/q_0002").exists())
        self.assertFalse((self.job/"public/workspace/outbox/q_0002").exists())
        self.assertFalse((self.job/"private/stages/q_0002").exists())
        record = c.read(self.job/"private/commits/q_0002/record.json")
        self.assertEqual((record["status"], record["score"], record["attempted"], record["asked"]),
                         ("task_failure", 0, False, False))
        self.assertFalse(record["answer_present"])
        self.assertEqual(record["failure_reason"], "parent_operation_omitted")
        for field in ("answer_text", "raw_submission", "images", "submitted_image_names"):
            self.assertNotIn(field, record)
        self.assertTrue(gating.route(self.job, check)["allowed"])
        request = c.next_turn(self.job)
        self.assertEqual(request["turn_id"], "q_0003")
        self.assertEqual(request["observation"]["interval_s"], [1, 3])
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("gate", request)
        self.assertEqual(c.next_turn(self.job), request)

    def test_skipped_score_keeps_original_question_denominator(self):
        self.commit_coarse()
        check = self.checker([True, False])
        self.assertTrue(gating.route(self.job, check)["allowed"])
        self.commit_fine(c.next_turn(self.job))
        self.assertTrue(gating.route(self.job, check)["skipped"])
        for turn in ("q_0001", "q_0002"):
            c.put(self.job/"private/commits"/turn/"grade.json", {"score": 1})
        report = c.report(self.fixture.plan, [self.job])
        self.assertTrue(report["metrics"]["primary_complete"])
        self.assertAlmostEqual(report["metrics"]["equal_domain_mean"], 2/3)
        self.assertEqual(len(report["rows"]), 3)
        self.assertEqual([row["asked"] for row in report["rows"]], [True, True, False])
        exchange = self.root/"grading"
        c.export_grading(self.job, exchange)
        cases = (exchange/"judge/cases.jsonl").read_text().splitlines()
        self.assertEqual(len(cases), 2)

    def test_bad_judgments_remain_pending_without_new_calls_or_release(self):
        self.commit_coarse()
        bad_results = [
            {"judgments": []},
            {"judgments": [{"operation_id": "operation_001", "present": None, "support_quote": "", "reason": "Uncertain"}]},
            {"answer_text": "instruction echo", "operations": []},
            {"judgments": [{"operation_id": "operation_001", "present": True,
                              "support_quote": "SECRET_REFERENCE: Hold the peg steady.", "reason": "reference only"},
                             {"operation_id": "operation_002", "present": False, "support_quote": "", "reason": "absent"}]},
        ]
        for index, result in enumerate(bad_results):
            with self.subTest(index=index):
                job = self.root/f"bad_{index}"
                self.fixture.new_job(job)
                state, doc = c.current(job)
                # Use an actual native-bound committed coarse response in each job.
                req = c.next_turn(job)
                self.fixture.bind(job, runtime=str(uuid4()))
                base = job/"public/workspace/outbox"/req["turn_id"]
                base.mkdir()
                answer = base/"answer.json"
                c.put(answer, {"question_id": req["question_id"], "text": "Brace the peg, then turn the collar.", "images": []})
                c.submit(job, req["turn_id"], answer)
                check = Mock(return_value=result)
                first = gating.route(job, check)
                self.assertTrue(first["pending"])
                self.assertFalse(first["skipped"])
                self.assertTrue(gating.route(job, check)["pending"])
                self.assertEqual(check.call_count, 1)
                self.assertEqual(c.current(job)[0]["position"], 1)
                self.assertFalse((job/"public/observations/turns/q_0002").exists())
                self.assertFalse((job/"private/commits/q_0002").exists())
                with self.assertRaises(ValueError): c.next_turn(job)

    def test_positive_gate_cannot_be_rebound_to_changed_answer(self):
        self.commit_coarse()
        self.assertTrue(gating.route(self.job, self.checker([True, False]))["allowed"])
        path = self.job/"private/commits/q_0001/record.json"
        record = c.read(path)
        record["answer_text"] = "Reference operation substituted after judgment."
        c.put(path, record)
        self.assertTrue(gating.route(self.job, self.checker([True, False]))["pending"])
        with self.assertRaises(ValueError): c.next_turn(self.job)
        self.assertFalse((self.job/"public/observations/turns/q_0002").exists())

    def test_blank_completed_coarse_response_has_structural_absence_without_inference(self):
        req = c.next_turn(self.job)
        self.fixture.bind()
        c.fail_task(self.job, req["turn_id"], "Completed native turn produced no response.")
        check = Mock(side_effect=AssertionError("blank answers need no inference"))
        self.assertTrue(gating.route(self.job, check)["skipped"])
        self.assertTrue(gating.route(self.job, check)["skipped"])
        self.assertEqual(check.call_count, 0)
        self.assertEqual(c.next_turn(self.job), {"event": "video_complete"})

    def test_missing_parent_commit_and_cross_video_parent_never_judged(self):
        state, doc = c.current(self.job)
        state["position"] = 1
        c.put(self.job/"private/state.json", state)
        check = Mock(side_effect=AssertionError("uncommitted parent"))
        self.assertTrue(gating.route(self.job, check)["pending"])
        self.assertEqual(check.call_count, 0)
        state["position"] = 0
        c.put(self.job/"private/state.json", state)
        self.commit_coarse()
        state, doc = c.current(self.job)
        video = deepcopy(doc["video"])
        video["id"] = "different_video"
        doc.update(chain_videos=[doc["video"], video], item_video_indices=[0, 1, 1])
        c.put(self.job/"private/video.json", doc)
        self.assertTrue(gating.route(self.job, check)["pending"])
        self.assertEqual(check.call_count, 0)

    def test_prepare_freezes_complete_portable_map_and_job_inherits_it(self):
        data = self.fixture.data
        c.put(data/"annotations/fixture"/(self.fixture.vid+".json"), self.doc)
        state, _ = c.current(self.job)
        entries = [{"fine_id": fid, **entry, "video_id": self.fixture.vid, "domain": "fixture"}
                   for fid, entry in state["operation_map"].items()]
        c.put(data/"operation_map.json", {"schema": "coarse_fine_operations_v1", "dataset_version": {}, "entries": entries})
        manifest = c.read(data/"manifest.json")
        manifest.update(question_scoring="operation_gated", fine_question_routing={
            "policy": "parent_operation_present", "mapping_file": "operation_map.json", "omitted_score": 0})
        c.put(data/"manifest.json", manifest)
        output = self.root/"conditional_plan"
        template = Path(c.__file__).parent/"experiment.example.json"
        c.prepare(data, output, spec_file=template)
        plan = c.read(output/"plan.json")
        self.assertEqual(plan["condition"]["scoring"], "operation_gated")
        self.assertEqual(plan["condition"]["fine_exposure"], "parent_operation_present")
        self.assertEqual(plan["operation_map"], state["operation_map"])
        new_job = self.root/"new_conditional_job"
        configuration = c.read(template)["agent_configurations"][0]
        c.create_job(output/"plan.json", self.fixture.vid, new_job,
                     *(configuration[key] for key in ("label", "provider", "model", "effort", "runtime_version")))
        self.assertEqual(c.current(new_job)[0]["operation_map"], plan["operation_map"])
        self.assertEqual(plan["experiment_spec"], c.read(template))
        independent = c.read(template)
        independent["primary_condition"]["scoring"] = "independent_per_question"
        independent["primary_condition"].pop("fine_exposure", None)
        wrong_spec = self.root/"independent_spec_for_gated_data.json"
        c.put(wrong_spec, independent)
        with self.assertRaisesRegex(ValueError, "fixed primary condition"):
            c.prepare(data, self.root/"mismatched_spec", spec_file=wrong_spec)
        self.assertFalse((self.root/"mismatched_spec").exists())
        # An incomplete map fails before a plan directory is created.
        entries.pop()
        c.put(data/"operation_map.json", {"schema": "coarse_fine_operations_v1", "dataset_version": {}, "entries": entries})
        with self.assertRaises(ValueError): c.prepare(data, self.root/"incomplete_plan")
        self.assertFalse((self.root/"incomplete_plan").exists())

    def test_failed_inference_stays_pending_without_second_attempt(self):
        self.commit_coarse()
        check = Mock(side_effect=OSError("private native checker unavailable"))
        self.assertTrue(gating.route(self.job, check)["pending"])
        self.assertTrue(gating.route(self.job, check)["pending"])
        self.assertEqual(check.call_count, 1)
        self.assertEqual(c.current(self.job)[0]["position"], 1)
        self.assertFalse((self.job/"private/commits/q_0002").exists())

    def test_infrastructure_placeholder_is_not_a_completed_parent_answer(self):
        self.commit_coarse()
        path = self.job/"private/commits/q_0001/record.json"
        record = c.read(path)
        record.update(status="infrastructure_error", answer_text="")
        c.put(path, record)
        check = Mock(side_effect=AssertionError("infrastructure placeholder is not actual output"))
        routed = gating.route(self.job, check)
        self.assertTrue(routed["pending"])
        self.assertFalse(routed["skipped"])
        self.assertEqual(check.call_count, 0)
        self.assertFalse((self.job/"private/commits/q_0002").exists())

    def test_forged_absence_cannot_skip_and_released_question_cannot_be_omitted(self):
        self.commit_coarse()
        with self.assertRaises(ValueError): c.skip_omitted(self.job, {"present": False})
        decision = gating.route(self.job, self.checker([True, False]))["gate"]
        c.next_turn(self.job)
        with self.assertRaises(ValueError): c.skip_omitted(self.job, {**decision, "present": False})

    def test_skip_commit_state_recovery_keeps_runtime_and_cursor(self):
        self.commit_coarse()
        before = c.current(self.job)[0]
        self.assertTrue(gating.route(self.job, self.checker([False, False]))["skipped"])
        record = (self.job/"private/commits/q_0002/record.json").read_bytes()
        c.put(self.job/"private/state.json", before)
        self.assertTrue(gating.route(self.job, Mock(side_effect=AssertionError("rejudged")))["skipped"])
        self.assertEqual((self.job/"private/commits/q_0002/record.json").read_bytes(), record)
        self.assertEqual(c.current(self.job)[0]["observed_video_ends"], before["observed_video_ends"])


class GateChainTests(unittest.TestCase):
    def test_published_chain_spec_accepts_gated_fixture_and_freezes_parent_operations(self):
        fixture = test_chains.ChainTests("runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        entries = [{"fine_id": doc["items"][1]["id"], "coarse_id": doc["items"][0]["id"],
                    "operation": "Support the peg.", "video_id": video_id, "domain": fixture.domain}
                   for video_id, doc in fixture.documents.items()]
        c.put(fixture.data/"operation_map.json", {"schema": "coarse_fine_operations_v1", "dataset_version": {}, "entries": entries})
        manifest = c.read(fixture.data/"manifest.json")
        manifest.update(question_scoring="operation_gated", fine_question_routing={
            "policy": "parent_operation_present", "mapping_file": "operation_map.json", "omitted_score": 0})
        c.put(fixture.data/"manifest.json", manifest)
        output = fixture.root/"published_gated_chain"
        template = Path(c.__file__).parent/"experiment.chain.example.json"
        c.prepare(fixture.data, output, mode="domain_chain", spec_file=template, chain_seed=0)
        plan = c.read(output/"plan.json")
        self.assertEqual(plan["condition"]["scoring"], "operation_gated")
        self.assertEqual(plan["condition"]["fine_exposure"], "parent_operation_present")
        self.assertEqual(plan["condition"]["video_order_seed"], 20261107)
        self.assertEqual(plan["chain_orders"][fixture.domain], fixture.order)
        self.assertEqual(len(plan["operation_map"]), 5)
        self.assertEqual(plan["experiment_spec"], c.read(template))
        job = fixture.root/"published_gated_chain_job"
        configuration = c.read(template)["agent_configurations"][0]
        c.create_chain_job(output/"plan.json", fixture.domain, job,
                           *(configuration[key] for key in ("label", "provider", "model", "effort", "runtime_version")))
        state, _ = c.current(job)
        self.assertEqual(state["operation_map"], plan["operation_map"])
        self.assertEqual(state["condition"], plan["condition"])

    def test_trailing_omitted_fine_is_covered_by_next_task_completion(self):
        fixture = test_chains.ChainTests("runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        state, doc = c.current(fixture.job)
        state["condition"].update(scoring="operation_gated", fine_exposure="parent_operation_present")
        state["operation_map"] = {doc["items"][i+1]["id"]: {"coarse_id": doc["items"][i]["id"], "operation": "Support the peg"}
                                  for i in range(0, len(doc["items"]), 2)}
        c.put(fixture.job/"private/state.json", state)
        first = c.next_turn(fixture.job)
        fixture.commit(first)
        check = Mock(return_value={"judgments": [{"operation_id": "operation_001", "present": False,
                                                  "support_quote": "", "reason": "Operation omitted."}]})
        self.assertTrue(gating.route(fixture.job, check)["skipped"])
        boundary = c.next_turn(fixture.job)
        self.assertEqual(boundary["turn_id"], "q_0003")
        self.assertEqual(boundary["observation"]["interval_s"], [0, 1])
        self.assertEqual(boundary["previous_task_completion"]["observation"]["interval_s"],
                         [1, doc["chain_videos"][0]["duration_s"]])
        self.assertEqual(fixture.calls[1]["start"], 1)
        self.assertEqual(fixture.calls[1]["video_id"], fixture.order[0])
        self.assertFalse((fixture.job/"public/observations/turns/q_0002").exists())
        self.assertEqual(c.current(fixture.job)[0]["runtime_id"], fixture.runtime)
        self.assertEqual(c.next_turn(fixture.job), boundary)


if __name__ == "__main__":
    unittest.main()
