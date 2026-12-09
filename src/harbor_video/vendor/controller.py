"""Trusted coordinator. Never mount this module, plans or private state into a tested worker."""
from __future__ import annotations
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4
import argparse, base64, fcntl, json, math, os, random, shutil

PROTOCOL="cross_agent_execution_v1"
CONDITION={"context":"single_video_sequential","feedback":"none","scoring":"independent",
           "observation":"native_silent_video_delta","cutoff":"strict_pre_cut",
           "wall_seconds_per_question":600,"fine_output":"one_annotated_png",
           "web":False,"delegation":False,"tie_order":"annotation_order"}

def now():
    return datetime.now(timezone.utc).isoformat()

def read(path):
    return json.loads(Path(path).read_text())

def encoded(value):
    return (json.dumps(value,indent=2,ensure_ascii=False,allow_nan=False)+"\n").encode()

def put(path,value,exclusive=False):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    raw=encoded(value)
    if exclusive:
        with path.open("xb") as out:out.write(raw)
    else:
        temp=path.with_name(path.name+"."+str(uuid4())+".tmp")
        temp.write_bytes(raw);os.replace(temp,path)

def inside(root,relative):
    root=Path(root).resolve();p=Path(relative)
    if p.is_absolute() or ".." in p.parts:raise ValueError("Unsafe relative path")
    result=root/p
    cursor=result
    while cursor!=root:
        if cursor.is_symlink():raise ValueError("Symlinks are not accepted")
        cursor=cursor.parent
    if not result.resolve().is_relative_to(root):raise ValueError("Path escapes root")
    return result

def outside_dataset(dataset,out):
    if Path(out).resolve().is_relative_to(Path(dataset).resolve()):
        raise ValueError("Experiment outputs must be outside the dataset")

def validate_document(doc):
    v=doc["video"];seen=set()
    if not str(v.get("goal","")).strip():raise ValueError("Missing overall goal")
    duration=v["duration_s"]
    if type(duration) not in (int,float) or not math.isfinite(duration) or duration<=0:
        raise ValueError("Invalid duration")
    ordered=sorted(doc["items"],key=lambda q:q["cut_s"])
    for q in ordered:
        UUID(q["id"])
        if q["id"] in seen:raise ValueError("Duplicate question UUID")
        seen.add(q["id"])
        if q["kind"] not in {"coarse","fine"}:raise ValueError("Unsupported answer kind")
        if type(q["cut_s"]) not in (int,float) or not math.isfinite(q["cut_s"]) or not 0<=q["cut_s"]<=duration:
            raise ValueError("Invalid cutoff")
        if not q["question"].strip() or not q["reference_answer"].strip():
            raise ValueError("Missing question or reference")
        from .grading import _points
        _points(q)
        points=q.get("rubric") if q["kind"]=="coarse" else q.get("criteria")
        if not isinstance(points,list) or not points:raise ValueError("Missing scoring points")
        if q["kind"]=="fine":
            if not q.get("input_image") or not q.get("reference_image"):raise ValueError("Missing visual assets")
            if not q["frame"]["source_s"]<q["cut_s"]:raise ValueError("Fine input is not pre-cut")
    return {"video":v,"items":ordered}

