"""Lossless per-physical-request accounting, separate from benchmark judgments."""
from __future__ import annotations

import json
import math
import os
from uuid import uuid4
from pathlib import Path

FIELDS = ("input_tokens", "uncached_input_tokens", "cache_read_tokens", "cache_write_tokens",
          "cache_write_5m_tokens", "cache_write_1h_tokens", "output_tokens", "reasoning_tokens", "cost_usd")


def append_requests(path: Path, rows: list[dict], role: str, turn_id: str):
    if role not in {"sut", "operation_checker", "final_grader"}:
        raise ValueError("Unknown accounting role")
    existing = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    keyed = {(r["role"], r["physical_request_id"]): r for r in existing}
    new = []
    for raw in rows:
        if not isinstance(raw, dict):
            raise ValueError("Every physical request must be an object")
        rid = raw.get("physical_request_id")
        if not isinstance(rid, str) or not rid:
            raise ValueError("Every physical request needs a unique local ID, even if provider request ID is absent")
        row = {"role": role, "turn_id": turn_id, **{key: raw.get(key) for key in FIELDS},
               "physical_request_id": rid, "provider_request_id": raw.get("provider_request_id"),
               "served_model": raw.get("served_model"), "service_tier": raw.get("service_tier"),
               "cache_ttl": raw.get("cache_ttl"), "status": raw.get("status"),
               "raw": raw}
        for key in FIELDS:
            value = row[key]
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                      or not math.isfinite(value) or value < 0
                                      or (key != "cost_usd" and not isinstance(value, int))):
                raise ValueError(f"Invalid {key}")
        if row["reasoning_tokens"] is not None and row["output_tokens"] is not None and row["reasoning_tokens"] > row["output_tokens"]:
            raise ValueError("Reasoning must be a subset of inclusive output")
        if (role, rid) in keyed:
            if keyed[role, rid] != row:
                raise ValueError("Conflicting duplicate physical request usage; preserve raw and reconcile")
            continue
        keyed[role, rid] = row
        new.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        for row in new:
            handle.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")



def _unknown_file(ledger_path: Path) -> Path:
    return Path(ledger_path).parent / "unreported_attempts.json"


def _unknown_attempts(ledger_path: Path) -> list[dict]:
    path = _unknown_file(ledger_path)
    if not path.exists():
        return []
    document = json.loads(path.read_text())
    if document.get("schema") != "unreported_attempts_v1" or not isinstance(document.get("attempts"), list):
        raise ValueError("Invalid unreported attempts registry")
    attempts = document["attempts"]
    seen = set()
    for row in attempts:
        if (not isinstance(row, dict) or set(row) != {"attempt_id", "role", "status"}
                or not isinstance(row["attempt_id"], str) or not row["attempt_id"]
                or row["attempt_id"] in seen
                or row["role"] not in {"sut", "operation_checker", "final_grader"}
                or not isinstance(row["status"], str) or not row["status"]):
            raise ValueError("Invalid unreported attempt record")
        seen.add(row["attempt_id"])
    return attempts


def _write_unknown(ledger_path: Path, attempts: list[dict]):
    path = _unknown_file(ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + str(uuid4()) + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump({"schema": "unreported_attempts_v1", "attempts": attempts}, handle,
                      ensure_ascii=False, allow_nan=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def mark_unknown(ledger_path: Path, attempt_id: str, role: str, status="outcome_unknown"):
    """Record an execution whose physical request count/usage is unknown.

    This registry is separate from the immutable physical ledger: an uncertain
    execution might have made zero, one or multiple provider requests. Updating
    its status never invents a request, and the same attempt can be marked again.
    """
    if role not in {"sut", "operation_checker", "final_grader"}:
        raise ValueError("Unknown accounting role")
    if not isinstance(attempt_id, str) or not attempt_id or not isinstance(status, str) or not status:
        raise ValueError("Unknown attempts need nonempty identity and status")
    attempts = _unknown_attempts(ledger_path)
    row = {"attempt_id": attempt_id, "role": role, "status": status}
    for index, existing in enumerate(attempts):
        if existing["attempt_id"] == attempt_id:
            if existing["role"] != role:
                raise ValueError("An unreported attempt cannot change accounting role")
            if existing == row:
                return
            attempts[index] = row
            break
    else:
        attempts.append(row)
    _write_unknown(ledger_path, attempts)


def resolve_unknown(ledger_path: Path, attempt_id: str):
    """Remove uncertainty after validated physical rows were appended.

    Replaying append_requests and this operation is safe after interruption.
    Resolving an already resolved attempt leaves both files unchanged.
    """
    if not isinstance(attempt_id, str) or not attempt_id:
        raise ValueError("Resolved attempts need a nonempty identity")
    attempts = _unknown_attempts(ledger_path)
    remaining = [row for row in attempts if row["attempt_id"] != attempt_id]
    if len(remaining) != len(attempts):
        _write_unknown(ledger_path, remaining)


def summarize(path: Path, *, synthetic=False):
    path = Path(path)
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    sut = [row for row in rows if row["role"] == "sut"]
    unknown = _unknown_attempts(path)
    unresolved_sut = [row for row in unknown if row["role"] == "sut"]
    unresolved_aux = [row for row in unknown if row["role"] != "sut"]

    def total(key):
        if unresolved_sut:
            return None
        if not sut:
            return 0 if synthetic else None
        return sum(row[key] for row in sut) if all(row[key] is not None for row in sut) else None

    def known_subtotal(key):
        values = [row[key] for row in sut if row[key] is not None]
        return sum(values) if values else (0 if synthetic and not sut else None)

    return {"n_input_tokens": total("input_tokens"), "n_cache_tokens": total("cache_read_tokens"),
            "n_output_tokens": total("output_tokens"), "cost_usd": total("cost_usd"),
            "cache_write_tokens": total("cache_write_tokens"), "reasoning_tokens": total("reasoning_tokens"),
            "physical_requests": None if unresolved_sut else len(sut),
            "known_physical_requests": len(sut),
            "known_totals": {key: known_subtotal(key) for key in FIELDS},
            "unresolved_sut_attempts": unresolved_sut,
            "auxiliary_requests": None if unresolved_aux else len(rows) - len(sut),
            "known_auxiliary_requests": len(rows) - len(sut),
            "auxiliary_unknown_attempts": unresolved_aux,
            "complete": not unresolved_sut and (synthetic or (bool(sut) and all(
                row[key] is not None for row in sut for key in FIELDS[:5]))),
            "scope": "sut_only", "synthetic": synthetic}
