import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from harbor_video.sandbox import HarborSandbox, LocalSandbox
from harbor_video.tasks import generate_tasks
from harbor_video.verifier_template import sign_summary, verify


def _plan(tmp_path, chain=False):
    docs = [{"video": {"id": f"v{i}", "domain": "test-domain"},
             "items": [{"id": f"q{i}", "secret_ground_truth": "PRIVATE-GT-MARKER"}]} for i in range(5 if chain else 2)]
    plan = {"plan_id": "test-plan", "dataset": str(tmp_path / "dataset"),
            "evaluation_mode": "domain_chain" if chain else "single", "videos": docs,
            "chain_orders": {"test-domain": [f"v{i}" for i in range(5)]} if chain else {},
            "condition": {"wall_seconds_per_question": 60}}
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    return path


@pytest.mark.parametrize("chain,count", [(False, 2), (True, 1)])
def test_tasks_keep_private_plan_out_of_build_context(tmp_path, chain, count):
    plan_path = _plan(tmp_path, chain)
    original = plan_path.read_bytes()
    generated = generate_tasks(plan_path, tmp_path / "tasks")
    assert generated["count"] == count
    assert plan_path.read_bytes() == original
    for task_path in generated["tasks"]:
        task = Path(task_path)
        assert {p.name for p in (task / "environment").iterdir()} == {"Dockerfile", "smoke_driver.py"}
        assert "PRIVATE-GT-MARKER" not in "".join(p.read_text() for p in (task / "environment").iterdir())
        descriptor = json.loads((task / "private/trajectory.json").read_text())
        assert descriptor["plan_path"] == str(plan_path.resolve())
        assert descriptor["identity"]["domain"] == "test-domain"
        assert descriptor["evaluation_mode"] == ("domain_chain" if chain else "single")
        assert (task / "private/verification.key").read_bytes() == (task / "tests/verification.key").read_bytes()
        assert len((task / "private/verification.key").read_bytes()) == 32
        assert not (task / "environment/verification.key").exists()
        config = (task / "task.toml").read_text()
        assert 'environment_mode = "separate"' in config
        assert 'source = "/workspace/output"' in config
        assert 'network_mode = "no-network"' in config
    with pytest.raises(FileExistsError):
        generate_tasks(plan_path, tmp_path / "tasks")


def test_tasks_reject_broken_chain_before_writing(tmp_path):
    plan_path = _plan(tmp_path, True)
    plan = json.loads(plan_path.read_text())
    plan["chain_orders"]["test-domain"].pop()
    plan_path.write_text(json.dumps(plan))
    with pytest.raises(ValueError, match="exactly five"):
        generate_tasks(plan_path, tmp_path / "tasks")
    assert not (tmp_path / "tasks").exists()


def test_tasks_require_explicit_model_endpoint_allowlist(tmp_path):
    plan_path = _plan(tmp_path)
    with pytest.raises(ValueError, match="requires"):
        generate_tasks(plan_path, tmp_path / "bad", allowed_hosts=["model.example"])
    generated = generate_tasks(plan_path, tmp_path / "tasks", network_mode="allowlist", allowed_hosts=["model.example"])
    config = (Path(generated["tasks"][0]) / "task.toml").read_text()
    assert 'network_mode = "allowlist"' in config
    assert 'allowed_hosts = ["model.example"]' in config


def _summary(**changes):
    result = {"status": "complete", "smoke": True, "protocol_valid": True,
              "benchmark_score": None, "coverage": {"expected": 4, "observed": 4, "complete": True}}
    result.update(changes)
    return result


def test_verifier_smoke_never_emits_benchmark_score(tmp_path):
    summary = tmp_path / "results.json"
    summary.write_text(json.dumps(_summary(benchmark_score=0.75)))
    logs = tmp_path / "logs"
    assert verify(summary, logs)
    assert json.loads((logs / "reward.json").read_text()) == {"protocol_valid": 1.0}