def prepare(dataset,out,domains=None,video_ids=None,spec_file=None,mode="single",chain_seed=20261107):
    dataset=Path(dataset).resolve();out=Path(out).resolve()
    outside_dataset(dataset,out)
    if out.exists():raise FileExistsError(out)
    if mode not in {"single","domain_chain"}:raise ValueError("Unsupported evaluation mode")
    manifest=read(dataset/"manifest.json")
    scoring=manifest.get("question_scoring")
    if scoring not in {"independent","operation_gated"}:raise ValueError("Unsupported final-release scoring policy")
    condition=dict(CONDITION);spec=None
    if scoring=="operation_gated":
        routing=manifest.get("fine_question_routing",{})
        if (not isinstance(routing,dict) or routing.get("policy")!="parent_operation_present" or
                type(routing.get("omitted_score")) not in (int,float) or routing["omitted_score"]!=0 or
                not isinstance(routing.get("mapping_file"),str) or not routing["mapping_file"].strip()):
            raise ValueError("Invalid operation-gated release routing")
        condition.update(scoring="operation_gated",fine_exposure="parent_operation_present")
    if mode=="domain_chain":
        condition.update(context="domain_video_chain",chain_length=5,
                         previous_task_tail="released_with_next_video_first_question")
    if spec_file:
        spec=read(spec_file)
        expected_fields={"protocol","primary_condition","main_metric","coverage_required",
                         "repeat_unit","agent_configurations","environment"}
        if set(spec)!=expected_fields or spec["protocol"]!=PROTOCOL:
            raise ValueError("Unexpected experiment specification fields or protocol")
        expected_primary={"session_scope":"one_video_one_native_conversation","feedback":"none",
            "scoring":"independent_per_question","transport":"strict_causal_native_resolution_silent_deltas",
            "fine_input":"verified_unmarked_native_png","fine_output":"one_annotated_png",
            "web":False,"delegation":False,"memories":"fresh_per_trajectory"}
        if scoring=="operation_gated":
            expected_primary["scoring"]="operation_gated"
            if "fine_exposure" in spec["primary_condition"]:
                expected_primary["fine_exposure"]="parent_operation_present"
        additional={"wall_seconds_per_question"}
        if mode=="domain_chain":
            expected_primary.update(session_scope="one_domain_five_video_chain_one_native_conversation",
                                    chain_length=5,previous_task_tail="released_with_next_video_first_question")
            additional.add("video_order_seed")
        primary=spec["primary_condition"]
        if set(primary)!=set(expected_primary)|additional:
            raise ValueError("Unexpected primary-condition fields")
        if any(primary[k]!=v for k,v in expected_primary.items()):
            raise ValueError("This protocol does not support changing the fixed primary condition")
        cap=primary["wall_seconds_per_question"]
        if type(cap) not in (int,float) or not math.isfinite(cap) or cap<=0:
            raise ValueError("Specify a finite positive common wall budget")
        condition["wall_seconds_per_question"]=cap
        if mode=="domain_chain":chain_seed=primary["video_order_seed"]
        if spec["main_metric"]!="mean_domain(mean_video(mean_question(criterion_credit)))":
            raise ValueError("Unsupported primary metric")
        configurations=spec["agent_configurations"]
        if not isinstance(configurations,list) or not configurations:
            raise ValueError("Preregister at least one agent configuration")
        fields={"label","provider","model","effort","runtime_version"}
        if any(not isinstance(row,dict) or set(row)!=fields or
               not all(isinstance(v,str) and v.strip() for v in row.values()) for row in configurations):
            raise ValueError("Invalid preregistered agent configuration")
        if len({row["label"] for row in configurations})!=len(configurations):
            raise ValueError("Preregistered configuration labels must be unique")
    if type(chain_seed) is not int:raise ValueError("Chain order seed must be an integer")
    if mode=="domain_chain":condition["video_order_seed"]=chain_seed
    summaries=[v for v in manifest["videos"] if
               (not domains or v["domain"] in domains) and (not video_ids or v["video_id"] in video_ids)]
    if not summaries:raise ValueError("No videos selected")
    def load(v):
        relative=f"annotations/{v['domain']}/{v['video_id']}.json"
        doc=validate_document(read(inside(dataset,relative)))
        if (doc["video"]["id"],doc["video"]["domain"])!=(v["video_id"],v["domain"]):
            raise ValueError("Video identity differs from inventory")
        inside(dataset,doc["video"]["path"])
        return doc
    with ThreadPoolExecutor(max_workers=4) as pool:videos=list(pool.map(load,summaries))
    ids=[q["id"] for d in videos for q in d["items"]]
    if len(ids)!=len(set(ids)):raise ValueError("Question UUIDs are not globally unique")
    chain_orders={}
    if mode=="domain_chain":
        grouped={}
        for doc in videos:
            if not doc["items"]:raise ValueError("Every chain video needs at least one question")
            grouped.setdefault(doc["video"]["domain"],[]).append(doc["video"]["id"])
        for domain,video_group in sorted(grouped.items()):
            if len(video_group)!=5:raise ValueError("A domain chain requires exactly five videos")
            order=sorted(video_group)
            random.Random(str(chain_seed)+"|"+domain).shuffle(order)
            chain_orders[domain]=order
    plan={"protocol":PROTOCOL,"plan_id":str(uuid4()),"created_utc":now(),"dataset":str(dataset),
          "evaluation_mode":mode,"runtime_registry_dir":str(out.parent),
          "condition":condition,"experiment_spec":spec,"videos":videos,"chain_orders":chain_orders,
          "counts":{"domains":len({d["video"]["domain"] for d in videos}),
                    "videos":len(videos),"questions":len(ids),
                    "coarse":sum(q["kind"]=="coarse" for d in videos for q in d["items"]),
                    "fine":sum(q["kind"]=="fine" for d in videos for q in d["items"])}}
    if scoring=="operation_gated":
        from .mapping import validate
        entries=validate(read(inside(dataset,manifest["fine_question_routing"]["mapping_file"])),videos)
        plan["operation_map"]={fid:{"coarse_id":entry["coarse_id"],"operation":entry["operation"]}
                               for fid,entry in entries.items()}
    out.mkdir(parents=True);put(out/"plan.json",plan,exclusive=True)
    return {"plan":str(out/"plan.json"),"counts":plan["counts"]}

def create_job(plan_path,video_id,out,agent,provider,model,effort,runtime_version,repeat=1):
    plan=read(plan_path)
    if plan.get("evaluation_mode","single")!="single":
        raise ValueError("Use new-chain for a domain-chain plan")
    choices=[v for v in plan["videos"] if v["video"]["id"]==video_id]
    if len(choices)!=1:raise ValueError("Video must occur exactly once in frozen plan")
    return _initialize_job(plan_path,plan,choices[0],out,agent,provider,model,effort,runtime_version,
                           repeat,{"video_id":video_id,"evaluation_mode":"single"})

def create_chain_job(plan_path,domain,out,agent,provider,model,effort,runtime_version,repeat=1):
    plan=read(plan_path)
    if plan.get("evaluation_mode")!="domain_chain":
        raise ValueError("Prepare a domain-chain plan before creating a chain job")
    order=plan.get("chain_orders",{}).get(domain)
    if not isinstance(order,list) or len(order)!=5 or len(set(order))!=5:
        raise ValueError("A frozen chain must contain five unique videos")
    choices=[]
    for video_id in order:
        matches=[d for d in plan["videos"] if d["video"]["id"]==video_id and d["video"]["domain"]==domain]
        if len(matches)!=1 or not matches[0]["items"]:
            raise ValueError("Chain video missing, empty or outside the requested domain")
        choices.append(matches[0])
    inventory=[d["video"]["id"] for d in plan["videos"] if d["video"]["domain"]==domain]
    if len(inventory)!=5 or set(inventory)!=set(order):
        raise ValueError("Frozen order must cover exactly the domain's five videos")
    doc={"video":choices[0]["video"],"chain_videos":[d["video"] for d in choices],
         "items":[q for d in choices for q in d["items"]],
         "item_video_indices":[i for i,d in enumerate(choices) for q in d["items"]]}
    return _initialize_job(plan_path,plan,doc,out,agent,provider,model,effort,runtime_version,
                           repeat,{"video_id":None,"domain":domain,"video_ids":order,"evaluation_mode":"domain_chain"})

