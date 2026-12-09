"""Offline controller integration tests. No agent process or provider request."""
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from unittest.mock import patch
import json,os,shutil,unittest
from PIL import Image
from harbor_video.vendor import controller as c

class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory(dir=os.environ.get("PROTOCOL_TEST_TMPDIR","/dev/shm"))
        self.root=Path(self.tmp.name);self.data=self.root/"data";self.data.mkdir()
        self.vid="0123456789abcdef";self.coarse=str(uuid4());self.fine=str(uuid4());self.runtime=str(uuid4())
        self.doc={"video":{"id":self.vid,"domain":"fixture","goal":"Complete the fixture assembly.",
                          "duration_s":4,"path":"videos/fixture/"+self.vid+".mp4"},
                  "items":[{"id":self.coarse,"kind":"coarse","cut_s":1,"question":"How should I proceed?",
                            "reference_answer":"SECRET_REFERENCE: Hold the peg steady.",
                            "rubric":[{"criterion_id":"point_01","statement":"Hold the peg steady."}],
                            "evidence_segments":[{"start_s":1,"end_s":1.5,"description":"SECRET_EVIDENCE"}]},
                           {"id":self.fine,"kind":"fine","cut_s":2,"question":"Please show me how.",
                            "reference_answer":"SECRET_REFERENCE: Indicate the peg.",
                            "criteria":[{"criterion_id":"point_01","statement":"Indicate the peg."}],
                            "evidence_segments":[],"input_image":"assets/input.png",
                            "reference_image":"assets/reference.png",
                            "frame":{"source_pts":1500,"source_s":1.5,"time_base":"1/1000","origin_pts":0,
                                     "width":4,"height":4,"strictly_pre_cut":True,"cut_s":2}}]}
        c.put(self.data/"annotations/fixture"/(self.vid+".json"),self.doc,exclusive=True)
        c.put(self.data/"manifest.json",{"question_scoring":"independent","videos":[{"domain":"fixture","video_id":self.vid}]},exclusive=True)
        for name in ["input.png","reference.png"]:
            p=self.data/"assets"/name;p.parent.mkdir(exist_ok=True);Image.new("RGB",(4,4),"red").save(p)
        c.prepare(self.data,self.root/"plan")
        self.plan=self.root/"plan/plan.json"
        self.job=self.root/"job";self.new_job(self.job)
        self.media=patch("harbor_video.vendor.media.publish_media",side_effect=self.fake_media)
        self.media.start()

    def tearDown(self):
        self.media.stop();self.tmp.cleanup()

    def new_job(self,path):
        return c.create_job(self.plan,self.vid,path,"codex_fixture","codex","gpt-6.1-sol","high","codex-cli 0.161.0")

    def fake_media(self,dataset,video,q,start,destination,index_cache):
        (destination/"delta.mp4").write_bytes(b"CAUSAL_PREFIX_FIXTURE")
        result={"interval_s":[start,q["cut_s"]],"clip":"delta.mp4","audio":False,"frame_count":1}
        if q["kind"]=="fine":
            shutil.copyfile(dataset/q["input_image"],destination/"current.png");result["current_frame"]="current.png"
        return result

    def bind(self,job=None,runtime=None):
        job=job or self.job;state,_=c.current(job);turn=state["staged"]["turn_id"]
        log=self.root/(str(uuid4())+".jsonl")
        log.write_text(json.dumps({"type":"thread.started","thread_id":runtime or self.runtime})+"\n")
        return c.bind_runtime(job,log,"codex")

    def answer(self,request,text="Hold the peg steady.",images=None):
        base=self.job/"public/workspace/outbox"/request["turn_id"];base.mkdir(exist_ok=True)
        names=[] if images is None else images
        p=base/"answer.json";p.write_text(json.dumps({"question_id":request["question_id"],"text":text,"images":names}))
        return p

    def commit_coarse(self):
        req=c.next_turn(self.job);self.bind()
        answer=self.answer(req);c.submit(self.job,req["turn_id"],answer)
        return req,answer

    def test_released_projection_and_idempotent_next(self):
        req=c.next_turn(self.job)
        self.assertEqual(c.next_turn(self.job),req)
        raw=json.dumps(req)
        for forbidden in ["SECRET_REFERENCE","SECRET_EVIDENCE","rubric","criteria","reference_image",str(self.data)]:
            self.assertNotIn(forbidden,raw)
        self.assertEqual(req["observation"]["interval_s"],[0,1])
        self.assertFalse((self.job/"public/observations/turns/q_0002").exists())

    def test_commit_requires_native_binding_and_is_immutable(self):
        req=c.next_turn(self.job);answer=self.answer(req)
        with self.assertRaises(ValueError):c.submit(self.job,req["turn_id"],answer)
        self.bind();c.submit(self.job,req["turn_id"],answer)
        self.assertEqual(c.submit(self.job,req["turn_id"],answer),{"committed":True,"turn_id":req["turn_id"]})
        self.assertEqual(c.current(self.job)[0]["position"],1)
        answer.write_text(answer.read_text().replace("steady","different"))
        with self.assertRaises(ValueError):c.submit(self.job,req["turn_id"],answer)

    def test_changed_native_conversation_is_rejected(self):
        self.commit_coarse();c.next_turn(self.job)
        with self.assertRaises(ValueError):self.bind(runtime=str(uuid4()))
        self.assertEqual(c.current(self.job)[0]["position"],1)

    def test_same_conversation_cannot_be_reused_across_jobs(self):
        c.next_turn(self.job);self.bind()
        other=self.root/"other";self.new_job(other);c.next_turn(other)
        with self.assertRaises(ValueError):self.bind(other)

    def test_fine_visual_commit_is_snapshotted(self):
        self.commit_coarse();req=c.next_turn(self.job);self.bind()
        path=self.answer(req,"See the highlighted peg.",["guidance.png"])
        Image.new("RGB",(4,4),"blue").save(path.parent/"guidance.png")
        c.submit(self.job,req["turn_id"],path)
        archive=self.job/"private/commits"/req["turn_id"]/"image_1.png"
        raw=archive.read_bytes()
        Image.new("RGB",(4,4),"green").save(path.parent/"guidance.png")
        self.assertEqual(archive.read_bytes(),raw)
        with self.assertRaises(ValueError):c.submit(self.job,req["turn_id"],path)
        self.assertEqual(c.next_turn(self.job),{"event":"video_complete"})

    def test_completed_fine_without_image_is_task_failure(self):
        self.commit_coarse();req=c.next_turn(self.job);self.bind()
        c.submit(self.job,req["turn_id"],self.answer(req,"I cannot draw."))
        record=c.read(self.job/"private/commits"/req["turn_id"]/"record.json")
        self.assertEqual((record["status"],record["score"]),("task_failure",0))

    def test_explicit_failure_needs_actual_attempt(self):
        req=c.next_turn(self.job)
        with self.assertRaises(ValueError):c.fail_task(self.job,req["turn_id"],"No output")
        self.bind();c.fail_task(self.job,req["turn_id"],"No output")
        self.assertEqual(c.current(self.job)[0]["position"],1)

    def test_crash_between_commit_and_state_advance_recovers(self):
        req,answer=self.commit_coarse();state,_=c.current(self.job)
        state.update(position=0,staged={"turn_id":req["turn_id"],"request_id":req["request_id"]})
        c.put(self.job/"private/state.json",state)
        c.submit(self.job,req["turn_id"],answer)
        self.assertEqual(c.current(self.job)[0]["position"],1)

    def test_anonymous_grading_import_and_complete_report(self):
        self.commit_coarse();req=c.next_turn(self.job);self.bind()
        path=self.answer(req,"See the peg.",["guidance.png"])
        Image.new("RGB",(4,4),"blue").save(path.parent/"guidance.png")
        c.submit(self.job,req["turn_id"],path)
        exchange=self.root/"exchange";c.export_grading(self.job,exchange)
        requests=[json.loads(x) for x in (exchange/"judge/cases.jsonl").read_text().splitlines()]
        results=[]
        for request in requests:
            raw=json.dumps(request)
            self.assertNotIn(self.coarse,raw);self.assertNotIn(self.fine,raw);self.assertNotIn("codex_fixture",raw)
            points=[]
            for point in request["criteria"]:
                g={"criterion_id":point["criterion_id"],"credit":.5 if request["kind"]=="coarse" else 1,"reason":"Meaning is supported."}
                if request["kind"]=="coarse":g["quotes"]=["Hold the peg steady."]
                else:g["visual_support"]="The marked peg appears at the supplied target."
                points.append(g)
            results.append({"case_id":request["case_id"],"criteria":points})
        result_file=self.root/"result.jsonl";result_file.write_text("".join(json.dumps(x)+"\n" for x in results))
        c.import_grading(exchange,result_file)
        report=c.report(self.plan,[self.job])
        self.assertTrue(report["metrics"]["primary_complete"])
        self.assertAlmostEqual(report["metrics"]["equal_domain_mean"],.75)

    def test_non_utf8_completed_output_is_task_failure(self):
        req=c.next_turn(self.job);self.bind()
        path=self.answer(req);path.write_bytes(bytes([137,80,78,71,255]))
        c.submit(self.job,req["turn_id"],path)
        record=c.read(self.job/"private/commits"/req["turn_id"]/"record.json")
        self.assertEqual((record["status"],record["score"]),("task_failure",0))

    def test_explicit_failure_state_update_recovers(self):
        req=c.next_turn(self.job);self.bind()
        state,_=c.current(self.job)
        c.fail_task(self.job,req["turn_id"],"No output")
        c.put(self.job/"private/state.json",state)
        c.fail_task(self.job,req["turn_id"],"No output")
        self.assertEqual(c.current(self.job)[0]["position"],1)

    def test_spec_freezes_common_budget_and_agent_configuration(self):
        spec=c.read(Path(c.__file__).parent/"experiment.example.json")
        spec["primary_condition"]["scoring"]="independent_per_question"
        spec["primary_condition"].pop("fine_exposure",None)
        spec["primary_condition"]["wall_seconds_per_question"]=123
        path=self.root/"spec.json";c.put(path,spec)
        out=self.root/"registered";c.prepare(self.data,out,spec_file=path)
        self.assertEqual(c.read(out/"plan.json")["condition"]["wall_seconds_per_question"],123)
        configuration=spec["agent_configurations"][0]
        fields=("label","provider","model","effort","runtime_version")
        matching=[configuration[key] for key in fields]
        with self.assertRaises(ValueError):
            c.create_job(out/"plan.json",self.vid,self.root/"wrong_config", "wrong_label", *matching[1:])
        with self.assertRaises(ValueError):
            c.create_job(out/"plan.json",self.vid,self.root/"wrong_effort", *matching[:3],
                         "unsupported_effort", matching[4])
        c.create_job(out/"plan.json",self.vid,self.root/"registered_job", *matching)

    def test_spec_cannot_silently_enable_reference_feedback(self):
        spec=c.read(Path(c.__file__).parent/"experiment.example.json")
        spec["primary_condition"]["scoring"]="independent_per_question"
        spec["primary_condition"].pop("fine_exposure",None)
        spec["primary_condition"]["feedback"]="reference_answer"
        path=self.root/"wrong_spec.json";c.put(path,spec)
        with self.assertRaises(ValueError):c.prepare(self.data,self.root/"wrong_plan",spec_file=path)

    def test_outputs_inside_dataset_are_rejected(self):
        with self.assertRaises(ValueError):c.prepare(self.data,self.data/"accidental_output")

if __name__=="__main__":
    unittest.main()
