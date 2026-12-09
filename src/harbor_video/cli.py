"""Portable CLI. Every smoke command is strictly deterministic and network-free."""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

from .dataset import compile_dataset
from .fixtures import create_fixture
from .tasks import generate_tasks
from .vendor import controller as c


def _job(tasks, out, harness, model):
    result = {"schema_version": 2, "job_name": "video-smoke", "jobs_dir": str(out / "jobs"),
              "n_samples": 1, "n_concurrent_trials": 1, "retry": {"max_retries": 0},
              "environment": {"type": "docker", "delete": True},
              "agents": [{"import_path": "harbor_video.agent:VideoPipelineAgent", "model_name": model,
                          "skip_model_parsing": True, "kwargs": {"harness": harness}}],
              "datasets": [{"path": tasks["tasks_dir"]}]}
    c.put(out / "job.json", result, exclusive=True)
    return result


def prepare_smoke(out, mode="single", harness="scripted", model="smoke/perfect"):
    if model not in {"smoke/perfect", "smoke/omit", "smoke/error"}:
        raise ValueError("Smoke command accepts only smoke/perfect, smoke/omit, smoke/error")
    out = Path(out).resolve()
    if out.exists():
        raise FileExistsError(f"Use a fresh output directory: {out}")
    out.mkdir(parents=True)
    dataset = create_fixture(out / "dataset")
    compiled = compile_dataset(dataset, out / "plan", mode=mode)
    tasks = generate_tasks(compiled["plan"], out / "tasks")
    _job(tasks, out, harness, model)
    c.put(out / "prepared.json", tasks, exclusive=True)
    return tasks


async def _local_smoke(prepared, out, harness, model):
    from .coordinator import run_trajectory
    from .sandbox import LocalSandbox
    from .verifier_template import sign_summary, verify
    summaries = []
    for task_path in prepared["tasks"]:
        task = Path(task_path)
        trial = out / "local-tests" / task.name
        sandbox = LocalSandbox(trial / "test-double")
        await sandbox.upload_file(Path(__file__).parent / "smoke_driver.py", "/opt/harbor-video/smoke_driver.py")
        result = await run_trajectory(c.read(task / "private/trajectory.json"), trial / "private-controller", sandbox,
                                      harness=harness, model=model, driver_command=[sys.executable, "/opt/harbor-video/smoke_driver.py"])
        c.put(sandbox.path("/workspace/output/results.json"), sign_summary(result, (task / "private/verification.key").read_bytes()))
        verified = verify(sandbox.path("/workspace/output/results.json"), trial / "verifier", key_path=task / "tests/verification.key")
        summaries.append({"task": task.name, "verified": verified, **result})
    report = {"backend": "local_test_double", "docker_validated": False, "paid_model_calls": 0,
              "all_verified": all(row["verified"] for row in summaries), "trials": summaries}
    c.put(out / "local-smoke-results.json", report)
    return report


def validate(tasks):
    from harbor.models.task.task import Task
    from harbor.models.job.config import JobConfig
    paths = sorted(p for p in Path(tasks).resolve().iterdir() if (p / "task.toml").is_file())
    if not paths:
        raise ValueError("No Harbor tasks found")
    for path in paths:
        Task(path)
    parent = Path(tasks).resolve().parent
    if (parent / "job.json").exists():
        JobConfig.model_validate(c.read(parent / "job.json"))
    return {"harbor_version": "0.28.0", "tasks_validated": len(paths), "docker_started": False, "model_calls": 0}


def collect(plan_path, jobs, out):
    from .vendor.grading import aggregate
    plan = c.read(plan_path)
    expected = {q["id"]: {"video_id": d["video"]["id"], "domain": d["video"]["domain"], "kind": q["kind"]}
                for d in plan["videos"] for q in d["items"]}
    reports = [c.read(p) for p in Path(jobs).rglob("private-controller/report.json")]
    if not reports:
        raise ValueError("No private-controller/report.json found under the supplied jobs directory")
    groups = {}
    for report in reports:
        if report["plan_id"] != plan["plan_id"]:
            raise ValueError("Found a report from a different frozen plan")
        key = json.dumps({"agent": report["agent"], "mode": report["evaluation_mode"]}, sort_keys=True)
        groups.setdefault(key, []).extend(report["rows"])
    result = {"synthetic": plan.get("synthetic_fixture", False), "plan_id": plan["plan_id"], "groups": [
        {**json.loads(key), "metrics": aggregate(rows, expected), "rows": rows} for key, rows in groups.items()]}
    c.put(out, result, exclusive=True)
    return {"output": str(Path(out).resolve()), "groups": len(result["groups"]), "synthetic": result["synthetic"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("prepare-smoke", "smoke"):
        p = sub.add_parser(command)
        p.add_argument("--out", type=Path, required=True)
        p.add_argument("--mode", choices=["single", "domain_chain"], default="single")
        p.add_argument("--harness", choices=["scripted", "command"], default="scripted")
        p.add_argument("--model", choices=["smoke/perfect", "smoke/omit", "smoke/error"], default="smoke/perfect")
        if command == "smoke":
            p.add_argument("--backend", choices=["local", "docker"], default="local")
    p = sub.add_parser("export")
    p.add_argument("--dataset", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--mode", choices=["single", "domain_chain"], default="single")
    p.add_argument("--domain", action="append")
    p.add_argument("--video-id", action="append")
    p.add_argument("--chain-seed", type=int, default=20261107)
    p = sub.add_parser("validate")
    p.add_argument("--tasks", type=Path, required=True)
    p = sub.add_parser("collect")
    p.add_argument("--plan", type=Path, required=True)
    p.add_argument("--jobs", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command in {"smoke", "prepare-smoke"}:
        out = args.out.resolve()
        prepared = prepare_smoke(out, args.mode, args.harness, args.model)
        if args.command == "prepare-smoke":
            result = prepared
        elif args.backend == "local":
            result = asyncio.run(_local_smoke(prepared, out, args.harness, args.model))
        else:
            harbor = shutil.which("harbor") or str(Path(sys.executable).parent / "harbor")
            # The generated job uses only the bundled driver, zero retries and no-network.
            raise SystemExit(subprocess.call([harbor, "run", "--config", str(out / "job.json")]))
    elif args.command == "export":
        out = args.out.resolve()
        if out.exists():
            raise FileExistsError(out)
        out.mkdir(parents=True)
        compiled = compile_dataset(args.dataset, out / "plan", domains=args.domain, video_ids=args.video_id,
                                   mode=args.mode, chain_seed=args.chain_seed)
        result = generate_tasks(compiled["plan"], out / "tasks")
        c.put(out / "prepared.json", result, exclusive=True)
    elif args.command == "validate":
        result = validate(args.tasks)
    else:
        result = collect(args.plan, args.jobs, args.out)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == "smoke" and args.backend == "local" and not result["all_verified"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