def _initialize_job(plan_path,plan,doc,out,agent,provider,model,effort,runtime_version,repeat,identity):
    dataset=Path(plan["dataset"]);out=Path(out).resolve()
    outside_dataset(dataset,out)
    if out.exists():raise FileExistsError(out)
    if not all(isinstance(x,str) and x.strip() for x in [agent,provider,model,effort,runtime_version]):
        raise ValueError("Record the complete agent configuration")
    if type(repeat) is not int or repeat<1:raise ValueError("repeat must be a positive integer")
    if model in {"latest","opus","sonnet","haiku"} or model.startswith(("SET_","EXACT_","REPLACE_")):
        raise ValueError("Use an exact requested model identifier")
    registered=plan.get("experiment_spec")
    candidate={"label":agent,"provider":provider,"model":model,"effort":effort,"runtime_version":runtime_version}
    if registered and candidate not in registered["agent_configurations"]:
        raise ValueError("Agent configuration differs from the preregistered plan")
    state={"protocol":PROTOCOL,"job_id":str(uuid4()),"plan":str(Path(plan_path).resolve()),"plan_id":plan["plan_id"],
           "dataset":str(dataset),"position":0,"staged":None,**identity,
           "runtime_id":None,"bound_turn":None,"condition":plan["condition"],
           "agent":{**candidate,"repeat":repeat},"created_utc":now(),"observed_video_ends":{}}
    if plan["condition"].get("scoring")=="operation_gated":
        if not isinstance(plan.get("operation_map"),dict):raise ValueError("A frozen operation map is required")
        state["operation_map"]=plan["operation_map"]
    for sub in ["private","public/observations/turns","public/workspace/outbox","public/workspace/scratch"]:
        (out/sub).mkdir(parents=True,exist_ok=True)
    put(out/"private/video.json",doc,exclusive=True)
    put(out/"private/state.json",state,exclusive=True)
    return {"job":str(out),"job_id":state["job_id"],"observation_mount":str(out/"public/observations"),
            "workspace_mount":str(out/"public/workspace")}

def question_context(doc,index):
    """Return private source attribution without exposing any later task."""
    if "chain_videos" in doc:
        vi=doc["item_video_indices"][index]
        video=doc["chain_videos"][vi]
        same=index>0 and doc["item_video_indices"][index-1]==vi
        local=sum(x==vi for x in doc["item_video_indices"][:index])+1
        position=vi+1
    else:
        video=doc["video"];same=index>0;local=index+1;position=None
    return {"video":video,"start_s":doc["items"][index-1]["cut_s"] if same else 0,
            "video_question_index":local,"chain_position":position,
            "prior_task_count":position-1 if position else 0}

def public_observation(obs,prefix):
    result=dict(obs)
    for key in ["clip","current_frame"]:
        if result.get(key):result[key]=prefix+"/"+result[key]
    return result

@contextmanager
def locked(job):
    path=Path(job)/"private/coordinator.lock"
    with path.open("a") as handle:
        fcntl.flock(handle,fcntl.LOCK_EX)
        yield

def log(job,event,**fields):
    path=Path(job)/"private/events.jsonl"
    with path.open("a") as out:out.write(json.dumps({"time_utc":now(),"event":event,**fields})+"\n")

def current(job):
    state=read(Path(job)/"private/state.json");doc=read(Path(job)/"private/video.json")
    return state,doc

def next_turn(job):
    from .media import publish_media
    job=Path(job).resolve()
    with locked(job):
        state,doc=current(job);pos=state["position"]
        if pos==len(doc["items"]):
            return {"event":"chain_complete" if "chain_videos" in doc else "video_complete"}
        q=doc["items"][pos];turn=f"q_{pos+1:04d}"
        from .gating import require_positive
        require_positive(job,state,doc,pos)
        if state.get("staged") is not None:
            return read(job/"private/stages"/turn/"request.json")
        destination=job/"public/observations/turns"/turn
        # An interrupted partial export is never considered a released observation.
        if destination.exists():shutil.rmtree(destination)
        unfinished_private=job/"private/stages"/turn
        if unfinished_private.exists():shutil.rmtree(unfinished_private)
        destination.mkdir(parents=True)
        context=question_context(doc,pos);video=context["video"]
        # Cuts of omitted questions never advance what the native conversation saw.
        observed=state.get("observed_video_ends")
        if observed is None:
            observed={}
            for prior_index,item in enumerate(doc["items"][:pos]):
                prior_path=job/"private/commits"/f"q_{prior_index+1:04d}"/"record.json"
                if prior_path.exists() and read(prior_path).get("attempted") is True:
                    prior_video=question_context(doc,prior_index)["video"]["id"]
                    observed[prior_video]=item["cut_s"]
        start=observed.get(video["id"],0)
        previous_completion=None
        if context["chain_position"] and context["chain_position"]>1 and context["video_question_index"]==1:
            previous=doc["chain_videos"][context["chain_position"]-2]
            tail_dir=destination/"previous_task_completion";tail_dir.mkdir()
            tail_question={"kind":"coarse","cut_s":previous["duration_s"]}
            tail=publish_media(Path(state["dataset"]),previous,tail_question,observed.get(previous["id"],0),
                               tail_dir,job/"private/indices")
            previous_completion={"previous_task_position":context["chain_position"]-1,
                                 "observation":public_observation(tail,f"turns/{turn}/previous_task_completion")}
        obs=publish_media(Path(state["dataset"]),video,q,start,destination,job/"private/indices")
        obs=public_observation(obs,f"turns/{turn}")
        request={"protocol":PROTOCOL,"turn_id":turn,"request_id":str(uuid4()),
                 "question_id":q["id"],"goal":video["goal"],"kind":q["kind"],
                 "question":q["question"],"cut_s":q["cut_s"],"observation":obs,
                 "answer_file":f"outbox/{turn}/answer.json",
                 "answer_schema":{"question_id":q["id"],"text":"English guidance",
                                  "images":["guidance.png"] if q["kind"]=="fine" else []}}
        if context["chain_position"]:
            request["task_sequence"]={"position":context["chain_position"],"total":len(doc["chain_videos"]),
                                      "prior_task_count":context["prior_task_count"],
                                      "new_task":context["video_question_index"]==1}
            if previous_completion:request["previous_task_completion"]=previous_completion
        private_stage=job/"private/stages"/turn
        put(private_stage/"request.json",request,exclusive=True)
        put(destination/"request.json",request,exclusive=True)
        instructions=(Path(__file__).parent/"prompts/solver.txt").read_text()
        if context["chain_position"]:
            instructions+=("\nThis conversation spans consecutive tasks in the same domain. "
                           "Keep your earlier work available. The current goal applies to the current task. "
                           "A previous_task_completion observation is the remaining demonstration from the preceding task.\n")
        prompt=(instructions+"\nObservations are mounted read-only at /observations. "
                "Write outputs under /workspace. Relative observation paths below start at /observations.\n"
                "Current request:\n"+json.dumps(request,indent=2,ensure_ascii=False)+"\n")
        (destination/"prompt.txt").write_text(prompt)
        put(job/"public/observations/current.json",{"turn_id":turn,"request":"turns/"+turn+"/request.json"})
        state["staged"]={"turn_id":turn,"request_id":request["request_id"],"released_utc":now()}
        state["bound_turn"]=None
        observed[video["id"]]=q["cut_s"]
        if previous_completion:observed[previous["id"]]=previous["duration_s"]
        state["observed_video_ends"]=observed
        put(job/"private/state.json",state)
        log(job,"released",turn_id=turn,question_id=q["id"],video_id=video["id"],
            chain_position=context["chain_position"],prior_task_count=context["prior_task_count"],
            previous_task_completion=previous_completion,interval_s=[start,q["cut_s"]])
        return request

