"""Host-only orchestration of the frozen video protocol through a sandbox driver."""
from __future__ import annotations

import asyncio
import copy
import json
import shlex
import subprocess
from pathlib import Path
from uuid import uuid4

from . import accounting
from .vendor import controller as c, gating, natural, timeout_policy


def _argv(value):
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, list) or not value or not all(isinstance(x, str) and x for x in value):
        raise ValueError("Commands must be nonempty JSON arrays, not shell snippets")
    return value


def _auxiliary(command, payload, directory, ledger, role, turn, budget):
    """Private command protocol: --request FILE --response FILE, exactly once."""
    directory.mkdir(parents=True, exist_ok=True)
    request, response, started = (directory / x for x in ("request.json", "response.json", "started.json"))
    if request.exists() and c.read(request) != payload:
        raise ValueError("Auxiliary request changed")
    if not request.exists():
        c.put(request, payload, exclusive=True)
    if not response.exists():
        if started.exists():
            raise RuntimeError("Auxiliary outcome unknown; no automatic retry")
        c.put(started, {"utc": c.now()}, exclusive=True)
        accounting.mark_unknown(ledger, "aux:" + str(started), role)
        proc = subprocess.Popen(_argv(command) + ["--request", str(request), "--response", str(response)],
                                cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        try:
            stdout, stderr = proc.communicate(timeout=budget)
        except subprocess.TimeoutExpired:
            import os, signal
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = proc.communicate()
            (directory / "stdout.log").write_bytes(stdout)
            (directory / "stderr.log").write_bytes(stderr)
            raise RuntimeError("Auxiliary budget expired; native/API outcome remains unknown, no retry") from None
        (directory / "stdout.log").write_bytes(stdout)
        (directory / "stderr.log").write_bytes(stderr)
        if proc.returncode:
            raise RuntimeError(f"Auxiliary driver exited with {proc.returncode}; see private stderr.log")
    envelope = c.read(response)
    rows = envelope.get("physical_requests")
    if rows:
        accounting.append_requests(ledger, rows, role, turn)
        accounting.resolve_unknown(ledger, "aux:" + str(started))
    else:
        accounting.mark_unknown(ledger, "aux:" + str(started), role, "usage_unreported")
    return envelope["result"]


def _synthetic_checker(payload):
    return {"judgments": [
        {"operation_id": op["operation_id"],
         "present": op["operation"] == "Place the tool." and "Place the tool" in payload["answer_text"],
         "support_quote": "Place the tool" if op["operation"] == "Place the tool." and "Place the tool" in payload["answer_text"] else "",
         "reason": "Deterministic synthetic fixture routing; no semantic model used."}
        for op in payload["operations"]]}


def _synthetic_grade(case, directory):
    credit = int("Place the tool" in case["answer_text"])
    if case["kind"] == "fine":
        from PIL import Image, ImageChops
        with Image.open(directory / case["images"]["input"]) as source, Image.open(directory / case["images"]["submitted"]) as target:
            credit = int(source.size == target.size and ImageChops.difference(source.convert("RGB"), target.convert("RGB")).getbbox() is not None)
    return {"case_id": case["case_id"], "criteria": [
        {"criterion_id": criterion["criterion_id"], "credit": credit,
         "reason": "Synthetic structural fixture check only.",
         "quotes": [case["answer_text"]] if credit else [],
         "visual_support": "Inspected synthetic PNG: original dimensions retained and added pixels detected."}
        for criterion in case["criteria"]]}


def _prepare(trajectory, workdir, config):
    workdir.mkdir(parents=True, exist_ok=True)
    source = c.read(trajectory["plan_path"])
    if trajectory["plan_id"] != source["plan_id"]:
        raise ValueError("Task descriptor no longer matches the frozen plan")
    plan_path = workdir / "plan.json"
    selected = copy.deepcopy(source)
    identity = trajectory.get("identity", trajectory)
    if source["evaluation_mode"] == "single":
        selected["videos"] = [v for v in source["videos"] if v["video"]["id"] == identity["video_id"]]
        if len(selected["videos"]) != 1:
            raise ValueError("Task must select exactly one video")
    else:
        selected["videos"] = [v for v in source["videos"] if v["video"]["domain"] == identity["domain"]]
        selected["chain_orders"] = {identity["domain"]: source["chain_orders"][identity["domain"]]}
        if len(selected["videos"]) != 5:
            raise ValueError("Domain-chain task requires exactly five videos")
    # Compiler output belongs to this new wrapper, never an old experiment.
    # Share its locked registry across tasks so a broken driver cannot reuse SID.
    selected["runtime_registry_dir"] = str(Path(trajectory["plan_path"]).resolve().parent)
    questions = [q for v in selected["videos"] for q in v["items"]]
    selected["counts"] = {"domains": len({v["video"]["domain"] for v in selected["videos"]}),
                          "videos": len(selected["videos"]), "questions": len(questions),
                          "coarse": sum(q["kind"] == "coarse" for q in questions),
                          "fine": sum(q["kind"] == "fine" for q in questions)}
    if plan_path.exists():
        if c.read(plan_path) != selected or c.read(workdir / "configuration.json") != config:
            raise ValueError("Cannot resume with a changed plan, harness or model configuration")
    else:
        c.put(plan_path, selected, exclusive=True)
        c.put(workdir / "configuration.json", config, exclusive=True)
    job = workdir / "trajectory"
    if not (job / "private/state.json").exists():
        args = (plan_path, identity["video_id"] if source["evaluation_mode"] == "single" else identity["domain"],
                job, config["harness"], "generic", config["model"], config["effort"], "harbor-video/0.1.0")
        (c.create_job if source["evaluation_mode"] == "single" else c.create_chain_job)(*args)
        state, _ = c.current(job)
        state["timeout_policy"] = timeout_policy.default_policy()
        c.put(job / "private/state.json", state)
        c.put(workdir / "session.json", {"cache_task_id": "harbor-video-" + str(uuid4())}, exclusive=True)
    return job, selected


async def run_trajectory(trajectory: dict, workdir: Path, sandbox, harness="scripted", model="smoke/perfect",
                         driver_command=None, checker_command=None, grader_command=None,
                         effort="max", context_tokens=1000000, max_output_tokens=128000, api_env=None):
    """One task, one native conversation. No implicit paid retries or replay.

    Real drivers own native active-turn steering and must return authoritative
    completion evidence. The outer 780s transport bound never creates a zero.
    """
    workdir = Path(workdir).resolve()
    source = c.read(trajectory["plan_path"])
    if source.get("synthetic_fixture") is True and not model.startswith("smoke/"):
        raise ValueError("Synthetic fixtures are restricted to deterministic smoke models")
    smoke = source.get("synthetic_fixture") is True and model.startswith("smoke/")
    if harness not in {"scripted", "command"}:
        raise ValueError("harness must be scripted or command")
    if harness == "scripted" and not smoke:
        raise ValueError("scripted harness is restricted to generated synthetic data and smoke/* models")
    if model.startswith("smoke/") and not smoke:
        raise ValueError("Synthetic models must never grade real benchmark data")
    if type(context_tokens) is not int or type(max_output_tokens) is not int or context_tokens <= 0 or max_output_tokens <= 0:
        raise ValueError("Explicit positive context and output limits are required")
    if not isinstance(effort, str) or not effort:
        raise ValueError("Explicit reasoning effort is required")
    driver_command = _argv(driver_command) if driver_command else ["python", "/opt/harbor-video/smoke_driver.py"]
    if getattr(sandbox, "is_test_double", False):
        import sys
        if not smoke or len(driver_command) != 2 or driver_command[1] != "/opt/harbor-video/smoke_driver.py" or driver_command[0] not in {"python", "python3", sys.executable}:
            raise ValueError("Local test double only permits the bundled synthetic driver")
    if not smoke and driver_command == ["python", "/opt/harbor-video/smoke_driver.py"]:
        raise ValueError("A real harness requires an installed external driver_command")
    config = {"harness": harness, "model": model, "driver_command": driver_command,
              "checker_command": checker_command, "grader_command": grader_command,
              "effort": effort, "context_tokens": context_tokens, "max_output_tokens": max_output_tokens,
              "api_env_names": sorted(api_env or {})}
    job, plan = _prepare(trajectory, workdir, config)
    ledger = workdir / "physical_requests.jsonl"
    cache_id = c.read(workdir / "session.json")["cache_task_id"]
    error = None
    try:
        while True:
            state, doc = c.current(job)
            if state["position"] == len(doc["items"]):
                break
            turn = f"q_{state['position'] + 1:04d}"
            def checker(payload):
                if smoke:
                    return _synthetic_checker(payload)
                if not checker_command:
                    raise ValueError("An independent checker_command is required for real gated data")
                return _auxiliary(checker_command, payload, workdir / "auxiliary/checker" / turn,
                                  ledger, "operation_checker", turn, 180)
            decision = await asyncio.to_thread(gating.route, job, checker)
            if decision.get("pending"):
                raise RuntimeError(decision["error"])
            if decision.get("skipped"):
                continue
            release = await asyncio.to_thread(c.next_turn, job)
            public = workdir / "released"
            rendered = natural.render(release, job / "public/observations", public,
                                      job / "public/workspace", observation_view="/observations")
            for filename in rendered["published_files"]:
                await sandbox.upload_file(public / filename, "/observations/" + filename)
            request_dir = workdir / "driver" / turn
            request_dir.mkdir(parents=True, exist_ok=True)
            state, _ = c.current(job)
            request = {"schema_version": 1, "request_id": release["request_id"],
                       "resume_session_id": state["runtime_id"], "cache_task_id": cache_id,
                       "session_state_path": "/workspace/harness/session.json",
                       "prompt": rendered["prompt"],
                       "attachments": ["/observations/" + f for f in rendered["published_files"]],
                       "image_output": "/workspace/" + rendered["image_output"] if rendered["image_output"] else None,
                       "model": model, "effort": effort, "context_tokens": context_tokens,
                       "max_output_tokens": max_output_tokens, "timeout_policy": timeout_policy.default_policy()}
            request_file, response_file = request_dir / "request.json", request_dir / "response.json"
            if request_file.exists():
                saved_request = c.read(request_file)
                expected_request = dict(request)
                expected_request["resume_session_id"] = saved_request.get("resume_session_id")
                if saved_request != expected_request:
                    raise ValueError("An already released request changed")
                request = saved_request
            if not request_file.exists():
                c.put(request_file, request, exclusive=True)
            remote_request = f"/workspace/input/{turn}.json"
            remote_response = f"/workspace/harness/{turn}.response.json"
            if not response_file.exists():
                started = request_dir / "started.json"
                if started.exists():
                    # Reconcile a saved response from the SAME live sandbox only.
                    # This never sends another model request.
                    try:
                        await sandbox.download_file(remote_response, response_file)
                    except Exception:
                        raise RuntimeError("Prior driver outcome unknown; no automatic resend") from None
                else:
                    await sandbox.upload_file(request_file, remote_request)
                    c.put(started, {"utc": c.now(), "request_id": request["request_id"]}, exclusive=True)
                    if not smoke:
                        accounting.mark_unknown(ledger, "answer:" + request["request_id"], "sut")
                    result = await sandbox.exec(shlex.join(driver_command + ["--request", remote_request, "--response", remote_response]),
                                                cwd="/workspace", env=api_env or {}, timeout_sec=780)
                    (request_dir / "stdout.log").write_text(result.stdout or "")
                    (request_dir / "stderr.log").write_text(result.stderr or "")
                    if result.return_code:
                        raise RuntimeError(f"Driver exited with {result.return_code}; see private stderr.log")
                    await sandbox.download_file(remote_response, response_file)
            response = c.read(response_file)
            if response.get("physical_requests"):
                accounting.append_requests(ledger, response["physical_requests"], "sut", turn)
                accounting.resolve_unknown(ledger, "answer:" + request["request_id"])
            elif not smoke:
                accounting.mark_unknown(ledger, "answer:" + request["request_id"], "sut", "usage_unreported")
            if response.get("request_id") != request["request_id"]:
                raise ValueError("Driver returned the wrong request identity")
            if not smoke and response.get("synthetic") is True:
                raise ValueError("A synthetic response cannot be used as a real answer")
            for field in ("model", "effort", "context_tokens", "max_output_tokens", "cache_task_id"):
                if response.get(field) != request[field]:
                    raise ValueError(f"Driver did not confirm requested {field}")
            if response.get("terminal") is not True or response.get("quiescent") is not True or not response.get("native_turn_id"):
                raise ValueError("Driver did not prove a terminal, quiescent native turn")
            if not smoke and not response.get("native_events"):
                raise ValueError("Real adapters must retain authoritative native_events")
            if response.get("status") not in {"completed", "task_failure"}:
                raise RuntimeError(response.get("error") or "Infrastructure outcome remains pending")
            metadata = None
            if not smoke:
                metadata = timeout_policy.validate_metadata(request["timeout_policy"], response)
                if metadata["reminder_sent"] and response.get("reminder_admitted_to_active_turn") is not True:
                    raise ValueError("Unverified reminder delivery remains pending")
            if response.get("status") == "task_failure" and (metadata is None or metadata["outcome"] != "timed_out"):
                raise ValueError("Only an evidence-verified timeout can be submitted as a driver task_failure")
            events_file = request_dir / "native_events.jsonl"
            events = response.get("native_events") or [{"session_id": response["session_id"], "native_turn_id": response["native_turn_id"]}]
            if not smoke:
                terminal = [e for e in events if e.get("type") == "turn_terminal"
                            and e.get("session_id") == response["session_id"]
                            and e.get("turn_id") == response["native_turn_id"]
                            and e.get("status") == response["status"] and e.get("quiescent") is True]
                if len(terminal) != 1:
                    raise ValueError("Require exactly one normalized terminal event bound to the native session and turn")
            # The adapter's response must agree with every native session event.
            from .vendor.native import session_id
            native_text = "".join(json.dumps(e) + "\n" for e in events)
            session_id("generic", native_text, expected=response["session_id"])
            events_file.write_text(native_text)
            c.bind_runtime(job, events_file, "generic")
            if response["status"] == "task_failure":
                c.fail_task(job, turn, timeout_policy.FAILURE_REASON, metadata)
                continue
            if not isinstance(response.get("text"), str):
                raise ValueError("Completed response requires text, even when blank")
            outbox = job / "public/workspace/outbox" / turn
            outbox.mkdir(parents=True, exist_ok=True)
            images = []
            if request["image_output"]:
                # A demonstrably absent required PNG is a task format failure;
                # a transport failure while retrieving it remains infrastructure.
                exists = await sandbox.exec("test -f " + shlex.quote(request["image_output"]), timeout_sec=10)
                if exists.return_code == 0:
                    await sandbox.download_file(request["image_output"], outbox / "guidance.png")
                    images = ["guidance.png"]
                elif exists.return_code != 1:
                    raise RuntimeError("Could not determine whether native image output exists")
            answer_file = outbox / "answer.json"
            answer = {"question_id": release["question_id"], "text": response["text"], "images": images}
            if answer_file.exists() and c.read(answer_file) != answer:
                raise ValueError("Saved answer changed")
            if not answer_file.exists():
                c.put(answer_file, answer, exclusive=True)
            c.submit(job, turn, answer_file, metadata)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        c.put(workdir / "pending.json", {"error": error, "recorded_utc": c.now()})
    # Freeze the blind grading exchange once the trajectory is answered. A
    # partial prefix must not be exported twice with different anonymous IDs.
    state, doc = c.current(job)
    exchange = workdir / f"grading_prefix_{state['position']:04d}"
    try:
        if state["position"] != len(doc["items"]):
            raise RuntimeError("Answer trajectory incomplete; immutable prefix retained for later grading")
        if not exchange.exists():
            c.export_grading(job, exchange)
        cases = [json.loads(line) for line in (exchange / "judge/cases.jsonl").read_text().splitlines() if line]
        result_file = exchange / "results.jsonl"
        if not result_file.exists():
            if not smoke and not grader_command and cases:
                raise RuntimeError("Final grading pending: configure independent grader_command")
            results = []
            for case in cases:
                results.append(_synthetic_grade(case, exchange / "judge") if smoke else await asyncio.to_thread(
                    _auxiliary, grader_command, {"case": case, "image_root": str(exchange / "judge")},
                    workdir / "auxiliary/grader" / case["case_id"], ledger, "final_grader", case["case_id"], 300))
            result_file.write_text("".join(json.dumps(r) + "\n" for r in results))
        c.import_grading(exchange, result_file)
    except Exception as exc:
        error = error or f"{type(exc).__name__}: {exc}"
    report = c.report(workdir / "plan.json", [job])
    c.put(workdir / "report.json", {"synthetic": smoke, **report})
    rows = report["rows"]
    scored = sum(row["score"] is not None for row in rows)
    expected = len(doc["items"])
    complete = state["position"] == expected and scored == expected and error is None
    usage = accounting.summarize(ledger, synthetic=smoke)
    summary = {"schema_version": 1, "status": "complete" if complete else "infrastructure_pending",
               "smoke": smoke, "protocol_valid": complete, "benchmark_score": None,
               "coverage": {"expected": expected, "observed": scored, "complete": complete,
                            "committed": len(rows), "asked": sum(row["asked"] for row in rows),
                            "gated_zero": sum(not row["asked"] for row in rows), "ungraded": len(rows) - scored},
               "usage": usage, "harness": harness, "model": model, "session_id": state["runtime_id"],
               "cache_task_id": cache_id, "error": error}
    if complete and not smoke:
        summary["benchmark_score"] = report["metrics"]["equal_domain_mean"]
    c.put(workdir / "summary.json", summary)
    return summary
