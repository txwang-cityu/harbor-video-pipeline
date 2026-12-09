"""Recover private operation links by stable authoring UUIDs.

This module never infers a parent from temporal proximity or model performance.
The compact runtime export contains only functional parent/operation metadata.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID
import argparse
import json
import math

SCHEMA = "coarse_fine_operations_v1"
_ENTRY_FIELDS = {"fine_id", "coarse_id", "operation", "video_id", "domain"}
_SOURCE_FIELDS = {"annotation_path", "original_parent_id", "method"}


def _read(value):
    return json.loads(Path(value).read_text()) if isinstance(value, (str, Path)) else value


def _write(path, value):
    Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n")


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing or invalid {field}")
    return value


def _uuid(value, field):
    _text(value, field)
    try:
        UUID(value)
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"Invalid {field} UUID") from exc
    return value


def _inventory(videos):
    """Index questions in the exact stable cutoff order used by the coordinator."""
    questions = {}
    identities = set()
    for doc in videos:
        video = doc["video"]
        identity = (_text(video.get("id"), "video id"), _text(video.get("domain"), "domain"))
        if identity[0] in identities:
            raise ValueError("Duplicate video identity")
        identities.add(identity[0])
        items = doc["items"]
        if not isinstance(items, list):
            raise ValueError("Invalid question list")
        for question in items:
            cutoff = question.get("cut_s")
            if type(cutoff) not in (int, float) or not math.isfinite(cutoff) or cutoff < 0:
                raise ValueError("Invalid question cutoff")
        for position, question in enumerate(sorted(items, key=lambda q: q["cut_s"])):
            qid = _uuid(question.get("id"), "question")
            if qid in questions:
                raise ValueError("Duplicate question UUID")
            if question.get("kind") not in {"coarse", "fine"}:
                raise ValueError("Unsupported question kind")
            questions[qid] = (question, identity, position)
    return questions


def validate(mapping, planvideos):
    """Return complete selected-plan entries keyed by fine UUID, or raise.

    A full release map can serve a subset plan. Entries outside that plan are
    shape checked but not returned; every selected fine must have exactly one
    entry and its coarse parent must precede it in the same video. Ties follow
    annotation order, as in the coordinator. Private provenance is never added
    to a tested worker's request.
    """
    mapping = _read(mapping)
    if not isinstance(mapping, dict) or mapping.get("schema") != SCHEMA:
        raise ValueError("Unsupported coarse/fine mapping schema")
    if not isinstance(mapping.get("dataset_version"), dict):
        raise ValueError("Missing dataset version")
    if not isinstance(mapping.get("entries"), list):
        raise ValueError("Missing mapping entries")
    if isinstance(planvideos, dict):
        planvideos = planvideos["videos"]
    inventory = _inventory(planvideos)
    selected_videos = {identity for _, identity, _ in inventory.values()}
    selected_fines = {qid for qid, (q, _, _) in inventory.items() if q["kind"] == "fine"}
    seen = set()
    selected = {}
    for entry in mapping["entries"]:
        if not isinstance(entry, dict) or not _ENTRY_FIELDS <= set(entry) or set(entry) - (_ENTRY_FIELDS | {"source"}):
            raise ValueError("Unexpected mapping entry fields")
        fine_id = _uuid(entry["fine_id"], "fine")
        coarse_id = _uuid(entry["coarse_id"], "coarse")
        if fine_id in seen:
            raise ValueError("Duplicate fine mapping UUID")
        seen.add(fine_id)
        _text(entry["operation"], "operation")
        identity = (_text(entry["video_id"], "video id"), _text(entry["domain"], "domain"))
        if "source" in entry:
            source = entry["source"]
            if not isinstance(source, dict) or set(source) != _SOURCE_FIELDS:
                raise ValueError("Unexpected mapping source fields")
            _text(source["annotation_path"], "annotation path")
            _text(source["method"], "mapping method")
            _uuid(source["original_parent_id"], "original parent")
            if source["original_parent_id"] != coarse_id:
                raise ValueError("Mapping parent differs from authoring parent")
        if fine_id not in inventory:
            if identity in selected_videos:
                raise ValueError("Unknown fine UUID for selected video")
            continue
        fine, fine_video, fine_position = inventory[fine_id]
        if fine["kind"] != "fine" or identity != fine_video:
            raise ValueError("Mapping fine identity differs from plan")
        if coarse_id not in inventory:
            raise ValueError("Mapping coarse parent is absent from selected plan")
        coarse, coarse_video, coarse_position = inventory[coarse_id]
        if coarse["kind"] != "coarse" or coarse_video != fine_video:
            raise ValueError("Mapping parent must be coarse in the same video")
        if coarse_position >= fine_position:
            raise ValueError("Mapping coarse parent must precede fine question")
        selected[fine_id] = entry
    missing = sorted(selected_fines - selected.keys())
    if missing:
        raise ValueError(f"Missing operation mappings for {len(missing)} fine questions: {missing[:3]}")
    return selected


def runtime_projection(mapping, planvideos=None):
    """Strip provenance and retain only metadata needed by the private gate."""
    mapping = _read(mapping)
    entries = validate(mapping, planvideos).values() if planvideos is not None else mapping["entries"]
    return {entry["fine_id"]: {"parent_coarse_id": entry["coarse_id"],
                               "required_operation": entry["operation"]} for entry in entries}


def build(dataset, authoring_root, out):
    """Recover all links from explicit source parent IDs and write review artifacts.

    ``authoring_root`` may be the authoring dataset or its annotations directory.
    No historical fallback is needed when all stable UUID joins succeed. Missing,
    ambiguous or invalid links remain unresolved in the audit; they are never
    filled by a nearby question. An incomplete build is reviewable but fails
    ``validate`` against the complete plan.
    """
    dataset = Path(dataset).resolve()
    authoring_root = Path(authoring_root).resolve()
    out = Path(out).resolve()
    if out.is_relative_to(dataset):
        raise ValueError("Mapping outputs must be outside the final dataset")
    annotations = authoring_root / "annotations" if (authoring_root / "annotations").is_dir() else authoring_root
    manifest = _read(dataset / "manifest.json")
    summaries = manifest["videos"]

    def load(summary):
        relative = Path(summary["domain"]) / (summary["video_id"] + ".json")
        final = _read(dataset / "annotations" / relative)
        source_path = annotations / relative
        source = _read(source_path) if source_path.is_file() else None
        if (final["video"]["id"], final["video"]["domain"]) != (summary["video_id"], summary["domain"]):
            raise ValueError("Final annotation differs from manifest identity")
        return final, source, source_path

    with ThreadPoolExecutor(max_workers=8) as pool:
        documents = list(pool.map(load, summaries))
    videos = [doc for doc, _, _ in documents]
    inventory = _inventory(videos)
    entries = []
    unresolved = []
    operations_for_review = []
    annotation_differences = {}
    by_domain = Counter()
    source_counts = Counter()
    for final, source, source_path in documents:
        video = final["video"]
        source_index = {}
        if source is not None:
            if (source.get("video", {}).get("id"), source.get("video", {}).get("domain")) != (video["id"], video["domain"]):
                source = None
                source_error = "source_video_identity_mismatch"
            else:
                for item in source.get("items", []):
                    source_index.setdefault(item.get("id"), []).append(item)
                source_error = None
        else:
            source_error = "source_annotation_missing"
        for fine in final["items"]:
            if fine["kind"] != "fine":
                continue
            problem = {"fine_id": fine["id"], "video_id": video["id"], "domain": video["domain"],
                       "annotation_path": str(source_path)}
            candidates = source_index.get(fine["id"], [])
            reason = source_error or ("source_fine_uuid_missing" if not candidates else
                                      "source_fine_uuid_ambiguous" if len(candidates) != 1 else None)
            if reason:
                unresolved.append({**problem, "reason": reason})
                continue
            original = candidates[0]
            parent = original.get("parent_id") or original.get("parent_coarse_id")
            operation_field = "required_operation" if original.get("required_operation") else "required_macro_operation"
            operation = original.get(operation_field)
            reason = None
            if original.get("kind") != "fine":
                reason = "source_uuid_is_not_fine"
            elif not parent:
                reason = "source_parent_missing"
            elif parent not in inventory:
                reason = "source_parent_absent_from_final"
            elif inventory[parent][0]["kind"] != "coarse":
                reason = "source_parent_is_not_coarse"
            elif inventory[parent][1] != inventory[fine["id"]][1]:
                reason = "source_parent_wrong_video"
            elif inventory[parent][2] >= inventory[fine["id"]][2]:
                reason = "source_parent_does_not_precede_fine"
            elif len(source_index.get(parent, [])) != 1:
                reason = "source_parent_uuid_missing_or_ambiguous"
            elif not isinstance(operation, str) or not operation.strip():
                reason = "source_operation_missing"
            if reason:
                unresolved.append({**problem, "original_parent_id": parent, "reason": reason})
                continue
            for final_question, source_question in ((fine, original), (inventory[parent][0], source_index[parent][0])):
                differences = {field: {"final": final_question.get(field), "authoring": source_question.get(field)}
                               for field in ("kind", "question", "cut_s")
                               if final_question.get(field) != source_question.get(field)}
                if differences:
                    annotation_differences[final_question["id"]] = {
                        "question_id": final_question["id"], "video_id": video["id"], "domain": video["domain"],
                        "differences": differences}
            operation = " ".join(operation.split())
            entries.append({"fine_id": fine["id"], "coarse_id": parent, "operation": operation,
                            "video_id": video["id"], "domain": video["domain"],
                            "source": {"annotation_path": str(source_path), "original_parent_id": parent,
                                       "method": "stable_uuid_parent_id_" + operation_field}})
            source_counts[operation_field] += 1
            by_domain[video["domain"]] += 1
            if len(operation.split()) > 30:
                operations_for_review.append({**problem, "operation": operation,
                                              "reason": "operation_exceeds_30_words_review_scope"})
    actual_counts = {"domains": len({v["video"]["domain"] for v in videos}), "videos": len(videos),
                     "questions": len(inventory), "coarse": sum(q[0]["kind"] == "coarse" for q in inventory.values()),
                     "fine": sum(q[0]["kind"] == "fine" for q in inventory.values())}
    count_mismatches = {k: {"manifest": manifest["counts"][k], "actual": value}
                        for k, value in actual_counts.items()
                        if k in manifest.get("counts", {}) and manifest["counts"][k] != value}
    version = {k: manifest[k] for k in ("name", "format_version", "created_utc", "counts") if k in manifest}
    mapping = {"schema": SCHEMA, "dataset_version": version, "entries": entries}
    complete = not unresolved and not count_mismatches
    if complete:
        validate(mapping, videos)
    out.mkdir(parents=True, exist_ok=True)
    mapping_path = out / "mapping.json"
    runtime_path = out / "runtime_mapping.json"
    audit_path = out / "audit.json"
    audit = {"schema": "coarse_fine_operations_audit_v1", "dataset_version": version,
             "counts": actual_counts, "mapped": len(entries), "unresolved_count": len(unresolved),
             "complete": complete, "by_domain": dict(sorted(by_domain.items())),
             "operation_sources": dict(source_counts), "count_mismatches": count_mismatches,
             "unresolved": unresolved, "operations_for_review": operations_for_review,
             "annotation_difference_count": len(annotation_differences),
             "annotation_differences": list(annotation_differences.values()),
             "longest_operation_words": max((len(e["operation"].split()) for e in entries), default=0),
             "policy": {"parent_recovery": "explicit authoring parent joined by stable fine UUID",
                        "temporal_guessing": False, "performance_filtering": False,
                        "gate_scope": "functional action; visual HOW is not a prerequisite",
                        "orphan_review": "unresolved links require explicit source evidence or semantic review"}}
    _write(mapping_path, mapping)
    _write(runtime_path, runtime_projection(mapping))
    _write(audit_path, audit)
    return {"mapping": str(mapping_path), "runtime_mapping": str(runtime_path), "audit": str(audit_path),
            "counts": actual_counts, "mapped": len(entries), "unresolved_count": len(unresolved),
            "operation_review_count": len(operations_for_review),
            "annotation_difference_count": len(annotation_differences), "complete": complete}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--authoring-root", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.dataset, args.authoring_root, args.out), indent=2))


if __name__ == "__main__":
    main()
