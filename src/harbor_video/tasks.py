"""Generate real Harbor tasks without copying private plans into build contexts."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import secrets
import shutil


DOCKERFILE = """FROM python:3.12-slim
RUN python -m pip install --no-cache-dir Pillow==12.3.0
WORKDIR /workspace
RUN mkdir -p /workspace/input /workspace/output /workspace/harness /observations
COPY smoke_driver.py /opt/harbor-video/smoke_driver.py
"""

INSTRUCTION = """This task is controlled by the host-side video evaluation coordinator.
It releases one causally available observation at a time through the configured
harness, maintaining one harness conversation across this trajectory. Do not
search for a dataset or grading labels: neither is part of this environment.
The coordinator writes the final public execution summary to
/workspace/output/results.json. A smoke result validates the protocol only.
"""


def _name(identity):
    raw = json.dumps(identity, sort_keys=True)
    label = identity.get("domain", "") + "-" + (identity.get("video_id") or "chain")
    slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:55] or "trajectory"
    return f"{slug}-{hashlib.sha256(raw.encode()).hexdigest()[:12]}"


def _trajectories(plan):
    videos = plan.get("videos")
    if not isinstance(videos, list) or not videos:
        raise ValueError("Frozen plan must contain videos")
    mode = plan.get("evaluation_mode", "single")
    seen = set()
    inventory = {}
    for doc in videos:
        video = doc["video"]
        video_id, domain = video["id"], video["domain"]
        if not isinstance(video_id, str) or not video_id or not isinstance(domain, str) or not domain:
            raise ValueError("Video identities must be nonempty strings")
        if video_id in seen:
            raise ValueError("Video IDs must occur exactly once in a frozen plan")
        seen.add(video_id)
        inventory.setdefault(domain, {})[video_id] = doc
    if mode == "single":
        return [({"video_id": d["video"]["id"], "domain": d["video"]["domain"]}, len(d["items"])) for d in videos]
    if mode != "domain_chain":
        raise ValueError("Unsupported frozen plan evaluation_mode")
    orders = plan.get("chain_orders", {})
    if set(orders) != set(inventory):
        raise ValueError("Frozen chain orders must cover every domain")
    result = []
    for domain in sorted(inventory):
        order = orders[domain]
        docs = inventory[domain]
        if (not isinstance(order, list) or len(order) != 5 or len(set(order)) != 5
                or set(order) != set(docs) or any(not docs[v]["items"] for v in order)):
            raise ValueError("A frozen chain must cover exactly five nonempty videos")
        result.append(({"video_id": None, "domain": domain, "video_ids": order}, sum(len(docs[v]["items"]) for v in order)))
    return result


def generate_tasks(plan_path, out, *, network_mode="no-network", allowed_hosts=None):
    plan_path = Path(plan_path).resolve()
    out = Path(out).resolve()
    plan = json.loads(plan_path.read_text())
    allowed_hosts = [] if allowed_hosts is None else allowed_hosts
    if network_mode not in {"no-network", "allowlist", "public"}:
        raise ValueError("Invalid Harbor network_mode")
    if (not isinstance(allowed_hosts, list)
            or not all(isinstance(host, str) and host.strip() for host in allowed_hosts)):
        raise ValueError("allowed_hosts must be a list of nonempty strings")
    if network_mode != "allowlist" and allowed_hosts:
        raise ValueError("allowed_hosts requires network_mode='allowlist'")
    if network_mode == "allowlist" and not allowed_hosts:
        raise ValueError("Explicit model endpoint hosts are required for allowlist mode")
    if out.exists():
        raise FileExistsError(out)
    if plan.get("dataset") and out.is_relative_to(Path(plan["dataset"]).resolve()):
        raise ValueError("Harbor tasks must be generated outside the source dataset")
    trajectories = _trajectories(plan)
    wall_budget = plan.get("condition", {}).get("wall_seconds_per_question", 600)
    if type(wall_budget) not in (int, float) or not math.isfinite(wall_budget) or wall_budget <= 0:
        raise ValueError("Frozen wall budget must be finite and positive")
    source_dir = Path(__file__).parent
    driver = source_dir / "smoke_driver.py"
    verifier = source_dir / "verifier_template.py"
    if not driver.is_file():
        raise FileNotFoundError(driver)
    out.mkdir(parents=True)
    tasks = []
    for identity, question_count in trajectories:
        task = out / _name(identity)
        environment = task / "environment"
        private = task / "private"
        tests = task / "tests"
        for directory in (environment, private, tests):
            directory.mkdir(parents=True)
        descriptor = {
            "schema_version": 1, "plan_path": str(plan_path), "plan_id": plan["plan_id"],
            "evaluation_mode": plan.get("evaluation_mode", "single"),
            "identity": identity, **identity,
        }
        verification_key = secrets.token_bytes(32)
        for key_path in (private / "verification.key", tests / "verification.key"):
            key_path.write_bytes(verification_key)
            key_path.chmod(0o600)
        (private / "trajectory.json").write_text(json.dumps(descriptor, ensure_ascii=False, indent=2) + "\n")
        (task / "instruction.md").write_text(INSTRUCTION)
        (task / "task.toml").write_text(
            'schema_version = "1.4"\n'
            'artifacts = [{ source = "/workspace/output", destination = "output" }]\n\n'
            '[metadata]\ncategory = "video-protocol"\n\n'
            f'[agent]\ntimeout_sec = {float(max(1800, question_count * (780 + 180 + 300) + 120))}\n\n'
            '[verifier]\ntimeout_sec = 60.0\nenvironment_mode = "separate"\n\n'
            '[environment]\ncpus = 1\nmemory_mb = 1024\nstorage_mb = 4096\n'
            'workdir = "/workspace"\n'
            f'network_mode = {json.dumps(network_mode)}\n'
            f'allowed_hosts = {json.dumps(allowed_hosts)}\n'
        )
        (environment / "Dockerfile").write_text(DOCKERFILE)
        shutil.copyfile(driver, environment / "smoke_driver.py")
        shutil.copyfile(verifier, tests / "verify.py")
        script = tests / "test.sh"
        script.write_text('#!/bin/bash\nset -euo pipefail\npython /tests/verify.py\n')
        script.chmod(0o755)
        tasks.append(str(task))
    return {"tasks_dir": str(out), "tasks": tasks, "count": len(tasks),
            "plan_path": str(plan_path), "plan_id": plan["plan_id"]}
