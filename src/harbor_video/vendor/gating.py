"""Private semantic operation routing; never expose this material to the tested agent."""
from __future__ import annotations
from pathlib import Path
from . import controller as c


def enabled(state):
    return state.get("condition", {}).get("scoring") == "operation_gated"


def _group(job, state, doc, index):
    """Bind all sibling operations to the same video's earlier committed answer."""
    q = doc["items"][index]
    mapping = state.get("operation_map")
    if mapping is None:
        plan = c.read(state["plan"])
        if plan.get("plan_id") != state["plan_id"]:
            raise ValueError("Operation map plan identity changed")
        mapping = plan.get("operation_map")
    if not isinstance(mapping, dict):
        raise ValueError("A frozen operation map is required")
    selected = mapping.get(q["id"])
    if not isinstance(selected, dict):
        raise ValueError("Fine question has no frozen parent operation")
    parent_id = selected.get("coarse_id")
    matches = [(i, item) for i, item in enumerate(doc["items"]) if item["id"] == parent_id]
    if len(matches) != 1:
        raise ValueError("Frozen parent is not in this trajectory")
    parent_index, parent = matches[0]
    video = c.question_context(doc, index)["video"]["id"]
    if parent["kind"] != "coarse" or parent_index >= index or c.question_context(doc, parent_index)["video"]["id"] != video:
        raise ValueError("Parent must be an earlier coarse question in the same video")
    operations = []
    for child_index, child in enumerate(doc["items"]):
        row = mapping.get(child["id"])
        if child["kind"] != "fine" or not isinstance(row, dict) or row.get("coarse_id") != parent_id:
            continue
        if child_index <= parent_index or c.question_context(doc, child_index)["video"]["id"] != video:
            raise ValueError("Sibling operation crosses its parent video or ordering")
        operation = row.get("operation")
        if not isinstance(operation, str) or not operation.strip():
            raise ValueError("Frozen operation must be nonempty text")
        operations.append({"operation_id": f"operation_{len(operations)+1:03d}",
                           "question_id": child["id"], "operation": operation})
    turn = f"q_{parent_index+1:04d}"
    path = Path(job) / "private/commits" / turn / "record.json"
    if not path.exists():
        raise ValueError("Parent coarse answer has not been committed")
    record = c.read(path)
    if (record.get("question_id") != parent_id or record.get("turn_id") != turn or
            record.get("attempted") is not True or record.get("status") not in {"pending", "graded", "task_failure"} or
            not isinstance(record.get("committed_utc"), str) or not record["committed_utc"].strip() or
            not isinstance(record.get("runtime_id"), str) or not record["runtime_id"].strip() or
            record["runtime_id"] != state.get("runtime_id") or not isinstance(record.get("answer_text"), str)):
        raise ValueError("Parent coarse commitment is not actual completed answer evidence")
    binding = {"plan_id": state["plan_id"], "coarse_id": parent_id, "coarse_turn_id": turn,
               "answer_text": record["answer_text"], "operations": operations}
    payload = {"answer_text": binding["answer_text"],
               "operations": [{k: row[k] for k in ("operation_id", "operation")} for row in operations]}
    return binding, payload, Path(job) / "private/gates" / parent_id


def validate_result(payload, result):
    """Reject incomplete, uncertain, instruction-echo, or unsupported judgments."""
    if not isinstance(result, dict) or set(result) != {"judgments"} or not isinstance(result["judgments"], list):
        raise ValueError("Presence response must contain only a judgments list")
    expected = [row["operation_id"] for row in payload["operations"]]
    normalized = {}
    for row in result["judgments"]:
        if not isinstance(row, dict) or set(row) != {"operation_id", "present", "support_quote", "reason"}:
            raise ValueError("Presence judgment schema is invalid")
        identity = row["operation_id"]
        if not isinstance(identity, str) or identity not in expected or identity in normalized:
            raise ValueError("Presence response has unknown or duplicate operations")
        if type(row["present"]) is not bool:
            raise ValueError("Uncertain presence must remain pending")
        if not isinstance(row["reason"], str) or not row["reason"].strip() or not isinstance(row["support_quote"], str):
            raise ValueError("Presence judgment needs textual reason and support quote")
        quote = row["support_quote"]
        if row["present"] and (not quote.strip() or quote not in payload["answer_text"]):
            raise ValueError("Positive support must quote the exact actual coarse answer")
        if not row["present"] and quote and quote not in payload["answer_text"]:
            raise ValueError("Support quote is not from the actual coarse answer")
        normalized[identity] = dict(row)
    if set(normalized) != set(expected):
        raise ValueError("Presence response must cover every operation exactly once")
    return {"judgments": [normalized[identity] for identity in expected]}