def bind_runtime(job,events_path,provider):
    from .native import session_id
    job=Path(job).resolve();events_path=Path(events_path).resolve()
    if events_path.is_relative_to(job/"public"):
        raise ValueError("Runtime logs must be captured outside worker-writable storage")
    with locked(job):
        state,_=current(job)
        if not state["staged"]:raise ValueError("Release a current question first")
        if state["agent"]["provider"]!=provider:raise ValueError("Provider changed")
        actual=session_id(provider,events_path.read_text())
        if state["runtime_id"] and state["runtime_id"]!=actual:
            raise ValueError("Resume created a different conversation")
        turn=state["staged"]["turn_id"]
        target=job/"private/runtime"/(turn+".jsonl");target.parent.mkdir(parents=True,exist_ok=True)
        if target.exists() and target.read_bytes()!=events_path.read_bytes():
            raise ValueError("Runtime evidence is already recorded")
        if not target.exists():shutil.copyfile(events_path,target)
        frozen_plan=read(state["plan"])
        plan_dir=Path(frozen_plan.get("runtime_registry_dir",str(Path(state["plan"]).parent)))
        with (plan_dir/"runtime_registry.lock").open("a") as guard:
            fcntl.flock(guard,fcntl.LOCK_EX)
            registry_path=plan_dir/"runtime_registry.json"
            registry=read(registry_path) if registry_path.exists() else {}
            if actual in registry and registry[actual]!=state["job_id"]:
                raise ValueError("Conversation was already used by another video, condition or repeat")
            registry[actual]=state["job_id"]
            put(registry_path,registry)
        state["runtime_id"]=actual;state["bound_turn"]=turn
        put(job/"private/state.json",state);log(job,"runtime_bound",turn_id=turn,runtime_id=actual)
        return {"runtime_id":actual,"turn_id":turn}