@pytest.mark.parametrize("changes", [
    {"status": "infrastructure_pending"},
    {"protocol_valid": False},
    {"coverage": {"expected": 4, "observed": 3, "complete": False}},
    {"coverage": {"expected": 4, "observed": 3, "complete": True}},
    {"smoke": False, "benchmark_score": None},
    {"smoke": False, "benchmark_score": float("nan")},
])
def test_verifier_pending_has_no_zero_score_or_stale_reward(tmp_path, changes):
    summary = tmp_path / "results.json"
    summary.write_text(json.dumps(_summary(**changes)))
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "reward.json").write_text('{"benchmark_score": 1}')
    (logs / "reward.txt").write_text("1")
    assert not verify(summary, logs)
    assert not (logs / "reward.json").exists()
    assert not (logs / "reward.txt").exists()
    status = json.loads((logs / "status.json").read_text())
    assert status["benchmark_score"] is None
    assert status["status"] == "infrastructure_pending"


def test_verifier_complete_benchmark(tmp_path):
    summary = tmp_path / "results.json"
    key = tmp_path / "verification.key"
    key.write_bytes(b"k" * 32)
    summary.write_text(json.dumps(sign_summary(_summary(smoke=False, benchmark_score=0.625), key.read_bytes())))
    logs = tmp_path / "logs"
    assert verify(summary, logs, key_path=key)
    assert json.loads((logs / "reward.json").read_text()) == {"benchmark_score": 0.625}


@pytest.mark.parametrize("tampering", ["score", "coverage", "classification", "remove", "wrong_key"])
def test_verifier_rejects_sut_tampering(tmp_path, tampering):
    key = tmp_path / "verification.key"
    key.write_bytes(b"a" * 32)
    signed = sign_summary(_summary(smoke=False, benchmark_score=0.5), key.read_bytes())
    if tampering == "score":
        signed["benchmark_score"] = 1
    elif tampering == "coverage":
        signed["coverage"]["expected"] = 999
    elif tampering == "classification":
        signed["smoke"] = True
    elif tampering == "remove":
        signed.pop("attestation")
    else:
        key.write_bytes(b"b" * 32)
    summary = tmp_path / "results.json"
    summary.write_text(json.dumps(signed))
    logs = tmp_path / "logs"
    assert not verify(summary, logs, key_path=key)
    assert not (logs / "reward.json").exists()


def test_formal_verifier_requires_key_and_signing_preserves_input(tmp_path):
    original = _summary(smoke=False, benchmark_score=0.5)
    signed = sign_summary(original, b"x" * 32)
    assert "attestation" not in original
    assert "attestation" in signed
    summary = tmp_path / "results.json"
    summary.write_text(json.dumps(original))
    assert not verify(summary, tmp_path / "logs")
    assert not verify(summary, tmp_path / "missing-key-logs", key_path=tmp_path / "missing.key")


def test_local_test_double_preserves_uploaded_json_and_maps_execution(tmp_path):
    async def run():
        sandbox = LocalSandbox(tmp_path / "local")
        assert sandbox.is_test_double
        request = tmp_path / "request.json"
        request.write_bytes(b'{"observation": "/observations/frame.png", "output": "/workspace/output"}\n')
        await sandbox.upload_file(request, "/workspace/input/request.json")
        assert sandbox.path("/workspace/input/request.json").read_bytes() == request.read_bytes()
        result = await sandbox.exec("cat /workspace/input/request.json")
        assert result.return_code == 0
        assert result.stdout.encode() == request.read_bytes()
        result = await sandbox.exec('printf "%s" "$VIDEO_SANDBOX_ROOT"')
        assert result.stdout == str(sandbox.root)
        downloaded = tmp_path / "downloaded.json"
        await sandbox.download_file("/workspace/input/request.json", downloaded)
        assert downloaded.read_bytes() == request.read_bytes()
        with pytest.raises(ValueError):
            sandbox.path("/workspace/../../private")
    asyncio.run(run())


