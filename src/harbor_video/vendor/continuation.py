"""Explicit, audited reuse of complete historical trajectories; never native resume."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import json

from .timeout_policy import validate_policy

SCHEMA = "authorized_completed_trajectory_continuation_v1"
_FIELDS = {"schema", "cohort_id", "user_authorized", "current_timeout_policy",
           "imported_completed_jobs"}
_ENTRY_FIELDS = {"job_id", "video_id", "source_suite", "source_job",
                 "source_timeout_policy", "committed_questions", "source_plan_id"}
_PREFIX_FIELDS = _ENTRY_FIELDS | {"source_committed_questions", "offline_recovered_turn", "offline_recovery_receipt"}
WARNING = ("Historical completed trajectories retain their original timeout policy. "
           "These results combine execution conditions and are not a homogeneous-policy experiment.")


def manifest(plan):
    """Require an explicit bounded authorization; ordinary suites remain strict."""
    value = plan.get("continuation")
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) not in (_FIELDS, _FIELDS | {"imported_prefix_jobs"}) or value["schema"] != SCHEMA
            or value["user_authorized"] is not True
            or not isinstance(value["cohort_id"], str) or not value["cohort_id"].strip()):
        raise ValueError("Invalid authorized historical continuation manifest")
    validate_policy(value["current_timeout_policy"], plan["condition"]["wall_seconds_per_question"])
    complete_entries = value["imported_completed_jobs"]
    prefix_entries = value.get("imported_prefix_jobs", [])
    if not isinstance(complete_entries, list) or not isinstance(prefix_entries, list):
        raise ValueError("Continuation imports must be a frozen list")
    entries = complete_entries + prefix_entries
    job_ids = set(); video_ids = set()
    inventory = {doc["video"]["id"] for doc in plan["videos"]}
    for entry in entries:
        expected_fields = _PREFIX_FIELDS if entry in prefix_entries else _ENTRY_FIELDS
        if (not isinstance(entry, dict) or set(entry) != expected_fields
                or any(not isinstance(entry[key], str) or not entry[key].strip()
                       for key in ("job_id", "video_id", "source_suite", "source_job", "source_plan_id"))
                or type(entry["committed_questions"]) is not int or entry["committed_questions"] <= 0
                or entry["job_id"] in job_ids or entry["video_id"] in video_ids
                or entry["video_id"] not in inventory):
            raise ValueError("Invalid or duplicate completed trajectory import")
        suite = Path(entry["source_suite"]); job = Path(entry["source_job"])
        if (not suite.is_absolute() or not job.is_absolute()
                or not job.resolve().is_relative_to(suite.resolve())):
            raise ValueError("Historical source job must be inside its absolute source suite")
        if entry["source_timeout_policy"] is not None:
            # Historical policy objects may predate the current policy schema. Retain
            # their exact value rather than normalizing them to the current policy.
            if not isinstance(entry["source_timeout_policy"], dict):
                raise ValueError("Historical timeout policy must be an object or null")
        if entry in prefix_entries:
            count = entry["source_committed_questions"]
            if (type(count) is not int or count < 1 or entry["committed_questions"] != count + 1
                    or entry["offline_recovered_turn"] != f"q_{count+1:04d}"
                    or not isinstance(entry["offline_recovery_receipt"], str)
                    or not Path(entry["offline_recovery_receipt"]).is_absolute()):
                raise ValueError("Invalid bounded historical prefix recovery")
        job_ids.add(entry["job_id"]); video_ids.add(entry["video_id"])
    if entries and plan.get("evaluation_mode", "single") != "single":
        raise ValueError("Only complete single-video trajectories may be imported")
    return deepcopy(value)


def _read(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Historical evidence must be a regular file")
    return json.loads(path.read_text())


def _complete_records(job, state, doc):
    count = len(doc["items"])
    if (type(state.get("position")) is not int or state["position"] != count
            or state.get("staged") is not None or state.get("bound_turn") is not None):
        raise ValueError("Only a fully committed historical trajectory may be imported")
    root = Path(job) / "private/commits"
    expected = {f"q_{index+1:04d}" for index in range(count)}
    if not root.is_dir() or {p.name for p in root.iterdir() if p.is_dir()} != expected:
        raise ValueError("Historical commit inventory is incomplete or has extra turns")
    for index, question in enumerate(doc["items"]):
        turn = f"q_{index+1:04d}"; directory = root / turn
        record = _read(directory / "record.json")
        if (record.get("question_id") != question["id"] or record.get("turn_id") != turn
                or record.get("status") not in {"pending", "graded", "task_failure"}):
            raise ValueError("Historical committed question identity changed")
        for name in record.get("images", []):
            if not isinstance(name, str) or Path(name).name != name:
                raise ValueError("Historical visual answer is missing or unsafe")
            path = directory / name
            if path.is_symlink() or not path.is_file():
                raise ValueError("Historical visual answer is missing or unsafe")


def validate_completed_import(state, doc, plan, job=None):
    """Return the authorized original entry, or None for a current-policy job.

    Supplying the copied job directory additionally verifies its committed record
    and visual bytes against the unchanged source. New independent grades are allowed.
    """
    value = manifest(plan)
    if value is None:
        return None
    matches = [entry for entry in value["imported_completed_jobs"]
               if entry["job_id"] == state.get("job_id")]
    if not matches:
        return None
    entry = matches[0]; source = Path(entry["source_job"])
    original = _read(source / "private/state.json")
    original_doc = _read(source / "private/video.json")
    if (state.get("plan_id") != plan["plan_id"] or original.get("plan_id") != entry["source_plan_id"]
            or state.get("evaluation_mode", "single") != "single"
            or original.get("evaluation_mode", "single") != "single"
            or state.get("video_id") != entry["video_id"]
            or original.get("job_id") != entry["job_id"]
            or original.get("video_id") != entry["video_id"]
            or len(doc["items"]) != entry["committed_questions"]
            or doc != original_doc
            or state.get("timeout_policy") != entry["source_timeout_policy"]
            or original.get("timeout_policy") != entry["source_timeout_policy"]):
        raise ValueError("Historical continuation identity, policy or document changed")
    planned = [d for d in plan["videos"] if d["video"]["id"] == entry["video_id"]]
    if len(planned) != 1 or planned[0] != doc:
        raise ValueError("Historical questions differ from the frozen continuation plan")
    for key in ("agent", "condition", "runtime_id", "position", "operation_map"):
        if state.get(key) != original.get(key):
            raise ValueError("Historical execution configuration or progress changed")
    if state.get("condition") != plan["condition"]:
        raise ValueError("Historical condition differs from the continuation plan")
    _complete_records(source, original, original_doc)
    if job is not None:
        _complete_records(job, state, doc)
        for index in range(len(doc["items"])):
            turn = f"q_{index+1:04d}"
            source_dir = source / "private/commits" / turn
            target_dir = Path(job) / "private/commits" / turn
            record = _read(source_dir / "record.json")
            for name in ["record.json", *record.get("images", [])]:
                if (source_dir / name).read_bytes() != (target_dir / name).read_bytes():
                    raise ValueError("Imported committed answer bytes changed")
    return deepcopy(entry)


def validate_imported_prefix(state, doc, plan, job=None):
    """Authorize one preserved native session plus one offline recovered response."""
    value = manifest(plan)
    if value is None:
        return None
    matches = [entry for entry in value.get("imported_prefix_jobs", [])
               if entry["job_id"] == state.get("job_id")]
    if not matches:
        return None
    entry = matches[0]; source = Path(entry["source_job"])
    original = _read(source / "private/state.json")
    original_doc = _read(source / "private/video.json")
    planned = [d for d in plan["videos"] if d["video"]["id"] == entry["video_id"]]
    if (state.get("plan_id") != plan["plan_id"] or original.get("plan_id") != entry["source_plan_id"]
            or state.get("evaluation_mode", "single") != "single"
            or original.get("evaluation_mode", "single") != "single"
            or state.get("video_id") != entry["video_id"]
            or original.get("job_id") != entry["job_id"]
            or original.get("video_id") != entry["video_id"]
            or original.get("position") != entry["source_committed_questions"]
            or type(state.get("position")) is not int or state["position"] < entry["committed_questions"]
            or state["position"] > len(doc["items"]) or doc != original_doc
            or len(planned) != 1 or planned[0] != doc
            or state.get("timeout_policy") != value["current_timeout_policy"]
            or original.get("timeout_policy") != entry["source_timeout_policy"]):
        raise ValueError("Historical prefix identity, policy or progress changed")
    for key in ("agent", "condition", "runtime_id", "operation_map"):
        if state.get(key) != original.get(key):
            raise ValueError("Historical prefix native session or execution configuration changed")
    if not state.get("runtime_id") or state.get("condition") != plan["condition"]:
        raise ValueError("Historical prefix requires the original bound native session")
    receipt = _read(entry["offline_recovery_receipt"])
    turn = entry["offline_recovered_turn"]
    question = doc["items"][entry["committed_questions"]-1]
    if (receipt.get("schema") != "authorized_offline_commit_recovery_v1"
            or receipt.get("user_authorized") is not True
            or receipt.get("job_id") != entry["job_id"] or receipt.get("turn_id") != turn
            or receipt.get("question_id") != question["id"]):
        raise ValueError("Missing exact authorized offline response recovery receipt")
    response = _read(receipt["source_response"])
    recovered_path = Path(receipt["committed_record"])
    recovered = _read(recovered_path)
    if (response.get("status") != "completed"
            or recovered.get("question_id") != question["id"] or recovered.get("turn_id") != turn
            or recovered.get("runtime_id") != state["runtime_id"]
            or response.get("answer_text") != recovered.get("answer_text")
            or not isinstance(response.get("answer_text"), str)):
        raise ValueError("Offline recovered response does not match the committed native answer")
    for index in range(entry["source_committed_questions"]):
        old_turn = f"q_{index+1:04d}"
        source_dir = source / "private/commits" / old_turn
        record = _read(source_dir / "record.json")
        if record.get("question_id") != doc["items"][index]["id"] or record.get("turn_id") != old_turn:
            raise ValueError("Historical prefix committed question changed")
        if job is not None:
            target_dir = Path(job) / "private/commits" / old_turn
            for name in ["record.json", *record.get("images", [])]:
                if (source_dir / name).read_bytes() != (target_dir / name).read_bytes():
                    raise ValueError("Historical prefix answer bytes changed")
    if job is not None:
        target = Path(job) / "private/commits" / turn / "record.json"
        if target.read_bytes() != recovered_path.read_bytes():
            raise ValueError("Offline recovered committed record changed")
    return deepcopy(entry)


def cohort(value):
    """Stable cross-condition authorization identity, without condition-local imports."""
    if value is None:
        return None
    return {key: deepcopy(value[key]) for key in
            ("schema", "cohort_id", "user_authorized", "current_timeout_policy")}


def origin(entry):
    return ({"kind": "historical_completed_import", **deepcopy(entry)} if entry is not None
            else {"kind": "current_execution"})


def prefix_origin(entry):
    return {"kind": "historical_prefix_import", **deepcopy(entry)}


def report_fields(value, trajectories):
    """Record the policy mixture explicitly, including when only history is present."""
    policies = []
    for trajectory in trajectories:
        for policy in trajectory.get("timeout_policy_history", [trajectory["timeout_policy"]]):
            if policy not in policies:
                policies.append(deepcopy(policy))
    mixed = value is not None and any(p != value["current_timeout_policy"] for p in policies)
    return {"continuation": deepcopy(value), "timeout_policy_history": policies,
            "mixed_timeout_policies": mixed,
            "execution_condition_warning": WARNING if mixed else None}


def comparison_authorization(single, chain):
    """Permit a policy mismatch only under the same explicit bounded continuation."""
    first = single.get("continuation"); second = chain.get("continuation")
    if first is None and second is None:
        return None
    # Reports retain plans' validated manifests. Validate again before comparing
    # saved reports rather than trusting a cohort_id string by itself.
    for value, report in ((first, single), (second, chain)):
        inventory = report["question_inventory"]
        videos = [{"video": {"id": vid}} for vid in sorted({q["video_id"] for q in inventory.values()})]
        manifest({"continuation": value, "videos": videos, "condition": report["condition"],
                  "evaluation_mode": report["evaluation_mode"]})
    if first is None or second is None or cohort(first) != cohort(second):
        raise ValueError("Comparison requires the same authorized continuation cohort")
    if (single.get("timeout_policy") != first["current_timeout_policy"]
            or chain.get("timeout_policy") != second["current_timeout_policy"]):
        raise ValueError("Comparison continuation current timeout policy changed")
    return cohort(first)


def validate_report_row(report, row):
    """A heterogeneous pair must identify the exact authorized historical job."""
    value = report.get("continuation")
    if value is None:
        return
    if "timeout_policy" not in row:
        raise ValueError("Continuation row omitted its actual timeout policy")
    entry = row.get("execution_origin")
    if not isinstance(entry, dict):
        raise ValueError("Continuation row omitted its execution origin")
    if entry.get("kind") == "current_execution":
        if entry != {"kind": "current_execution"} or row.get("timeout_policy") != value["current_timeout_policy"]:
            raise ValueError("Current execution row has a different timeout policy")
        return
    match = [item for item in value["imported_completed_jobs"] if entry == origin(item)]
    match += [item for item in value.get("imported_prefix_jobs", []) if entry == prefix_origin(item)
              and isinstance(row.get("turn_id"),str)
              and row["turn_id"] in {f"q_{i+1:04d}" for i in range(item["committed_questions"])}]
    if (len(match) != 1 or row.get("video_id") != match[0]["video_id"]
            or row.get("timeout_policy") != match[0]["source_timeout_policy"]):
        raise ValueError("Historical report row is not an authorized completed import")