def submit(job,turn_id,answer_file,timeout_metadata=None):
    from PIL import Image
    job=Path(job).resolve();answer_file=Path(answer_file).resolve()
    with locked(job):
        state,doc=current(job)
        base=job/"public/workspace/outbox"/turn_id
        if not answer_file.is_relative_to(base):raise ValueError("Answer must be in this turn's outbox")
        raw_bytes=answer_file.read_bytes()
        try:raw=raw_bytes.decode("utf-8")
        except UnicodeDecodeError:raw="INVALID_UTF8_BASE64:"+base64.b64encode(raw_bytes).decode("ascii")
        record_path=job/"private/commits"/turn_id/"record.json"
        if record_path.exists():
            old=read(record_path)
            if old["raw_submission"]!=raw:raise ValueError("Committed answer cannot be replaced")
            if old.get("timeout_metadata")!=timeout_metadata:raise ValueError("Committed answer timeout evidence cannot be replaced")
            for index,name in enumerate(old.get("submitted_image_names",[])):
                if inside(base,name).read_bytes()!=(record_path.parent/f"image_{index+1}.png").read_bytes():
                    raise ValueError("Committed visual output cannot be replaced")
            if state.get("staged") and state["staged"]["turn_id"]==turn_id:
                if doc["items"][state["position"]]["id"]!=old["question_id"]:
                    raise ValueError("Recovery question differs from committed answer")
                state["position"]+=1;state["staged"]=None;state["bound_turn"]=None
                put(job/"private/state.json",state);log(job,"commit_recovered",turn_id=turn_id)
            return {"committed":True,"turn_id":turn_id}
        if not state["staged"] or state["staged"]["turn_id"]!=turn_id:
            raise ValueError("This is not the released turn")
        if state["bound_turn"]!=turn_id:raise ValueError("Bind actual runtime evidence for this turn first")
        q=doc["items"][state["position"]];text="";images=[];image_bytes=[];error=None
        try:
            answer=json.loads(raw)
            if not isinstance(answer,dict) or set(answer)!={"question_id","text","images"}:
                raise ValueError("Answer schema must contain question_id, text and images")
            if answer["question_id"]!=q["id"] or not isinstance(answer["text"],str):
                raise ValueError("Wrong question ID or text type")
            text=answer["text"];images=answer["images"]
            if not isinstance(images,list) or not all(isinstance(x,str) for x in images):
                raise ValueError("images must be relative file names")
            if q["kind"]=="coarse" and (not text.strip() or images):
                raise ValueError("Coarse output needs nonempty text and no images")
            if q["kind"]=="fine" and len(images)!=1:
                raise ValueError("Fine output needs exactly one annotated PNG")
            for name in images:
                path=inside(base,name)
                if path.suffix.lower()!=".png" or path.stat().st_size>30*1024*1024:
                    raise ValueError("Output must be a PNG no larger than 30 MiB")
                with Image.open(path) as image:
                    if image.format!="PNG":raise ValueError("Output is not a PNG")
                    image.load()
                image_bytes.append(path.read_bytes())
        except (ValueError,TypeError,KeyError,OSError) as exc:
            error=str(exc);image_bytes=[];images=[]
        record={"question_id":q["id"],"turn_id":turn_id,"runtime_id":state["runtime_id"],
                "committed_utc":now(),"answer_text":text,"raw_submission":raw,
                "submitted_image_names":images,"images":[f"image_{i+1}.png" for i in range(len(image_bytes))],
                "status":"task_failure" if error else "pending","score":0 if error else None,
                "answer_present":bool(text.strip() or image_bytes),"attempted":True,"asked":True,"format_error":error}
        if timeout_metadata is not None:record["timeout_metadata"]=timeout_metadata
        from .gating import require_positive
        gate=require_positive(job,state,doc,state["position"])
        if gate is not None:record["gate"]=gate
        record_path.parent.mkdir(parents=True,exist_ok=True)
        for i,data in enumerate(image_bytes):(record_path.parent/f"image_{i+1}.png").write_bytes(data)
        put(record_path,record,exclusive=True)
        state["position"]+=1;state["staged"]=None;state["bound_turn"]=None
        put(job/"private/state.json",state)
        log(job,"committed",turn_id=turn_id,question_id=q["id"])
        return {"committed":True,"turn_id":turn_id}

def fail_task(job,turn_id,reason,timeout_metadata=None):
    """Commit a completed/verified attempted task failure, never an infrastructure outage."""
    job=Path(job).resolve()
    if not isinstance(reason,str) or not reason.strip():raise ValueError("Record a failure reason")
    with locked(job):
        state,doc=current(job)
        p=job/"private/commits"/turn_id/"record.json"
        if p.exists():
            old=read(p)
            if old.get("failure_reason")!=reason:raise ValueError("Committed failure cannot be replaced")
            if old.get("timeout_metadata")!=timeout_metadata:raise ValueError("Committed failure timeout evidence cannot be replaced")
            if state.get("staged") and state["staged"]["turn_id"]==turn_id:
                if doc["items"][state["position"]]["id"]!=old["question_id"]:
                    raise ValueError("Recovery question differs from committed failure")
                state["position"]+=1;state["staged"]=None;state["bound_turn"]=None
                put(job/"private/state.json",state);log(job,"failure_commit_recovered",turn_id=turn_id)
            return {"committed":True,"turn_id":turn_id}
        if not state["staged"] or state["staged"]["turn_id"]!=turn_id or state["bound_turn"]!=turn_id:
            raise ValueError("An actual current native turn must be bound before declaring a task failure")
        q=doc["items"][state["position"]]
        record={"question_id":q["id"],"turn_id":turn_id,"runtime_id":state["runtime_id"],
                "committed_utc":now(),"answer_text":"","raw_submission":"","images":[],
                "submitted_image_names":[],"status":"task_failure","score":0,
                "answer_present":False,"attempted":True,"asked":True,"failure_reason":reason}
        if timeout_metadata is not None:record["timeout_metadata"]=timeout_metadata
        from .gating import require_positive
        gate=require_positive(job,state,doc,state["position"])
        if gate is not None:record["gate"]=gate
        put(p,record,exclusive=True)
        state["position"]+=1;state["staged"]=None;state["bound_turn"]=None
        put(job/"private/state.json",state);log(job,"task_failure_committed",turn_id=turn_id)
        return {"committed":True,"turn_id":turn_id}

def skip_omitted(job,decision):
    """Resolve an unasked fine question using immutable private absence evidence."""
    from .gating import cached_decision,enabled
    job=Path(job).resolve()
    with locked(job):
        state,doc=current(job);pos=state["position"]
        if not enabled(state):raise ValueError("Only operation-gated jobs may omit a question")
        if state.get("staged") is not None:raise ValueError("A released question cannot be skipped as unasked")
        if pos>=len(doc["items"]):raise ValueError("Trajectory is complete")
        q=doc["items"][pos];turn=f"q_{pos+1:04d}"
        if q["kind"]!="fine":raise ValueError("Only fine questions may be omitted")
        actual=cached_decision(job,state,doc,pos)
        if actual!=decision or actual["present"] is not False:
            raise ValueError("Skipping requires this question's validated private absence evidence")
        record={"question_id":q["id"],"turn_id":turn,"runtime_id":state["runtime_id"],
                "committed_utc":now(),"status":"task_failure","score":0,
                "attempted":False,"asked":False,"answer_present":False,
                "failure_reason":"parent_operation_omitted","gate":actual}
        path=job/"private/commits"/turn/"record.json"
        if path.exists():
            old=read(path)
            if any(old.get(key)!=value for key,value in record.items() if key!="committed_utc"):
                raise ValueError("Committed omission cannot be replaced")
        else:put(path,record,exclusive=True)
        state["position"]+=1;state["staged"]=None;state["bound_turn"]=None
        put(job/"private/state.json",state)
        log(job,"operation_omitted",turn_id=turn,question_id=q["id"],coarse_id=actual["coarse_id"])
        return {"committed":True,"turn_id":turn}


