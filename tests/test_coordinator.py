"""Offline coordinator regressions: synthetic media only, no providers or Docker."""
import asyncio
import json
from pathlib import Path
import sys

import pytest

from harbor_video import coordinator
from harbor_video.dataset import compile_dataset
from harbor_video.fixtures import create_fixture
from harbor_video.sandbox import LocalSandbox
from harbor_video.tasks import generate_tasks
from harbor_video.vendor import controller as c
from harbor_video.vendor.media_primitives import ffmpeg


@pytest.fixture(scope="module")
def dataset(tmp_path_factory):
    try:
        ffmpeg()
    except RuntimeError as error:
        pytest.skip(str(error))
    return create_fixture(tmp_path_factory.mktemp("coordinator-fixture") / "dataset")


def prepare(dataset, root, mode="single", first_fine=False):
    compiled = compile_dataset(dataset, root / "plan", mode=mode)
    plan_path = Path(compiled["plan"])
    if first_fine:
        # A synthetic independent one-question plan exercises binding a SID
        # before the first answer's image transport has completed.
        plan = c.read(plan_path)
        plan["condition"]["scoring"] = "independent"
        plan["videos"] = plan["videos"][:1]
        plan["videos"][0]["items"] = [plan["videos"][0]["items"][1]]
        c.put(plan_path, plan)
    generated = generate_tasks(plan_path, root / "tasks")
    return [c.read(Path(task) / "private/trajectory.json") for task in generated["tasks"]]


class RecordingSandbox(LocalSandbox):
    def __init__(self, root, *, fail_png_once=False):
        super().__init__(root)
        self.driver_calls = 0
        self.uploaded = []
        self.fail_png_once = fail_png_once

    async def upload_file(self, local, remote):
        self.uploaded.append(str(remote))
        await super().upload_file(local, remote)

    async def exec(self, command, **kwargs):
        if "--request" in command:
            self.driver_calls += 1
        return await super().exec(command, **kwargs)

    async def download_file(self, remote, local):
        if self.fail_png_once and str(remote).endswith(".png"):
            self.fail_png_once = False
            raise OSError("Synthetic PNG transport interruption")
        await super().download_file(remote, local)


async def make_sandbox(root, **kwargs):
    sandbox = RecordingSandbox(root, **kwargs)
    await sandbox.upload_file(Path(coordinator.__file__).with_name("smoke_driver.py"),
                              "/opt/harbor-video/smoke_driver.py")
    return sandbox


async def run(trajectory, work, sandbox, model="smoke/perfect"):
    return await coordinator.run_trajectory(
        trajectory, work, sandbox, model=model,
        driver_command=[sys.executable, "/opt/harbor-video/smoke_driver.py"],
    )


def assert_synthetic_complete(summary, expected, asked, skipped):
    assert summary["status"] == "complete", summary
    assert summary["protocol_valid"] is True
    assert summary["smoke"] is True
    assert summary["benchmark_score"] is None
    assert summary["coverage"] == {
        "expected": expected, "observed": expected, "complete": True,
        "committed": expected, "asked": asked, "gated_zero": skipped, "ungraded": 0,
    }
    assert summary["usage"]["physical_requests"] == 0


def test_single_video_tasks_cover_all_questions_and_resume_without_resend(dataset, tmp_path):
    async def exercise():
        trajectories = prepare(dataset, tmp_path)
        results = []
        for index, trajectory in enumerate(trajectories):
            work = tmp_path / f"trial-{index}"
            sandbox = await make_sandbox(tmp_path / f"sandbox-{index}")
            summary = await run(trajectory, work, sandbox)
            assert_synthetic_complete(summary, 4, 3, 1)
            assert sandbox.driver_calls == 3
            if index == 0:
                saved = await run(trajectory, work, sandbox)
                assert saved == summary
                assert sandbox.driver_calls == 3
            # The test double receives the driver, released media and public
            # requests, with no private plan, reference image or answer labels.
            assert not any("reference" in name or "private" in name or "plan.json" in name
                           for name in sandbox.uploaded)
            for request in sandbox.path("/workspace/input").glob("*.json"):
                text = request.read_text()
                assert "reference_answer" not in text
                assert str(dataset) not in text
            results.append(summary)
        assert sum(row["coverage"]["expected"] for row in results) == 20
        assert sum(row["coverage"]["asked"] for row in results) == 15
        assert sum(row["coverage"]["gated_zero"] for row in results) == 5
        assert len({row["session_id"] for row in results}) == 5
    asyncio.run(exercise())


