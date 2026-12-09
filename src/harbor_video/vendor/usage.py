"""Offline, usage-only billing evidence derived from immutable native event logs.

This module never calls a provider, reads credentials, guesses a price, or treats
missing usage as zero.  The native JSONL remains the authoritative source.  A
capture is a derived audit, not a bill: subscription usage cannot be converted
into an actual monetary charge by multiplying API prices.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import tempfile


SCHEMA = "native_usage_audit_v1"
_METADATA_KEYS = {
    "role", "system", "suite", "condition", "repeat", "domain", "video_id",
    "question_id", "job", "request_id", "session_id", "model", "provider",
    "model_provider", "route", "auth_mode", "account_route", "runtime_version",
    "service_tier", "context_window", "effective_context_window", "max_output_tokens",
    "pricing_version", "pricing_sources", "pricing_snapshot", "currency",
    "started_at", "finished_at", "status", "effort", "assignment", "billing_mode",
    "context_config", "provider_route", "service_tier_requested", "model_catalog_json",
    "timeout_policy", "timeout_metadata",
}
_COUNTERS = ("input_tokens_total", "input_tokens_uncached", "cache_read_input_tokens",
             "cache_write_input_tokens", "output_tokens_total", "reasoning_output_tokens")
_TTL = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _first(mapping, *keys):
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _money(value, currency=None):
    if not _number(value):
        return None
    return {"amount": value, "currency": currency, "source": "native_reported",
            "billing_reconciled": False}


def _normalise(provider, usage):
    issues = []
    details = usage.get("input_tokens_details", {})
    if not isinstance(details, Mapping):
        details = {}
    ttl = usage.get("cache_creation", {})
    if not isinstance(ttl, Mapping):
        ttl = {}
    ttl_counts = {key: _count(ttl.get(key)) for key in _TTL}
    if provider == "claude":
        ordinary = _count(_first(usage, "input_tokens", "inputTokens"))
        read = _count(_first(usage, "cache_read_input_tokens", "cacheReadInputTokens"))
        write = _count(_first(usage, "cache_creation_input_tokens", "cacheCreationInputTokens"))
        total = sum((ordinary, read, write)) if all(x is not None for x in (ordinary, read, write)) else None
    else:
        total = _count(usage.get("input_tokens"))
        read = _count(_first(usage, "cached_input_tokens", "cache_read_input_tokens"))
        if read is None:
            read = _count(details.get("cached_tokens"))
        write = _count(_first(usage, "cache_write_input_tokens", "cache_creation_input_tokens"))
        if write is None:
            write = _count(details.get("cache_write_tokens"))
        ordinary = total - read - write if all(x is not None for x in (total, read, write)) else None
        if ordinary is not None and ordinary < 0:
            issues.append("cache_categories_exceed_total_input")
            ordinary = None
    output = _count(_first(usage, "output_tokens", "outputTokens"))
    reasoning = _count(_first(usage, "reasoning_output_tokens", "reasoning_tokens"))
    if reasoning is None and isinstance(usage.get("output_tokens_details"), Mapping):
        reasoning = _count(usage["output_tokens_details"].get("reasoning_tokens"))
    if reasoning is not None and output is not None and reasoning > output:
        issues.append("reasoning_exceeds_inclusive_output")
    if write is not None and all(value is not None for value in ttl_counts.values()) and sum(ttl_counts.values()) != write:
        issues.append("cache_write_ttl_sum_mismatch")
    if write and not all(value is not None for value in ttl_counts.values()):
        issues.append("cache_write_ttl_unreported")
    for name, value in (("input_total", total), ("cache_read", read), ("cache_write", write), ("output", output)):
        if value is None:
            issues.append(name + "_unreported")
    result = {"input_tokens_total": total, "input_tokens_uncached": ordinary,
              "cache_read_input_tokens": read, "cache_write_input_tokens": write,
              "cache_write_by_ttl": ttl_counts, "output_tokens_total": output,
              "reasoning_output_tokens": reasoning,
              "reasoning_included_in_output": True,
              "native_total_tokens": _count(usage.get("total_tokens"))}
    if (result["native_total_tokens"] is not None and total is not None and output is not None
            and result["native_total_tokens"] != total + output):
        issues.append("native_total_tokens_mismatch")
    return result, issues


def _projection(row, fields):
    """Retain usage-bearing JSON without copying prompts or answer contents."""
    return {key: deepcopy(row[key]) for key in fields if key in row}


def _request(provider, payload, row, line, metadata, usage, request_id):
    normalised, issues = _normalise(provider, usage)
    model = _first(payload, "model", "model_id") or metadata.get("model")
    reported = _money(_first(payload, "cost_usd", "costUSD", "total_cost_usd"), "USD")
    return {"request_id": request_id,
            "session_id": _first(payload, "session_id", "thread_id") or metadata.get("session_id"),
            "thread_id": payload.get("thread_id"), "turn_id": payload.get("turn_id"),
            "root_turn_id": payload.get("root_turn_id"), "model": model,
            "model_source": "native" if _first(payload, "model", "model_id") else "capture_metadata" if model else None,
            "model_provider": payload.get("model_provider", metadata.get("model_provider")),
            "route": payload.get("route", metadata.get("route", metadata.get("provider_route"))),
            "service_tier": payload.get("service_tier", metadata.get("service_tier")),
            "context_window": metadata.get("context_window"),
            "context_config": deepcopy(metadata.get("context_config")),
            "effective_context_window": metadata.get("effective_context_window"),
            "timestamp": row.get("timestamp"), "source_lines": [line],
            "raw_usage": deepcopy(dict(usage)), "normalised": normalised,
            "native_reported_cost": reported, "issues": issues, "included_in_totals": True}


def _semantic_request(record):
    return {key: value for key, value in record.items()
            if key not in {"timestamp", "source_lines", "issues", "included_in_totals"}}


def _totals(records):
    eligible = [row for row in records if row["included_in_totals"]]
    result = {}
    for key in _COUNTERS:
        values = [row["normalised"][key] for row in eligible]
        result[key] = sum(values) if values and len(eligible) == len(records) and all(v is not None for v in values) else None
    result["reasoning_included_in_output"] = True
    result["cache_write_by_ttl"] = {}
    for key in _TTL:
        values = [row["normalised"]["cache_write_by_ttl"][key] for row in eligible]
        result["cache_write_by_ttl"][key] = sum(values) if values and len(eligible) == len(records) and all(v is not None for v in values) else None
    return result


def _snapshot_verification(snapshots):
    totals = []
    for row in snapshots:
        info = row["raw_usage_event"].get("payload", {}).get("info")
        if isinstance(info, Mapping) and isinstance(info.get("total_token_usage"), Mapping):
            totals.append(info["total_token_usage"])
    result = {"used_in_request_totals": False, "coverage": "between_first_and_last_snapshot_only",
              "snapshot_count": len(snapshots), "cumulative_delta": None,
              "note": "Never sum last_token_usage or cumulative snapshots; a first snapshot is not a zero baseline."}
    if len(totals) >= 2:
        keys = set(totals[0]) | set(totals[-1])
        delta = {}
        for key in sorted(keys):
            values = [_count(row.get(key)) for row in totals]
            if any(value is None for value in values) or any(b < a for a, b in zip(values, values[1:])):
                result["cumulative_delta_invalid"] = True
                return result
            delta[key] = values[-1] - values[0]
        result["cumulative_delta"] = delta
    return result


def build_capture(provider, raw_events_file, metadata=None):
    """Project native JSONL into an audit; metadata must contain no credentials.

    Codex token_usage_record rows are per-request evidence. Claude assistant
    message usage is per-request; terminal result/modelUsage is kept separately
    as aggregate evidence and is never added to message usage. Unsupported
    provider logs are retained externally and reported unavailable here.
    """
    if not isinstance(provider, str) or not provider:
        raise ValueError("provider must be a nonempty string")
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, Mapping):
        raise ValueError("metadata must be an object")
    metadata = deepcopy({key: value for key, value in metadata.items() if key in _METADATA_KEYS})
    json.dumps(metadata, allow_nan=False)
    path = Path(raw_events_file).resolve()
    requests, events, snapshots, aggregates, issues = [], [], [], [], []
    dedup, duplicates, source_rows = {}, 0, 0
    native_context_windows = []
    cancelled_turns = {}
    native_session = metadata.get("session_id")
    if provider not in {"codex", "claude", "openai", "generic"}:
        issues.append("provider_usage_adapter_unverified")
    try:
        handle = path.open("rb")
    except OSError:
        handle = None
        issues.append("native_events_unavailable")
    if handle is not None:
        with handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                source_rows += 1
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    issues.append("invalid_jsonl_at_line_" + str(line_number))
                    continue
                if not isinstance(row, Mapping):
                    issues.append("non_object_at_line_" + str(line_number))
                    continue
                payload = row.get("payload", {})
                if not isinstance(payload, Mapping):
                    payload = {}
                record = None
                if provider == "codex":
                    if row.get("type") == "session_meta" and isinstance(payload.get("id"), str):
                        native_session = payload["id"]
                    elif row.get("type") == "thread.started" and isinstance(row.get("thread_id"), str):
                        native_session = row["thread_id"]
                    if row.get("type") == "event_msg" and payload.get("type") in {"turn_aborted", "task_aborted"}:
                        sid = _first(payload, "session_id", "thread_id") or native_session
                        sid = sid if isinstance(sid, str) and sid else None
                        turn = payload.get("turn_id")
                        turn = turn if isinstance(turn, str) and turn else None
                        identity = (sid, turn) if isinstance(turn, str) and turn else (sid, "source_line_" + str(line_number))
                        cancellation = {"session_id": sid, "turn_id": turn,
                            "native_event_type": payload["type"], "source_lines": [line_number],
                            "billing_verified": False}
                        if identity in cancelled_turns:
                            cancelled_turns[identity]["source_lines"].append(line_number)
                        else:
                            cancelled_turns[identity] = cancellation
                        projected = _projection(row, ("timestamp", "ordinal", "type"))
                        projected["payload"] = _projection(payload, ("type", "turn_id"))
                        events.append({"source_line": line_number, "raw_usage_event": projected})
                if provider == "generic" and row.get("type") == "native_context_record":
                    if (type(payload.get("model_context_window")) is int
                            and payload.get("evidence_source") == "native_model_catalog_and_session_model_selection"):
                        native_context_windows.append(payload["model_context_window"])
                        events.append({"source_line":line_number,"raw_usage_event":deepcopy(dict(row))})
                if (provider == "generic" and row.get("type") == "token_usage_record"
                        and payload.get("usage_schema") == "deepseek_tencent_usage_v1"):
                    native_usage = payload.get("usage")
                    events.append({"source_line":line_number,"raw_usage_event":deepcopy(dict(row))})
                    if not isinstance(native_usage, Mapping):
                        issues.append("request_usage_missing_at_line_" + str(line_number))
                        continue
                    record = _request("openai", payload, row, line_number, metadata, native_usage, payload.get("response_id"))
                elif provider in {"codex", "openai"} and row.get("type") == "token_usage_record":
                    usage = payload.get("usage")
                    events.append({"source_line": line_number, "raw_usage_event": deepcopy(dict(row))})
                    if not isinstance(usage, Mapping):
                        issues.append("request_usage_missing_at_line_" + str(line_number))
                        continue
                    record = _request(provider, payload, row, line_number, metadata, usage, payload.get("response_id"))
                elif provider == "codex" and row.get("type") == "event_msg" and payload.get("type") == "token_count":
                    projected = _projection(row, ("timestamp", "ordinal", "type"))
                    projected["payload"] = _projection(payload, ("type", "info"))
                    snapshots.append({"source_line": line_number, "raw_usage_event": projected})
                elif provider == "codex" and row.get("type") == "turn.completed" and isinstance(row.get("usage"), Mapping):
                    raw = _projection(row, ("type", "timestamp", "usage", "turn_id", "session_id"))
                    aggregates.append({"source_line": line_number, "scope": "native_turn_aggregate",
                                       "raw_usage_event": raw, "normalised": _normalise(provider, row["usage"])[0]})
                elif provider == "claude" and row.get("type") == "assistant" and isinstance(row.get("message"), Mapping):
                    message = row["message"]
                    if not isinstance(message.get("usage"), Mapping):
                        continue
                    projected = _projection(message, ("id", "model", "usage", "stop_reason", "service_tier"))
                    raw = _projection(row, ("type", "timestamp", "session_id", "uuid", "parent_tool_use_id"))
                    raw["message"] = projected
                    events.append({"source_line": line_number, "raw_usage_event": raw})
                    request_payload = {**projected, "session_id": row.get("session_id")}
                    record = _request(provider, request_payload, row, line_number, metadata, message["usage"], message.get("id"))
                elif provider == "claude" and row.get("type") == "result":
                    raw = _projection(row, ("type", "timestamp", "session_id", "usage", "modelUsage", "total_cost_usd", "cost_usd", "total_cost", "duration_ms", "duration_api_ms", "num_turns", "is_error"))
                    aggregate = {"source_line": line_number, "scope": "native_result_aggregate_unverified",
                                 "raw_usage_event": raw,
                                 "native_reported_cost": _money(_first(row, "total_cost_usd", "cost_usd"), "USD"),
                                 "normalised": None, "model_aggregates": {}}
                    if isinstance(row.get("usage"), Mapping):
                        aggregate["normalised"], aggregate["issues"] = _normalise(provider, row["usage"])
                    if isinstance(row.get("modelUsage"), Mapping):
                        for model, usage in row["modelUsage"].items():
                            if isinstance(usage, Mapping):
                                normalised, problems = _normalise(provider, usage)
                                aggregate["model_aggregates"][model] = {"normalised": normalised, "issues": problems,
                                    "native_reported_cost": _money(usage.get("costUSD"), "USD")}
                    aggregates.append(aggregate)
                if record is not None:
                    if not isinstance(record["request_id"], str) or not record["request_id"]:
                        record["included_in_totals"] = False
                        record["issues"].append("request_id_missing")
                        requests.append(record)
                        continue
                    key = (provider, record["session_id"], record["turn_id"], record["request_id"])
                    previous = dedup.get(key)
                    if previous is None:
                        dedup[key] = record
                        requests.append(record)
                    elif _semantic_request(previous) == _semantic_request(record):
                        duplicates += 1
                        previous["source_lines"].append(line_number)
                    else:
                        previous["included_in_totals"] = False
                        if "conflicting_duplicate_request" not in previous["issues"]:
                            previous["issues"].append("conflicting_duplicate_request")
                        previous["source_lines"].append(line_number)
                        issues.append("conflicting_duplicate_at_line_" + str(line_number))
    if not requests:
        issues.append("per_request_usage_unavailable")
    known_subtotals = _totals(requests)
    totals = deepcopy(known_subtotals)
    if cancelled_turns:
        # An aborted native turn can interrupt an unreported billable request.
        # Keep completed request evidence without assuming its sum covers the abort.
        issues.append("request_usage_missing_for_cancelled_native_turn")
        for key in _COUNTERS:
            totals[key] = None
        totals["cache_write_by_ttl"] = {key: None for key in _TTL}
    for record in requests:
        issues.extend(record["issues"])
    issues = sorted(set(issues))
    model_known = bool(requests) and all(row["model"] for row in requests)
    categories_complete = bool(requests) and all(totals[key] is not None for key in _COUNTERS if key != "reasoning_output_tokens")
    ttl_complete = all(not row["normalised"]["cache_write_input_tokens"] or all(value is not None for value in row["normalised"]["cache_write_by_ttl"].values()) for row in requests)
    pricing_known = bool(metadata.get("pricing_version") and metadata.get("pricing_sources") and metadata.get("pricing_snapshot"))
    route_known = bool(metadata.get("auth_mode") and (metadata.get("route") or metadata.get("provider_route") or metadata.get("account_route")))
    safe = categories_complete and ttl_complete and model_known and route_known and not issues
    return {"schema": SCHEMA, "created_at": datetime.now(timezone.utc).isoformat(),
            "provider": provider, "metadata": metadata, "source_file": str(path),
            "source_rows": source_rows, "requests": requests, "request_count": len(requests),
            "duplicate_events_ignored": duplicates, "raw_usage_events": events,
            "snapshot_verification": _snapshot_verification(snapshots), "raw_snapshots": snapshots,
            "observed_context_windows": sorted(set(native_context_windows) | {info["model_context_window"] for item in snapshots
                if isinstance((info := item["raw_usage_event"].get("payload", {}).get("info")), Mapping)
                and type(info.get("model_context_window")) is int and info["model_context_window"] > 0}),
            "aggregate_observations": aggregates, "totals": totals, "issues": issues,
            "known_request_subtotals": known_subtotals,
            "cancelled_native_turns": list(cancelled_turns.values()),
            "evidence_completeness": {"per_request_usage_available": bool(requests),
                "cancelled_turn_billing_verified": not bool(cancelled_turns),
                "token_categories_complete": categories_complete,
                "cache_write_ttl_complete": ttl_complete if requests else False,
                "model_identity_known": model_known, "billing_route_known": route_known,
                "pricing_metadata_available": pricing_known,
                "api_equivalent_estimate_possible": bool(safe and pricing_known),
                "actual_billing_reconciled": False,
                "backend_full_window_acceptance_verified": False},
            "cost": {"api_equivalent_estimate": None, "actual_charge": None,
                     "currency": metadata.get("currency"),
                     "note": "Native reported costs are evidence, not reconciled bills. Subscription consumption is not an API charge."}}


def write_capture(path, provider, raw_events_file, metadata=None):
    """Atomically publish a rebuildable audit without modifying native evidence."""
    path = Path(path)
    if path.is_symlink():
        raise ValueError("usage audit output must not be a symlink")
    value = build_capture(provider, raw_events_file, metadata)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle, indent=2, ensure_ascii=False, allow_nan=False)
            handle.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return value