def _read_bound(directory, binding, payload):
    for name, expected in (("binding.json", binding), ("request.json", payload)):
        path = directory / name
        if not path.exists() or c.read(path) != expected:
            raise ValueError("Private gate binding differs from the committed coarse answer or frozen map")


def cached_decision(job, state=None, doc=None, index=None):
    """Read and revalidate private evidence; direct controller calls cannot bypass it."""
    if state is None or doc is None:
        state, doc = c.current(job)
    if index is None:
        index = state["position"]
    binding, payload, directory = _group(job, state, doc, index)
    _read_bound(directory, binding, payload)
    path = directory / "result.json"
    if not path.exists():
        raise ValueError("Operation presence is pending")
    result = validate_result(payload, c.read(path))
    fine_id = doc["items"][index]["id"]
    operation = next(row for row in binding["operations"] if row["question_id"] == fine_id)
    judgment = next(row for row in result["judgments"] if row["operation_id"] == operation["operation_id"])
    return {"coarse_id": binding["coarse_id"], "coarse_turn_id": binding["coarse_turn_id"],
            "fine_id": fine_id, "operation_id": operation["operation_id"], "operation": operation["operation"],
            "parent_answer_text": binding["answer_text"], **judgment,
            "request_file": str((directory / "request.json").relative_to(Path(job))),
            "result_file": str(path.relative_to(Path(job)))}


def require_positive(job, state, doc, index):
    if not enabled(state) or doc["items"][index]["kind"] != "fine":
        return None
    decision = cached_decision(job, state, doc, index)
    if decision["present"] is not True:
        raise ValueError("Omitted operation must be skipped without releasing a tested-agent turn")
    return decision


def route(job, checker):
    """Route one current question, committing a zero without release for absent operations.

    checker receives only actual answer_text and anonymous ordered operations. Its
    response has one {operation_id,present,support_quote,reason} judgment per item.
    An invalid or failed response remains privately pending until explicit repair;
    repeated calls never silently initiate a second inference.
    """
    job = Path(job).resolve()
    try:
        with c.locked(job):
            state, doc = c.current(job)
            index = state["position"]
            if index == len(doc["items"]):
                return {"allowed": False, "skipped": False, "complete": True,
                        "event": "chain_complete" if "chain_videos" in doc else "video_complete"}
            q = doc["items"][index]
            base = {"question_id": q["id"], "turn_id": f"q_{index+1:04d}"}
            if not enabled(state) or q["kind"] == "coarse":
                return {**base, "allowed": True, "skipped": False}
            binding, payload, directory = _group(job, state, doc, index)
            if directory.exists():
                _read_bound(directory, binding, payload)
            else:
                directory.mkdir(parents=True)
                c.put(directory / "binding.json", binding, exclusive=True)
                c.put(directory / "request.json", payload, exclusive=True)
            if (directory / "pending.json").exists():
                return {**base, "allowed": False, "skipped": False, "pending": True,
                        "error": c.read(directory / "pending.json")["error"]}
            if not (directory / "result.json").exists():
                # A confirmed blank completed response has no textual operation.
                # This is a structural absence, not a keyword or model heuristic.
                blank = not payload["answer_text"].strip()
                if not blank and (directory / "attempt_started.json").exists():
                    return {**base, "allowed": False, "skipped": False, "pending": True,
                            "error": "Presence inference was interrupted; explicit recovery is required"}
                if not blank:
                    c.put(directory / "attempt_started.json", {"started_utc": c.now()}, exclusive=True)
                try:
                    raw = ({"judgments": [{"operation_id": row["operation_id"], "present": False,
                                            "support_quote": "", "reason": "The committed coarse response contains no text."}
                                           for row in payload["operations"]]} if blank else checker(payload))
                    c.put(directory / "raw_result.json", raw, exclusive=True)
                    result = validate_result(payload, raw)
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    c.put(directory / "pending.json", {"error": error, "recorded_utc": c.now()}, exclusive=True)
                    c.log(job, "operation_gate_pending", question_id=q["id"], error=error)
                    return {**base, "allowed": False, "skipped": False, "pending": True, "error": error}
                c.put(directory / "result.json", result, exclusive=True)
                c.log(job, "operation_gate_resolved", coarse_id=binding["coarse_id"],
                      operations=len(result["judgments"]), deterministic_blank=blank)
            decision = cached_decision(job, state, doc, index)
            if decision["present"]:
                return {**base, "allowed": True, "skipped": False, "gate": decision}
        committed = c.skip_omitted(job, decision)
        return {**base, "allowed": False, "skipped": True, "gate": decision, **committed}
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return {"allowed": False, "skipped": False, "pending": True,
                "error": f"{type(exc).__name__}: {exc}"}