def export_grading(job,out):
    from .grading import make_case,export_cases
    job=Path(job).resolve();out=Path(out).resolve();state,doc=current(job)
    if out.exists():raise FileExistsError(out)
    if out.is_relative_to(job/"public"):raise ValueError("Judge material must be outside tested-agent storage")
    outside_dataset(state["dataset"],out)
    pairs=[];out.mkdir(parents=True);(out/"judge").mkdir()
    for pos,q in enumerate(doc["items"],1):
        turn=f"q_{pos:04d}";p=job/"private/commits"/turn/"record.json"
        if not p.exists():continue
        record=read(p)
        if record["status"]=="task_failure":continue
        refs=None
        if q["kind"]=="fine":
            names={role:f"images/{uuid4()}.png" for role in ["input","reference","submitted"]}
            sources={"input":inside(state["dataset"],q["input_image"]),
                     "reference":inside(state["dataset"],q["reference_image"]),
                     "submitted":p.parent/record["images"][0]}
            (out/"judge/images").mkdir(exist_ok=True)
            for role,name in names.items():shutil.copyfile(sources[role],out/"judge"/name)
            refs=names
        case,mapping=make_case(question_context(doc,pos-1)["video"]["goal"],q,record["answer_text"],refs)
        mapping["turn_id"]=turn
        pairs.append((case,mapping))
    export_cases(pairs,out/"judge/cases.jsonl",out/"mapping.jsonl")
    shutil.copyfile(Path(__file__).parent/"prompts/judge.txt",out/"judge/instructions.txt")
    put(out/"exchange.json",{"job":str(job),"created_utc":now(),"case_count":len(pairs)},exclusive=True)
    return {"judge_bundle":str(out/"judge"),"cases":len(pairs)}

def import_grading(exchange,result_file):
    from .grading import validate_results
    exchange=Path(exchange).resolve()
    requests=[json.loads(line) for line in (exchange/"judge/cases.jsonl").read_text().splitlines() if line.strip()]
    results=[json.loads(line) for line in Path(result_file).read_text().splitlines() if line.strip()]
    normalized=validate_results(requests,results)
    if isinstance(normalized,list):scores={r["case_id"]:r for r in normalized}
    else:scores=normalized
    mappings=[json.loads(line) for line in (exchange/"mapping.jsonl").read_text().splitlines() if line.strip()]
    job=Path(read(exchange/"exchange.json")["job"])
    with locked(job):
        saved=exchange/"raw_results.jsonl"
        if saved.exists() and saved.read_bytes()!=Path(result_file).read_bytes():
            raise ValueError("Raw judge response changed")
        for mapping in mappings:
            p=job/"private/commits"/mapping["turn_id"]/"grade.json"
            grade=scores[mapping["case_id"]]
            if p.exists() and read(p)!=grade:raise ValueError("A grade already exists; use a separate adjudication")
        for mapping in mappings:
            p=job/"private/commits"/mapping["turn_id"]/"grade.json"
            if not p.exists():put(p,scores[mapping["case_id"]],exclusive=True)
        saved=exchange/"raw_results.jsonl"
        if saved.exists() and saved.read_bytes()!=Path(result_file).read_bytes():raise ValueError("Raw judge response changed")
        if not saved.exists():shutil.copyfile(result_file,saved)
        log(job,"grades_imported",cases=len(mappings))
    return {"imported":len(mappings)}

