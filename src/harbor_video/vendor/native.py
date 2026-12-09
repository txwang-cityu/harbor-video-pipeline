"""Vendored session evidence validation only; no model invocation helpers."""
from __future__ import annotations
import json
import re
from typing import Mapping

class AdapterError(ValueError):
    """A condition, runtime, or isolation precondition was not satisfied."""

def _provider(value):
    if value not in {"codex", "claude", "generic"}:
        raise AdapterError("Provider must be codex, claude, or generic")
    return value

def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", value):
        raise AdapterError("Invalid native session identifier")
    return value

def session_id(provider, events, expected=None):
    """Extract one actual session from JSONL; never infer it from a process ID.

    Codex emits thread.started/thread_id. Claude and generic wrappers emit a
    top-level session_id. All emitted identifiers must agree with each other and
    with expected when resuming.
    """
    _provider(provider)
    if expected is not None:
        _identifier(expected)
    if isinstance(events, bytes):
        events = events.decode("utf-8")
    rows = events.splitlines() if isinstance(events, str) else events
    found = set()
    for row in rows:
        if isinstance(row, str):
            if not row.strip():
                continue
            try:
                row = json.loads(row)
            except json.JSONDecodeError as exc:
                raise AdapterError("Native stdout must contain JSONL events") from exc
        if not isinstance(row, Mapping):
            raise AdapterError("Native JSONL events must be objects")
        if provider == "codex":
            value = row.get("thread_id") if row.get("type") == "thread.started" else None
            if row.get("type") == "thread.started" and value is None:
                raise AdapterError("Codex thread.started event has no thread_id")
            if row.get("type") == "session_meta":
                payload = row.get("payload")
                if not isinstance(payload, Mapping):
                    raise AdapterError("Codex session metadata has no payload")
                identities = [payload[key] for key in ("id", "session_id", "thread_id")
                              if payload.get(key) is not None]
                if not identities:
                    raise AdapterError("Codex session metadata has no actual session ID")
                for identity in identities:
                    found.add(_identifier(identity))
        else:
            value = row.get("session_id")
        if value is not None:
            found.add(_identifier(value))
    if len(found) != 1:
        raise AdapterError("Native events contain no session or conflicting sessions")
    actual = found.pop()
    if expected is not None and actual != expected:
        raise AdapterError("Resume created a different conversation")
    return actual
