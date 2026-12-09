"""Network-free example of the sandbox driver contract. No evaluation references.

The same file runs inside Harbor's container and in the explicitly unsandboxed
local test double. Only deterministic smoke/* models are accepted.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from uuid import uuid4


def path(value):
    root = os.environ.get("VIDEO_SANDBOX_ROOT")
    p = Path(value)
    if root and p.is_absolute() and not p.is_relative_to(Path(root)):
        return Path(root) / str(p).lstrip("/")
    return p


def answer(request):
    if request["model"] not in {"smoke/perfect", "smoke/omit", "smoke/error"}:
        raise ValueError("The bundled driver only accepts deterministic smoke models")
    history_path = path(request["session_state_path"])
    if history_path.exists():
        history = json.loads(history_path.read_text())
        if request["resume_session_id"] != history["session_id"]:
            raise ValueError("Native session mismatch; refusing a replacement session")
        if history["cache_task_id"] != request["cache_task_id"]:
            raise ValueError("cache_task_id changed within a trajectory")
    else:
        if request["resume_session_id"] is not None:
            raise ValueError("Requested native session is missing")
        history = {"session_id": "smoke-" + str(uuid4()), "cache_task_id": request["cache_task_id"], "messages": []}
    if any(m["request_id"] == request["request_id"] for m in history["messages"]):
        raise ValueError("Duplicate physical request; use the saved response")
    # These are fixed fixture behaviours, never generated from the answer key.
    text = "Place the tool on the left." if request["model"] != "smoke/omit" else "Wait and inspect the work."
    if request["model"] == "smoke/error":
        status = "infrastructure_error"
        text = ""
    else:
        status = "completed"
        if request.get("image_output"):
            from PIL import Image, ImageDraw
            images = [f for f in request["attachments"] if f.endswith(".png")]
            with Image.open(path(images[-1])) as source:
                img = source.convert("RGB")
                ImageDraw.Draw(img).rectangle((2, 2, img.width // 2, img.height - 3), outline="red", width=2)
                target = path(request["image_output"])
                target.parent.mkdir(parents=True, exist_ok=True)
                img.save(target)
    history["messages"].append({"request_id": request["request_id"], "prompt": request["prompt"], "answer": text})
    history_path.parent.mkdir(parents=True, exist_ok=True)
    history_path.write_text(json.dumps(history, indent=2) + "\n")
    return {"schema_version": 1, "request_id": request["request_id"], "session_id": history["session_id"],
            "native_turn_id": str(uuid4()), "status": status, "text": text,
            "terminal": True, "quiescent": True, "model": request["model"],
            "effort": request["effort"], "context_tokens": request["context_tokens"],
            "max_output_tokens": request["max_output_tokens"], "cache_task_id": request["cache_task_id"],
            "synthetic": True, "history_length": len(history["messages"]),
            "physical_requests": [], "error": "Synthetic transport failure" if status != "completed" else None}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    parser.add_argument("--response", required=True)
    args = parser.parse_args()
    result = answer(json.loads(path(args.request).read_text()))
    target = path(args.response)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x") as handle:
        json.dump(result, handle, indent=2)
        handle.write("\n")


if __name__ == "__main__":
    main()