def report(plan_path,jobs):
    from .grading import aggregate
    from . import continuation
    plan=read(plan_path);expected={q["id"]:{"video_id":d["video"]["id"],"domain":d["video"]["domain"],"kind":q["kind"]}
                                 for d in plan["videos"] for q in d["items"]}
    authorized_continuation=continuation.manifest(plan)
    rows=[];agent=None;videos=set();trajectories=[]
    timeout_policy_value=None;timeout_policy_seen=False
    mode=plan.get("evaluation_mode","single")
    for job in map(Path,jobs):
        state,doc=current(job)
        if state["plan_id"]!=plan["plan_id"]:raise ValueError("Jobs use different plans")
        if state.get("evaluation_mode","single")!=mode or state["condition"]!=plan["condition"]:
            raise ValueError("Do not mix single-video and chain conditions or budgets")
        if agent is None:agent=state["agent"]
        if agent!=state["agent"]:raise ValueError("Report one exact agent configuration and repeat at a time")
        imported=continuation.validate_completed_import(state,doc,plan,job)
        imported_prefix=continuation.validate_imported_prefix(state,doc,plan,job)
        execution_origin=continuation.origin(imported)
        if authorized_continuation is not None:
            timeout_policy_value=authorized_continuation["current_timeout_policy"]
            if imported is None and state.get("timeout_policy")!=timeout_policy_value:
                raise ValueError("Unregistered trajectory differs from the continuation timeout policy")
        elif not timeout_policy_seen:
            timeout_policy_value=state.get("timeout_policy");timeout_policy_seen=True
        elif timeout_policy_value!=state.get("timeout_policy"):
            raise ValueError("Do not combine trajectories with different answer timeout policies")
        covered=state.get("video_ids") or [state["video_id"]]
        if videos.intersection(covered):raise ValueError("Duplicate trajectory for a video")
        videos.update(covered)
        trajectory={"job_id":state["job_id"],"video_ids":covered,"runtime_id":state["runtime_id"],
                             "complete":state["position"]==len(doc["items"]),
                             "timeout_policy":state.get("timeout_policy"),"execution_origin":execution_origin}
        if imported_prefix is not None:
            trajectory.update(timeout_policy="mixed",timeout_policy_history=[
                imported_prefix["source_timeout_policy"],state.get("timeout_policy")],
                execution_origin={"kind":"continued_native_trajectory","historical_prefix":imported_prefix})
        trajectories.append(trajectory)
        for index,q in enumerate(doc["items"]):
            turn=f"q_{index+1:04d}";p=job/"private/commits"/turn/"record.json"
            if not p.exists():continue
            record=read(p);grade=p.parent/"grade.json"
            if grade.exists() and record["status"]!="task_failure":record={**record,"status":"graded","score":read(grade)["score"]}
            context=question_context(doc,index);video=context["video"]
            historic_prefix_row=imported_prefix is not None and index<imported_prefix["committed_questions"]
            row_policy=(imported_prefix["source_timeout_policy"] if historic_prefix_row
                        else state.get("timeout_policy"))
            row_origin=continuation.prefix_origin(imported_prefix) if historic_prefix_row else execution_origin
            row={k:record[k] for k in ["question_id","status","score","answer_present","attempted"]}
            row.update(asked=record.get("asked",record["attempted"]),
                       gate=record.get("gate"),failure_reason=record.get("failure_reason"),
                       timeout_metadata=record.get("timeout_metadata"),
                       timeout_policy=row_policy,execution_origin=row_origin,
                       video_id=video["id"],domain=video["domain"],kind=q["kind"],turn_id=turn,
                       chain_position=context["chain_position"],prior_task_count=context["prior_task_count"],
                       video_question_index=context["video_question_index"])
            rows.append(row)
    return {"protocol":PROTOCOL,"plan_id":plan["plan_id"],"agent":agent,"condition":plan["condition"],
            "evaluation_mode":mode,"counts":plan["counts"],"question_inventory":expected,
            "timeout_policy":timeout_policy_value,
            **continuation.report_fields(authorized_continuation,trajectories),
            "chain_orders":plan.get("chain_orders",{}),"trajectories":trajectories,
            "metrics":aggregate(rows,expected),"rows":rows}

def compare_reports(single_report,chain_report):
    """Pair the same questions across conditions; missing scores remain unknown."""
    from . import continuation
    single=read(single_report) if isinstance(single_report,(str,Path)) else single_report
    chain=read(chain_report) if isinstance(chain_report,(str,Path)) else chain_report
    if single.get("evaluation_mode")!="single" or chain.get("evaluation_mode")!="domain_chain":
        raise ValueError("Compare one single-video report with one domain-chain report")
    if single["agent"]!=chain["agent"]:raise ValueError("Compare the same exact configuration and repeat")
    continuation_cohort=continuation.comparison_authorization(single,chain)
    if single.get("timeout_policy")!=chain.get("timeout_policy"):
        raise ValueError("Comparison answer timeout policies differ")
    if single["protocol"]!=chain["protocol"] or single["protocol"]!=PROTOCOL:
        raise ValueError("Comparison protocols differ")
    for key,value in single["condition"].items():
        if key!="context" and chain["condition"].get(key)!=value:
            raise ValueError("Comparison tool, feedback or budget conditions differ")
    inventory=single["question_inventory"]
    if not inventory or inventory!=chain["question_inventory"]:
        raise ValueError("Comparison requires the same frozen questions and attribution")
    def by_id(report):
        result={r["question_id"]:r for r in report["rows"]}
        if len(result)!=len(report["rows"]) or not set(result).issubset(inventory):
            raise ValueError("Duplicate or unexpected report question")
        return result
    a=by_id(single);b=by_id(chain)
    def score(row):
        if not row or row.get("status") not in {"graded","task_failure"}:return None
        value=row.get("score")
        if type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=1:
            raise ValueError("Invalid paired score")
        return value
    rows=[]
    for qid,meta in inventory.items():
        ar=a.get(qid);br=b.get(qid);av=score(ar);bv=score(br)
        for r in [ar,br]:
            if r and any(r.get(k)!=v for k,v in meta.items()):
                raise ValueError("Question attribution changed")
        if continuation_cohort is not None:
            if ar:continuation.validate_report_row(single,ar)
            if br:continuation.validate_report_row(chain,br)
        single_policy=ar.get("timeout_policy",single.get("timeout_policy")) if ar else None
        chain_policy=br.get("timeout_policy",chain.get("timeout_policy")) if br else None
        policy_match=single_policy==chain_policy if ar and br else None
        if policy_match is False and continuation_cohort is None:
            raise ValueError("Paired question answer timeout policies differ")
        position=br.get("chain_position") if br else None
        if br and position not in {1,2,3,4,5}:raise ValueError("Invalid chain position")
        rows.append({"question_id":qid,**meta,"chain_position":position,
                     "prior_task_count":position-1 if position else None,
                     "single_timeout_policy":single_policy,"chain_timeout_policy":chain_policy,
                     "timeout_policy_match":policy_match,
                     "single_execution_origin":ar.get("execution_origin") if ar else None,
                     "chain_execution_origin":br.get("execution_origin") if br else None,
                     "single_score":av,"chain_score":bv,"delta":bv-av if av is not None and bv is not None else None})
    valid=[r for r in rows if r["delta"] is not None]
    def mean(values):
        values=list(values)
        return sum(values)/len(values) if values else None
    def hierarchical(subset):
        domains={}
        for r in subset:domains.setdefault(r["domain"],{}).setdefault(r["video_id"],[]).append(r["delta"])
        return mean(mean(mean(qs) for qs in videos.values()) for videos in domains.values())
    by_video={}
    for row in rows:
        result=by_video.setdefault(row["video_id"],{"domain":row["domain"],"chain_position":None,
                                                   "question_count":0,"paired_count":0,"_rows":[]})
        result["question_count"]+=1
        if row["chain_position"] is not None:
            if result["chain_position"] not in (None,row["chain_position"]):
                raise ValueError("A video's chain position changed within a trajectory")
            result["chain_position"]=row["chain_position"]
        if row["delta"] is not None:result["paired_count"]+=1;result["_rows"].append(row)
    for result in by_video.values():
        paired=result.pop("_rows")
        result.update(single_mean=mean(r["single_score"] for r in paired),
                      chain_mean=mean(r["chain_score"] for r in paired),
                      mean_delta=mean(r["delta"] for r in paired),
                      complete=result["paired_count"]==result["question_count"])
    positions={}
    for position in range(1,6):
        subset=[r for r in valid if r["chain_position"]==position]
        positions[str(position)]={"paired_questions":len(subset),
                                  "paired_videos":len({r["video_id"] for r in subset}),
                                  "equal_domain_gain":hierarchical(subset)}
    complete=(len(valid)==len(inventory) and single["metrics"].get("primary_complete") is True
              and chain["metrics"].get("primary_complete") is True)
    experienced=[r for r in valid if r["chain_position"] and r["chain_position"]>=2]
    return {"protocol":PROTOCOL,"agent":single["agent"],"complete":complete,
            "continuation_cohort":continuation_cohort,
            "mixed_timeout_policies":any(r["timeout_policy_match"] is False for r in rows),
            "execution_condition_warning":(continuation.WARNING if any(r["timeout_policy_match"] is False for r in rows) else None),
            "coverage":{"expected_questions":len(inventory),"paired_resolved_questions":len(valid),
                        "paired_resolved_fraction":len(valid)/len(inventory)},
            "metrics":{"paired_equal_domain_gain":hierarchical(valid),
                       "experience_equal_domain_gain_positions_2_to_5":hierarchical(experienced),
                       "position_1_equal_domain_gain":hierarchical([r for r in valid if r["chain_position"]==1])},
            "chain_orders":chain.get("chain_orders",{}),"by_video":by_video,
            "by_chain_position":positions,"rows":rows,
            "interpretation":"Incomplete paired means are provisional. Positions 2-5 have prior task experience; position 1 does not."}