def test_chain_retains_same_sid_for_fifteen_asked_turns(dataset, tmp_path):
    async def exercise():
        trajectory, = prepare(dataset, tmp_path, mode="domain_chain")
        sandbox = await make_sandbox(tmp_path / "sandbox")
        work = tmp_path / "work"
        summary = await run(trajectory, work, sandbox)
        assert_synthetic_complete(summary, 20, 15, 5)
        assert sandbox.driver_calls == 15
        history = c.read(sandbox.path("/workspace/harness/session.json"))
        assert len(history["messages"]) == 15
        commits = [c.read(path) for path in (work / "trajectory/private/commits").glob("*/record.json")]
        assert len(commits) == 20
        assert {row["runtime_id"] for row in commits} == {summary["session_id"]}
        requests = [c.read(path) for path in (work / "driver").glob("*/request.json")]
        assert sum(row["resume_session_id"] is None for row in requests) == 1
        assert all(row["resume_session_id"] in {None, summary["session_id"]} for row in requests)
    asyncio.run(exercise())


def test_driver_infrastructure_error_stays_pending_without_zero_or_retry(dataset, tmp_path):
    async def exercise():
        trajectory = prepare(dataset, tmp_path)[0]
        sandbox = await make_sandbox(tmp_path / "sandbox")
        work = tmp_path / "work"
        first = await run(trajectory, work, sandbox, model="smoke/error")
        second = await run(trajectory, work, sandbox, model="smoke/error")
        for summary in (first, second):
            assert summary["status"] == "infrastructure_pending"
            assert summary["benchmark_score"] is None
            assert summary["coverage"]["committed"] == 0
            assert summary["coverage"]["observed"] == 0
            assert summary["coverage"]["gated_zero"] == 0
        assert sandbox.driver_calls == 1
        assert c.current(work / "trajectory")[0]["position"] == 0
        assert not list((work / "trajectory/private/commits").glob("*/record.json"))
    asyncio.run(exercise())


def test_first_bound_turn_recovers_saved_response_after_png_transport_failure(dataset, tmp_path):
    async def exercise():
        trajectory, = prepare(dataset, tmp_path, first_fine=True)
        sandbox = await make_sandbox(tmp_path / "sandbox", fail_png_once=True)
        work = tmp_path / "work"
        first = await run(trajectory, work, sandbox)
        assert first["status"] == "infrastructure_pending"
        assert "PNG transport interruption" in first["error"]
        assert first["session_id"] is not None
        assert c.current(work / "trajectory")[0]["position"] == 0
        request_path = work / "driver/q_0001/request.json"
        original_request = request_path.read_bytes()
        assert json.loads(original_request)["resume_session_id"] is None
        assert (work / "driver/q_0001/response.json").is_file()
        second = await run(trajectory, work, sandbox)
        assert_synthetic_complete(second, 1, 1, 0)
        assert second["session_id"] == first["session_id"]
        assert request_path.read_bytes() == original_request
        assert sandbox.driver_calls == 1
    asyncio.run(exercise())


def test_synthetic_fixture_cannot_run_as_a_real_model(dataset, tmp_path):
    async def exercise():
        trajectory = prepare(dataset, tmp_path)[0]
        sandbox = await make_sandbox(tmp_path / "sandbox")
        with pytest.raises(ValueError, match="Synthetic fixtures"):
            await coordinator.run_trajectory(trajectory, tmp_path / "work", sandbox,
                                             harness="command", model="real/model",
                                             driver_command=["python", "/opt/real-driver.py"])
        assert sandbox.driver_calls == 0
    asyncio.run(exercise())


def test_local_test_double_rejects_untrusted_driver(dataset, tmp_path):
    async def exercise():
        trajectory = prepare(dataset, tmp_path)[0]
        sandbox = await make_sandbox(tmp_path / "sandbox")
        with pytest.raises(ValueError, match="(?i)test.double|bundled|local"):
            await coordinator.run_trajectory(trajectory, tmp_path / "work", sandbox,
                                             driver_command=[sys.executable, "/opt/untrusted-driver.py"])
        assert sandbox.driver_calls == 0
    asyncio.run(exercise())
