"""Offline five-task chain integration tests; no provider or source video calls."""
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from unittest.mock import patch
import json
import os
import shutil
import unittest

from PIL import Image
from harbor_video.vendor import controller as c


class ChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(dir=os.environ.get("PROTOCOL_TEST_TMPDIR", "/dev/shm"))
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.domain = "assembly_fixture"
        self.documents = {}
        inventory = []
        for index in range(5):
            vid = f"{index:016x}"
            image_dir = self.data / "assets" / vid
            image_dir.mkdir(parents=True)
            for name in ("input.png", "reference.png"):
                Image.new("RGB", (4, 4), (index * 40, 80, 90)).save(image_dir / name)
            doc = {
                "video": {
                    "id": vid, "domain": self.domain,
                    "goal": f"Complete fixture task {index}.",
                    "duration_s": 4 + index,
                    "path": f"videos/{self.domain}/{vid}.mp4",
                },
                "items": [
                    {
                        "id": str(uuid4()), "kind": "coarse", "cut_s": 1,
                        "question": "How should I continue?",
                        "reference_answer": f"SECRET_REFERENCE_{index}: Support the peg.",
                        "rubric": [{"criterion_id": "support", "statement": "Support the peg."}],
                        "evidence_segments": [{"start_s": 1, "end_s": 2,
                                               "description": f"SECRET_EVIDENCE_{index}"}],
                    },
                    {
                        "id": str(uuid4()), "kind": "fine", "cut_s": 2,
                        "question": "Please show me where to hold it.",
                        "reference_answer": f"SECRET_VISUAL_{index}: Mark the peg.",
                        "criteria": [{"criterion_id": "mark", "statement": "Mark the peg."}],
                        "evidence_segments": [],
                        "input_image": f"assets/{vid}/input.png",
                        "reference_image": f"assets/{vid}/reference.png",
                        "frame": {"source_pts": 1500, "source_s": 1.5,
                                  "time_base": "1/1000", "origin_pts": 0,
                                  "width": 4, "height": 4,
                                  "strictly_pre_cut": True, "cut_s": 2},
                    },
                ],
            }
            self.documents[vid] = doc
            inventory.append({"domain": self.domain, "video_id": vid})
            c.put(self.data / "annotations" / self.domain / f"{vid}.json", doc)
        c.put(self.data / "manifest.json", {"question_scoring": "independent", "videos": inventory})
        c.prepare(self.data, self.root / "chain_plan", mode="domain_chain", chain_seed=20261107)
        self.plan = self.root / "chain_plan/plan.json"
        self.order = c.read(self.plan)["chain_orders"][self.domain]
        self.job = self.root / "chain_job"
        self.new_chain(self.job)
        self.runtime = str(uuid4())
        self.calls = []
        self.media_patch = patch("harbor_video.vendor.media.publish_media", side_effect=self.fake_media)
        self.media_patch.start()

    def tearDown(self):
        self.media_patch.stop()
        self.tmp.cleanup()

    def new_chain(self, output, provider="codex", model="gpt-6.1-sol", label="fixture"):
        return c.create_chain_job(self.plan, self.domain, output, label, provider,
                                  model, "high", "fixture-cli 1.0.0")

    def fake_media(self, dataset, video, question, start, destination, index_cache):
        self.calls.append({"video_id": video["id"], "start": start,
                           "end": question["cut_s"], "kind": question["kind"],
                           "destination": str(destination)})
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "delta.mp4").write_bytes(f"CAUSAL_FIXTURE_{video['id']}".encode())
        result = {"interval_s": [start, question["cut_s"]], "clip": "delta.mp4",
                  "audio": False, "frame_count": 1}
        if question["kind"] == "fine":
            shutil.copyfile(dataset / question["input_image"], destination / "current.png")
            result["current_frame"] = "current.png"
        return result

    def bind(self, job=None, runtime=None):
        path = self.root / f"{uuid4()}.jsonl"
        path.write_text(json.dumps({"type": "thread.started", "thread_id": runtime or self.runtime}) + "\n")
        return c.bind_runtime(job or self.job, path, "codex")

    def commit(self, request, job=None, failure=False):
        job = job or self.job
        self.bind(job)
        if failure:
            return c.fail_task(job, request["turn_id"], "A valid attempt failed to produce guidance.")
        output = job / "public/workspace/outbox" / request["turn_id"]
        output.mkdir(parents=True, exist_ok=True)
        images = []
        if request["kind"] == "fine":
            images = ["guidance.png"]
            Image.new("RGB", (4, 4), "blue").save(output / "guidance.png")
        answer = output / "answer.json"
        answer.write_text(json.dumps({"question_id": request["question_id"],
                                      "text": "Support the peg.", "images": images}))
        return c.submit(job, request["turn_id"], answer)

    def finish(self, failure=False):
        requests = []
        for _ in range(10):
            request = c.next_turn(self.job)
            requests.append(request)
            self.commit(request, failure=failure)
        self.assertEqual(c.next_turn(self.job), {"event": "chain_complete"})
        return requests

    def grade_all(self):
        exchange = self.root / f"exchange_{uuid4()}"
        c.export_grading(self.job, exchange)
        cases = [json.loads(line) for line in (exchange / "judge/cases.jsonl").read_text().splitlines()]
        results = []
        for case in cases:
            criteria = []
            for point in case["criteria"]:
                item = {"criterion_id": point["criterion_id"], "credit": 1,
                        "reason": "The requested operation is supported."}
                if case["kind"] == "coarse":
                    item["quotes"] = ["Support the peg."]
                else:
                    item["visual_support"] = "The visible mark identifies the supplied target."
                criteria.append(item)
            results.append({"case_id": case["case_id"], "criteria": criteria})
        result_path = self.root / f"grades_{uuid4()}.jsonl"
        result_path.write_text("".join(json.dumps(row) + "\n" for row in results))
        c.import_grading(exchange, result_path)
        return cases

    def test_order_is_seeded_and_independent_of_agent_configuration(self):
        c.prepare(self.data, self.root / "second_plan", mode="domain_chain", chain_seed=20261107)
        self.assertEqual(c.read(self.root / "second_plan/plan.json")["chain_orders"],
                         c.read(self.plan)["chain_orders"])
        other = self.root / "claude_chain"
        self.new_chain(other, "claude", "claude-opus-5-5", "claude_fixture")
        self.assertEqual(c.next_turn(self.job)["question_id"], c.next_turn(other)["question_id"])
        self.assertEqual(c.read(self.plan)["condition"]["context"], "domain_video_chain")

    def test_chain_requires_exactly_five_nonempty_videos(self):
        with self.assertRaises(ValueError):
            c.prepare(self.data, self.root / "four", video_ids=list(self.documents)[:4], mode="domain_chain")
        vid = list(self.documents)[0]
        doc = json.loads(json.dumps(self.documents[vid]))
        doc["items"] = []
        c.put(self.data / "annotations" / self.domain / f"{vid}.json", doc)
        with self.assertRaises(ValueError):
            c.prepare(self.data, self.root / "empty", mode="domain_chain")

    def test_single_and_chain_job_constructors_reject_wrong_plan_mode(self):
        first = self.order[0]
        with self.assertRaises(ValueError):
            c.create_job(self.plan, first, self.root / "wrong_single", "fixture", "codex",
                         "gpt-6.1-sol", "high", "fixture-cli 1.0.0")
        c.prepare(self.data, self.root / "single_plan")
        with self.assertRaises(ValueError):
            c.create_chain_job(self.root / "single_plan/plan.json", self.domain,
                               self.root / "wrong_chain", "fixture", "codex", "gpt-6.1-sol",
                               "high", "fixture-cli 1.0.0")

    def test_chain_spec_freezes_seed_budget_and_exact_agent_configuration(self):
        template = Path(c.__file__).parent / "experiment.chain.example.json"
        independent = c.read(template)
        independent["primary_condition"]["scoring"] = "independent_per_question"
        independent["primary_condition"].pop("fine_exposure", None)
        template = self.root / "independent_chain_spec.json"
        c.put(template, independent)
        accepted = self.root / "accepted_chain_spec"
        c.prepare(self.data, accepted, mode="domain_chain", spec_file=template, chain_seed=0)
        accepted_plan = c.read(accepted / "plan.json")
        self.assertEqual(accepted_plan["condition"]["video_order_seed"], 20261107)
        self.assertEqual(accepted_plan["chain_orders"], c.read(self.plan)["chain_orders"])

        spec = c.read(template)
        spec["primary_condition"]["video_order_seed"] = 613
        spec["primary_condition"]["wall_seconds_per_question"] = 123
        spec_path = self.root / "frozen_chain_spec.json"
        c.put(spec_path, spec)
        registered = self.root / "registered_chain"
        c.prepare(self.data, registered, mode="domain_chain", spec_file=spec_path, chain_seed=0)
        plan_path = registered / "plan.json"
        plan = c.read(plan_path)
        self.assertEqual(plan["condition"]["video_order_seed"], 613)
        self.assertEqual(plan["condition"]["wall_seconds_per_question"], 123)
        control = self.root / "seed_control"
        c.prepare(self.data, control, mode="domain_chain", chain_seed=613)
        self.assertEqual(plan["chain_orders"], c.read(control / "plan.json")["chain_orders"])
        configuration = spec["agent_configurations"][0]
        fields = ("label", "provider", "model", "effort", "runtime_version")
        matching = [configuration[key] for key in fields]
        with self.assertRaises(ValueError):
            c.create_chain_job(plan_path, self.domain, self.root / "wrong_registered_chain",
                               "unregistered_label", *matching[1:])
        with self.assertRaises(ValueError):
            c.create_chain_job(plan_path, self.domain, self.root / "wrong_registered_effort",
                               *matching[:3], "unsupported_effort", matching[4])
        matched_job = self.root / "matched_registered_chain"
        c.create_chain_job(plan_path, self.domain, matched_job, *matching)
        self.assertEqual(c.current(matched_job)[0]["condition"]["wall_seconds_per_question"], 123)
        self.assertEqual(c.current(matched_job)[0]["condition"]["video_order_seed"], 613)

    def test_single_video_spec_is_rejected_for_chain_mode(self):
        template = Path(c.__file__).parent / "experiment.example.json"
        independent = c.read(template)
        independent["primary_condition"]["scoring"] = "independent_per_question"
        independent["primary_condition"].pop("fine_exposure", None)
        template = self.root / "independent_single_spec.json"
        c.put(template, independent)
        with self.assertRaises(ValueError):
            c.prepare(self.data, self.root / "wrong_single_spec", mode="domain_chain", spec_file=template)

    def test_first_release_is_causal_and_has_no_answer_or_future_task_leak(self):
        request = c.next_turn(self.job)
        self.assertEqual(request["task_sequence"],
                         {"position": 1, "total": 5, "prior_task_count": 0, "new_task": True})
        self.assertNotIn("previous_task_completion", request)
        self.assertEqual(request["observation"]["interval_s"], [0, 1])
        self.assertEqual(request["goal"], self.documents[self.order[0]]["video"]["goal"])
        raw = json.dumps(request)
        for secret in ("SECRET_REFERENCE", "SECRET_EVIDENCE", "SECRET_VISUAL", "reference_image",
                       "rubric", "criteria", str(self.data)):
            self.assertNotIn(secret, raw)
        for future in self.order[1:]:
            self.assertNotIn(self.documents[future]["video"]["goal"], raw)
            self.assertNotIn(future, raw)
        self.assertFalse((self.job / "public/observations/turns/q_0003").exists())
        self.assertEqual(len(self.calls), 1)

    def test_tail_is_delayed_until_boundary_and_next_is_idempotent(self):
        first = c.next_turn(self.job)
        self.commit(first)
        second = c.next_turn(self.job)
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("previous_task_completion", second)
        self.assertFalse(second["task_sequence"]["new_task"])
        self.assertEqual(second["observation"]["interval_s"], [1, 2])
        self.commit(second)
        boundary = c.next_turn(self.job)
        self.assertEqual(boundary["turn_id"], "q_0003")
        self.assertEqual(boundary["task_sequence"],
                         {"position": 2, "total": 5, "prior_task_count": 1, "new_task": True})
        self.assertEqual(boundary["observation"]["interval_s"], [0, 1])
        self.assertEqual(boundary["goal"], self.documents[self.order[1]]["video"]["goal"])
        previous = boundary["previous_task_completion"]
        self.assertEqual(previous["previous_task_position"], 1)
        self.assertEqual(previous["observation"]["interval_s"],
                         [2, self.documents[self.order[0]]["video"]["duration_s"]])
        self.assertTrue(previous["observation"]["clip"].startswith("turns/q_0003/"))
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(c.next_turn(self.job), boundary)
        self.assertEqual(len(self.calls), 4)
        tail = [call for call in self.calls if call["start"] == 2]
        self.assertEqual([(row["video_id"], row["end"]) for row in tail],
                         [(self.order[0], self.documents[self.order[0]]["video"]["duration_s"])])

    def test_all_boundaries_reset_local_time_but_keep_global_turn_and_runtime(self):
        requests = self.finish()
        for position, request in enumerate(requests):
            video_index, local_index = divmod(position, 2)
            self.assertEqual(request["turn_id"], f"q_{position + 1:04d}")
            self.assertEqual(request["task_sequence"]["position"], video_index + 1)
            self.assertEqual(request["task_sequence"]["prior_task_count"], video_index)
            self.assertEqual(request["goal"], self.documents[self.order[video_index]]["video"]["goal"])
            self.assertEqual(request["observation"]["interval_s"], [local_index, local_index + 1])
            self.assertEqual("previous_task_completion" in request, local_index == 0 and video_index > 0)
        self.assertEqual(c.current(self.job)[0]["runtime_id"], self.runtime)
        self.assertEqual(len([call for call in self.calls if call["start"] == 2]), 4)

    def test_native_conversation_cannot_change_at_a_video_boundary(self):
        for _ in range(2):
            request = c.next_turn(self.job)
            self.commit(request)
        c.next_turn(self.job)
        with self.assertRaises(ValueError):
            self.bind(runtime=str(uuid4()))
        self.assertEqual(c.current(self.job)[0]["position"], 2)
        self.bind()

    def test_same_runtime_cannot_be_reused_by_another_chain_trajectory(self):
        c.next_turn(self.job)
        self.bind()
        other = self.root / "other_chain"
        self.new_chain(other)
        c.next_turn(other)
        with self.assertRaises(ValueError):
            self.bind(other)

    def single_report(self):
        c.prepare(self.data, self.root / "single_plan")
        plan = self.root / "single_plan/plan.json"
        jobs = []
        for index, vid in enumerate(self.order):
            job = self.root / f"single_{index}"
            c.create_job(plan, vid, job, "fixture", "codex", "gpt-6.1-sol",
                         "high", "fixture-cli 1.0.0")
            native_id = str(uuid4())
            for _ in range(2):
                request = c.next_turn(job)
                self.bind(job, runtime=native_id)
                c.fail_task(job, request["turn_id"], "The valid fixture attempt failed.")
            jobs.append(job)
        return c.report(plan, jobs)

    def test_runtime_cannot_be_reused_across_single_and_chain_conditions(self):
        c.next_turn(self.job)
        self.bind()
        c.prepare(self.data, self.root / "single_plan")
        plan = self.root / "single_plan/plan.json"
        job = self.root / "single_runtime_collision"
        c.create_job(plan, self.order[0], job, "fixture", "codex", "gpt-6.1-sol",
                     "high", "fixture-cli 1.0.0")
        c.next_turn(job)
        with self.assertRaises(ValueError):
            self.bind(job)

    def test_paired_comparison_uses_matched_tasks_and_excludes_first_position_from_gain(self):
        self.finish()
        self.grade_all()
        chain = c.report(self.plan, [self.job])
        single = self.single_report()
        comparison = c.compare_reports(single, chain)
        self.assertTrue(comparison["complete"])
        self.assertAlmostEqual(comparison["metrics"]["paired_equal_domain_gain"], 1)
        self.assertAlmostEqual(
            comparison["metrics"]["experience_equal_domain_gain_positions_2_to_5"], 1)
        self.assertEqual(len(comparison["rows"]), 10)
        self.assertEqual(len(comparison["by_video"]), 5)
        self.assertEqual(len(comparison["by_chain_position"]), 5)

    def test_incomplete_comparison_remains_incomplete_and_does_not_invent_zeroes(self):
        single = self.single_report()
        request = c.next_turn(self.job)
        self.commit(request)
        chain = c.report(self.plan, [self.job])
        comparison = c.compare_reports(single, chain)
        self.assertFalse(comparison["complete"])
        self.assertIsNone(comparison["metrics"]["paired_equal_domain_gain"])
        self.assertIsNone(comparison["metrics"]["experience_equal_domain_gain_positions_2_to_5"])

    def test_grading_uses_each_tasks_goal_and_report_contains_all_five_tasks(self):
        self.finish()
        cases = self.grade_all()
        self.assertEqual(len(cases), 10)
        self.assertEqual({case["goal"] for case in cases},
                         {doc["video"]["goal"] for doc in self.documents.values()})
        report = c.report(self.plan, [self.job])
        self.assertEqual(report["condition"]["context"], "domain_video_chain")
        self.assertTrue(report["metrics"]["primary_complete"])
        self.assertEqual(report["metrics"]["equal_domain_mean"], 1)
        self.assertEqual(len(report["rows"]), 10)
        for row in report["rows"]:
            index = self.order.index(row["video_id"])
            self.assertEqual(row["domain"], self.domain)
            self.assertEqual(row["chain_position"], index + 1)
            self.assertEqual(row["prior_task_count"], index)

    def test_report_rejects_duplicate_chain_jobs_and_mixed_condition(self):
        self.finish(failure=True)
        with self.assertRaises(ValueError):
            c.report(self.plan, [self.job, self.job])
        c.prepare(self.data, self.root / "single_plan")
        single_plan = self.root / "single_plan/plan.json"
        single_job = self.root / "single_job"
        c.create_job(single_plan, self.order[0], single_job, "fixture", "codex",
                     "gpt-6.1-sol", "high", "fixture-cli 1.0.0")
        with self.assertRaises(ValueError):
            c.report(self.plan, [self.job, single_job])


if __name__ == "__main__":
    unittest.main()
