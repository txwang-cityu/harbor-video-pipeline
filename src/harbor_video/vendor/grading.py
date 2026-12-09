"""Provider-neutral, anonymous grading exchange. No model calls or media reads.

make_case returns (public_request, private_mapping). Invalid judge output raises
ValueError; callers must preserve pending/null rather than manufacture a zero.
A valid task attempt that fails to submit a required answer is task_failure/0.
"""
from __future__ import annotations

import copy
import json
import math
import random
import uuid
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping

_CREDITS = (0, 0.5, 1)
_SEMANTIC_FIELDS = (
    "accepted_equivalents_and_ignored_details",
    "functional_equivalence_notes",
    "semantic_tolerances",
)
_STATUSES = {"graded", "task_failure", "pending", "infrastructure_error"}


def _nonempty(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise ValueError(f"{label} must be a finite number") from None
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


def _points(question: Mapping[str, Any]) -> list[dict[str, Any]]:
    key = "rubric" if question.get("kind") == "coarse" else "criteria"
    points = question.get(key)
    if not isinstance(points, list) or not points:
        raise ValueError(f"{key} must be a nonempty list")
    result, seen = [], set()
    for point in points:
        if not isinstance(point, Mapping):
            raise ValueError("each criterion must be an object")
        cid = _nonempty(point.get("criterion_id"), "criterion_id")
        if cid in seen:
            raise ValueError(f"duplicate criterion_id: {cid}")
        seen.add(cid)
        weight = _number(point.get("weight", 1), "weight")
        if weight <= 0:
            raise ValueError("criterion weight must be positive")
        result.append({"criterion_id": cid,
                       "statement": _nonempty(point.get("statement"), "statement"),
                       "weight": weight})
    return result


def _evidence(question: Mapping[str, Any]) -> list[dict[str, Any]]:
    segments = question.get("evidence_segments", [])
    if not isinstance(segments, list):
        raise ValueError("evidence_segments must be a list")
    result = []
    for segment in segments:
        if not isinstance(segment, Mapping):
            raise ValueError("each evidence segment must be an object")
        # Accept common dataset spellings, export only canonical fields.
        start = _number(segment.get("start_s", segment.get("start")), "start_s")
        end = _number(segment.get("end_s", segment.get("end")), "end_s")
        if start < 0 or end < start:
            raise ValueError("evidence segment must satisfy 0 <= start_s <= end_s")
        clean = {"start_s": start, "end_s": end}
        if "description" in segment:
            clean["description"] = _nonempty(segment["description"], "description")
        result.append(clean)
    return result


def make_case(goal: str, question: Mapping[str, Any], answer_text: str,
              image_refs: Mapping[str, str] | None = None
              ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Construct one independent anonymous question and its private identity map.

    image_refs for fine questions must contain input/reference/submitted neutral
    relative PNG paths. The caller attaches those images to a vision-capable
    judge; this module never opens them. Missing required submitted imagery is a
    task failure handled by the controller, not a judge case.
    """
    goal = _nonempty(goal, "goal")
    if not isinstance(question, Mapping):
        raise ValueError("question must be an object")
    qid = _nonempty(question.get("id"), "question.id")
    kind = question.get("kind")
    if kind not in ("coarse", "fine"):
        raise ValueError("question.kind must be coarse or fine")
    if not isinstance(answer_text, str):
        raise ValueError("answer_text must be a string")
    points = _points(question)
    case_id = str(uuid.uuid4())
    request = {
        "schema_version": "1.0",
        "case_id": case_id,
        "kind": kind,
        "goal": goal,
        "question": _nonempty(question.get("question"), "question.question"),
        "reference_answer": _nonempty(question.get("reference_answer"), "reference_answer"),
        "answer_text": answer_text,
        "criteria": [],
        "evidence_segments": _evidence(question),
    }
    private = {"case_id": case_id, "question_id": qid, "criterion_map": {}}
    for point in points:
        anonymous_id = str(uuid.uuid4())
        request["criteria"].append({"criterion_id": anonymous_id,
                                    "statement": point["statement"],
                                    "weight": point["weight"]})
        private["criterion_map"][anonymous_id] = point["criterion_id"]
    for field in _SEMANTIC_FIELDS:
        if field in question:
            request[field] = copy.deepcopy(question[field])
    if kind == "fine":
        if not isinstance(image_refs, Mapping) or set(image_refs) != {"input", "reference", "submitted"}:
            raise ValueError("fine cases require input/reference/submitted PNG references")
        images = {}
        for role, value in image_refs.items():
            value = _nonempty(value, f"image_refs.{role}")
            path = PurePosixPath(value)
            if (path.is_absolute() or ".." in path.parts or ":" in value or "\\" in value
                    or path.suffix.lower() != ".png" or qid in value):
                raise ValueError("images must use neutral relative PNG paths without original question IDs")
            images[role] = value
        request["images"] = images
    return request, private


def export_cases(cases: Iterable[tuple[Mapping[str, Any], Mapping[str, Any]]],
                 public_path: str | Path, private_path: str | Path
                 ) -> dict[str, Any]:
    """Write shuffled public JSONL and a separate private JSONL identity mapping.

    Files are exclusive-created, so an existing exchange is never overwritten.
    File permissions are not an isolation boundary; keep the private file out of
    the judge context and use separate storage/access controls as needed.
    """
    pairs = list(cases)
    public_path, private_path = Path(public_path), Path(private_path)
    if public_path.resolve() == private_path.resolve():
        raise ValueError("public and private output paths must differ")
    seen_cases, seen_questions = set(), set()
    for request, private in pairs:
        cid = request.get("case_id")
        if not cid or private.get("case_id") != cid or cid in seen_cases:
            raise ValueError("case IDs must be unique and match private mappings")
        qid = _nonempty(private.get("question_id"), "private question_id")
        if qid in seen_questions:
            raise ValueError("each export may contain a question only once")
        ids = [point["criterion_id"] for point in request.get("criteria", [])]
        if len(ids) != len(set(ids)) or set(ids) != set(private.get("criterion_map", {})):
            raise ValueError("private criterion map must exactly cover request criteria")
        seen_cases.add(cid)
        seen_questions.add(qid)
    random.SystemRandom().shuffle(pairs)
    # Serialize before creating either output to avoid partial exports on bad data.
    public_text = "".join(json.dumps(pair[0], ensure_ascii=False) + "\n" for pair in pairs)
    private_text = "".join(json.dumps(pair[1], ensure_ascii=False) + "\n" for pair in pairs)
    public_path.parent.mkdir(parents=True, exist_ok=True)
    private_path.parent.mkdir(parents=True, exist_ok=True)
    if public_path.exists() or private_path.exists():
        raise FileExistsError("exchange output already exists")
    with private_path.open("x", encoding="utf-8") as handle:
        handle.write(private_text)
    try:
        with public_path.open("x", encoding="utf-8") as handle:
            handle.write(public_text)
    except BaseException:
        private_path.unlink(missing_ok=True)
        raise
    return {"case_count": len(pairs), "public_path": str(public_path), "private_path": str(private_path)}


def validate_result(request: Mapping[str, Any], result: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one complete judge result and compute its additive item score.

    Structural validation cannot establish whether a visual description is true;
    the independent vision judge must actually inspect the supplied images.
    Invalid or incomplete output raises ValueError and must remain pending/null.
    """
    if not isinstance(result, Mapping) or result.get("case_id") != request.get("case_id"):
        raise ValueError("judge result must contain the exact requested case_id")
    if request.get("kind") not in ("coarse", "fine"):
        raise ValueError("request kind must be coarse or fine")
    points = request.get("criteria")
    if not isinstance(points, list) or not points:
        raise ValueError("request must contain nonempty criteria")
    expected = {point["criterion_id"]: point for point in points}
    if len(expected) != len(points):
        raise ValueError("request contains duplicate criterion IDs")
    rows = result.get("criteria")
    if not isinstance(rows, list):
        raise ValueError("judge criteria must be a list")
    seen, clean = set(), []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("each judge criterion must be an object")
        cid = _nonempty(row.get("criterion_id"), "criterion_id")
        if cid not in expected or cid in seen:
            raise ValueError("judge result contains unknown or duplicate criterion IDs")
        seen.add(cid)
        credit = _number(row.get("credit"), "credit")
        if credit not in _CREDITS:
            raise ValueError("credit must be exactly 0, 0.5, or 1")
        value = {"criterion_id": cid, "credit": credit,
                 "reason": _nonempty(row.get("reason"), "reason")}
        if credit > 0 and request["kind"] == "coarse":
            quotes = row.get("quotes")
            if not isinstance(quotes, list) or not quotes:
                raise ValueError("positive coarse credit requires exact answer quotes")
            for quote in quotes:
                _nonempty(quote, "quote")
                if quote not in request.get("answer_text", ""):
                    raise ValueError("coarse quote is not an exact substring of answer_text")
            value["quotes"] = list(quotes)
        if credit > 0 and request["kind"] == "fine":
            if set(request.get("images", {})) != {"input", "reference", "submitted"}:
                raise ValueError("positive fine credit requires all three image references")
            value["visual_support"] = _nonempty(row.get("visual_support"), "visual_support")
        clean.append(value)
    if seen != set(expected):
        raise ValueError("judge result must cover every criterion exactly once")
    numerator, denominator = 0.0, 0.0
    for row in clean:
        weight = _number(expected[row["criterion_id"]].get("weight", 1), "weight")
        if weight <= 0:
            raise ValueError("criterion weight must be positive")
        numerator += row["credit"] * weight
        denominator += weight
    return {"case_id": request["case_id"], "criteria": clean, "score": numerator / denominator}


def validate_results(requests: Iterable[Mapping[str, Any]],
                     results: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Validate exact batch case coverage; never accept an omitted/extra case."""
    requests, results = list(requests), list(results)
    indexed = {request["case_id"]: request for request in requests}
    if len(indexed) != len(requests):
        raise ValueError("duplicate request case IDs")
    seen, normalized = set(), []
    for result in results:
        cid = result.get("case_id") if isinstance(result, Mapping) else None
        cid = _nonempty(cid, "case_id")
        if cid not in indexed or cid in seen:
            raise ValueError("unknown or duplicate result case ID")
        seen.add(cid)
        normalized.append(validate_result(indexed[cid], result))
    if seen != set(indexed):
        raise ValueError("judge batch must cover every case exactly once")
    return normalized


def _mean(values: Iterable[float]) -> float | None:
    values = list(values)
    return sum(values) / len(values) if values else None


def aggregate(rows: Iterable[Mapping[str, Any]],
              expected_questions: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Report normalized question scores without replacing missing data by zero.

    expected_questions: question_id -> {domain, video_id, kind}.
    rows: question_id, status (graded/task_failure/pending/infrastructure_error),
    score, optional answer_present and attempted booleans. Only explicit task
    failure contributes zero. The primary first averages questions per video, then
    videos per domain, then domains equally; other means are separately reported. A partial
    report averages available scores and exposes coverage; it is not complete.
    """
    expected = dict(expected_questions)
    for qid, meta in expected.items():
        _nonempty(qid, "expected question_id")
        if not isinstance(meta, Mapping):
            raise ValueError("expected question metadata must be an object")
        for field in ("domain", "video_id"):
            _nonempty(meta.get(field), field)
        if meta.get("kind") not in ("coarse", "fine"):
            raise ValueError("expected kind must be coarse or fine")
    indexed = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("each score row must be an object")
        qid = _nonempty(row.get("question_id"), "question_id")
        if qid not in expected or qid in indexed:
            raise ValueError("unknown or duplicate question_id in score rows")
        status = row.get("status")
        if status not in _STATUSES:
            raise ValueError("invalid score row status")
        score = row.get("score")
        if status == "graded":
            score = _number(score, "score")
            if not 0 <= score <= 1:
                raise ValueError("graded score must lie in [0, 1]")
        elif status == "task_failure":
            if score is not None and _number(score, "score") != 0:
                raise ValueError("explicit task failure must have score 0")
            score = 0.0
        elif score is not None:
            raise ValueError("pending/infrastructure_error score must be null")
        answer_present = row.get("answer_present", status == "graded")
        attempted = row.get("attempted", True)
        if not isinstance(answer_present, bool) or not isinstance(attempted, bool):
            raise ValueError("answer_present and attempted must be booleans")
        if answer_present and not attempted:
            raise ValueError("an answer requires an attempted question")
        indexed[qid] = {"status": status, "score": score,
                        "answer_present": answer_present, "attempted": attempted}

    def summarize(ids: list[str]) -> dict[str, Any]:
        domain_values, video_values = defaultdict(list), defaultdict(list)
        domain_expected, video_expected = Counter(), Counter()
        counts = Counter()
        values = []
        for qid in ids:
            meta, row = expected[qid], indexed.get(qid)
            domain, video = meta["domain"], (meta["domain"], meta["video_id"])
            domain_expected[domain] += 1
            video_expected[video] += 1
            if row is None:
                counts["missing"] += 1
                continue
            counts[row["status"]] += 1
            counts["attempted"] += row["attempted"]
            counts["answered"] += row["answer_present"]
            if row["score"] is not None:
                values.append(row["score"])
                domain_values[domain].append(row["score"])
                video_values[video].append(row["score"])
        videos = [{"domain": domain, "video_id": video_id, "expected": count,
                   "scored": len(video_values[(domain, video_id)]),
                   "mean": _mean(video_values[(domain, video_id)])}
                  for (domain, video_id), count in sorted(video_expected.items())]
        domains = []
        for domain, count in sorted(domain_expected.items()):
            group_videos = [video for video in videos if video["domain"] == domain]
            means = [video["mean"] for video in group_videos if video["mean"] is not None]
            domains.append({"domain": domain, "expected": count,
                            "scored": len(domain_values[domain]), "mean": _mean(means),
                            "expected_video_count": len(group_videos), "scored_video_count": len(means)})
        size = len(ids)
        ratio = lambda count: count / size if size else None
        resolved = counts["graded"] + counts["task_failure"]
        return {
            "equal_domain_mean": _mean(group["mean"] for group in domains if group["mean"] is not None),
            "equal_video_mean": _mean(group["mean"] for group in videos if group["mean"] is not None),
            "pooled_question_mean": _mean(values),
            "expected_question_count": size,
            "attempted_question_count": counts["attempted"],
            "answered_question_count": counts["answered"],
            "graded_question_count": counts["graded"],
            "task_failure_count": counts["task_failure"],
            "resolved_question_count": resolved,
            "missing_question_count": counts["missing"],
            "pending_question_count": counts["pending"],
            "infrastructure_error_count": counts["infrastructure_error"],
            "attempt_coverage": ratio(counts["attempted"]),
            "answer_coverage": ratio(counts["answered"]),
            "grading_coverage": ratio(counts["graded"]),
            "resolved_coverage": ratio(resolved),
            "complete": bool(size) and resolved == size,
            "primary_complete": bool(size) and resolved == size,
            "domains": domains,
            "videos": videos,
        }

    report = summarize(list(expected))
    report["primary_metric"] = "equal_domain_mean"
    report["definitions"] = {
        "equal_domain_mean": "mean_domains(mean_videos_in_domain(mean_questions_in_video(score)))",
        "equal_video_mean": "mean_videos(mean_questions_in_video(score))",
        "pooled_question_mean": "mean_questions(score)",
        "missingness": "Available resolved scores only; pending/infrastructure/missing remain null. Compare rankings only after primary_complete, or on an explicitly shared fixed subset.",
    }
    report["by_kind"] = {kind: summarize([qid for qid, meta in expected.items() if meta["kind"] == kind])
                         for kind in ("coarse", "fine")}
    return report