def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest="command",required=True)
    p=sub.add_parser("prepare");p.add_argument("--dataset",required=True);p.add_argument("--out",required=True)
    p.add_argument("--domain",action="append");p.add_argument("--video-id",action="append");p.add_argument("--spec")
    p.add_argument("--mode",choices=["single","domain_chain"],default="single")
    p.add_argument("--chain-seed",type=int,default=20261107)
    p=sub.add_parser("new");p.add_argument("--plan",required=True);p.add_argument("--video-id",required=True)
    p.add_argument("--out",required=True)
    for name in ["agent","provider","model","effort","runtime-version"]:p.add_argument("--"+name,required=True)
    p.add_argument("--repeat",type=int,default=1)
    p=sub.add_parser("new-chain");p.add_argument("--plan",required=True);p.add_argument("--domain",required=True)
    p.add_argument("--out",required=True)
    for name in ["agent","provider","model","effort","runtime-version"]:p.add_argument("--"+name,required=True)
    p.add_argument("--repeat",type=int,default=1)
    p=sub.add_parser("next");p.add_argument("--job",required=True)
    p=sub.add_parser("bind");p.add_argument("--job",required=True);p.add_argument("--events",required=True);p.add_argument("--provider",required=True)
    p=sub.add_parser("submit");p.add_argument("--job",required=True);p.add_argument("--turn-id",required=True);p.add_argument("--answer-file",required=True)
    p=sub.add_parser("fail-task");p.add_argument("--job",required=True);p.add_argument("--turn-id",required=True);p.add_argument("--reason",required=True)
    p=sub.add_parser("export-grading");p.add_argument("--job",required=True);p.add_argument("--out",required=True)
    p=sub.add_parser("import-grading");p.add_argument("--exchange",required=True);p.add_argument("--results",required=True)
    p=sub.add_parser("report");p.add_argument("--plan",required=True);p.add_argument("--job",action="append",required=True);p.add_argument("--out")
    p=sub.add_parser("compare");p.add_argument("--single-report",required=True);p.add_argument("--chain-report",required=True)
    p.add_argument("--out")
    args=parser.parse_args();c=args.command
    if c=="prepare":result=prepare(args.dataset,args.out,args.domain,args.video_id,args.spec,args.mode,args.chain_seed)
    elif c=="new":result=create_job(args.plan,args.video_id,args.out,args.agent,args.provider,args.model,args.effort,args.runtime_version,args.repeat)
    elif c=="new-chain":result=create_chain_job(args.plan,args.domain,args.out,args.agent,args.provider,args.model,args.effort,args.runtime_version,args.repeat)
    elif c=="next":result=next_turn(args.job)
    elif c=="bind":result=bind_runtime(args.job,args.events,args.provider)
    elif c=="submit":result=submit(args.job,args.turn_id,args.answer_file)
    elif c=="fail-task":result=fail_task(args.job,args.turn_id,args.reason)
    elif c=="export-grading":result=export_grading(args.job,args.out)
    elif c=="import-grading":result=import_grading(args.exchange,args.results)
    else:
        result=compare_reports(args.single_report,args.chain_report) if c=="compare" else report(args.plan,args.job)
        if args.out:put(args.out,result,exclusive=True)
    print(json.dumps(result,indent=2,ensure_ascii=False,allow_nan=False))

if __name__=="__main__":
    main()