def test_harbor_filesystem_adapter_uses_actual_environment_contract(tmp_path):
    calls = []

    class RecordingEnvironment:
        async def upload_file(self, **kwargs):
            calls.append(("upload", kwargs))

        async def download_file(self, **kwargs):
            calls.append(("download", kwargs))

        async def exec(self, **kwargs):
            calls.append(("exec", kwargs))
            return SimpleNamespace(stdout="ok", stderr="", return_code=0)

    async def run():
        sandbox = HarborSandbox(RecordingEnvironment())
        local = tmp_path / "test.txt"
        await sandbox.upload_file(local, "/workspace/test.txt")
        await sandbox.download_file("/workspace/test.txt", local)
        result = await sandbox.exec("cat test.txt", cwd="/workspace", env={"KEY": "value"}, timeout_sec=3)
        assert result.return_code == 0
        assert calls[0] == ("upload", {"source_path": local, "target_path": "/workspace/test.txt"})
        assert calls[1] == ("download", {"source_path": "/workspace/test.txt", "target_path": local})
        assert calls[2][1]["timeout_sec"] == 3
    asyncio.run(run())


def test_agent_is_real_harbor_class_and_parses_command_json(tmp_path):
    pytest.importorskip("harbor")
    from harbor.agents.base import BaseAgent
    from harbor_video.agent import VideoPipelineAgent
    agent = VideoPipelineAgent(logs_dir=tmp_path / "logs", task_dir=tmp_path,
                               driver_command='["python", "/opt/driver.py", "--request", "{request}"]')
    assert isinstance(agent, BaseAgent)
    assert agent.run_options["driver_command"][0] == "python"
    assert agent.private_workdir == tmp_path / "private-controller"
    assert not agent.private_workdir.is_relative_to(agent.logs_dir)
    with pytest.raises(ValueError, match="nonempty JSON array"):
        VideoPipelineAgent(logs_dir=tmp_path / "logs", task_dir=tmp_path, driver_command='[]')


def test_real_agent_resolves_task_and_keeps_controller_outside_mounted_logs(tmp_path, monkeypatch):
    pytest.importorskip("harbor")
    from harbor.models.agent.context import AgentContext
    from harbor_video.agent import VideoPipelineAgent
    from harbor_video import coordinator

    task = tmp_path / "task"
    (task / "private").mkdir(parents=True)
    (task / "environment").mkdir()
    (task / "private/trajectory.json").write_text('{"plan_id": "fixture"}')
    (task / "private/verification.key").write_bytes(b"s" * 32)
    trial = tmp_path / "trial"
    seen = []

    async def fake_run(**kwargs):
        private = kwargs["workdir"]
        assert not private.is_relative_to(trial / "agent")
        assert kwargs["trajectory"]["plan_id"] == "fixture"
        private.mkdir(parents=True)
        (private / "report.json").write_text('PRIVATE-GT-MARKER')
        return _summary(usage={"n_input_tokens": 0, "n_cache_tokens": 0, "n_output_tokens": 0, "cost_usd": 0})

    class Environment:
        environment_dir = task / "environment"

        async def upload_file(self, source_path, target_path):
            seen.append((target_path, Path(source_path).read_text()))

    monkeypatch.setattr(coordinator, "run_trajectory", fake_run)
    agent = VideoPipelineAgent(logs_dir=trial / "agent", model_name="smoke/perfect")
    context = AgentContext()
    asyncio.run(agent.run("fixture", Environment(), context))
    assert seen[0][0] == "/workspace/output/results.json"
    assert "PRIVATE-GT-MARKER" not in seen[0][1]
    assert not (trial / "agent/controller").exists()
    assert context.cost_usd == 0
    assert context.metadata["usage_scope"] == "sut_only"
