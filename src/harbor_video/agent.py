"""Real Harbor external agent; private controller state stays on the host."""

from __future__ import annotations

import json
import math
from pathlib import Path

from harbor.agents.base import BaseAgent
from harbor.models.agent.context import AgentContext

from .sandbox import HarborSandbox
from .verifier_template import sign_summary


def _json_option(value, expected, label):
    if isinstance(value, str):
        value = json.loads(value)
    if value is not None and not isinstance(value, expected):
        raise ValueError(f"{label} must be a JSON {expected.__name__}")
    if isinstance(value, list) and (not value or not all(isinstance(v, str) and v for v in value)):
        raise ValueError(f"{label} must be a nonempty JSON array of nonempty strings")
    if isinstance(value, dict) and not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise ValueError(f"{label} must map strings to strings")
    return value


class VideoPipelineAgent(BaseAgent):
    """Keep the causal controller outside the SUT's Harbor environment."""

    @staticmethod
    def name():
        return "video-pipeline"

    def version(self):
        return "0.1.0"

    def __init__(self, logs_dir, task_dir=None, model_name=None, harness="scripted",
                 driver_command=None, checker_command=None, grader_command=None,
                 effort="max", context_tokens=1_000_000, max_output_tokens=128_000,
                 api_env=None, **kwargs):
        # This adapter passes the exact identifier to its external driver. Avoid
        # LiteLLM provider guessing, credential lookup or pricing downloads.
        kwargs["skip_model_parsing"] = True
        super().__init__(logs_dir=Path(logs_dir), model_name=model_name, **kwargs)
        if harness not in {"scripted", "command"}:
            raise ValueError("harness must be scripted or command")
        self.task_dir = Path(task_dir) if task_dir is not None else None
        self.harness = harness
        # Harbor's default Docker mounts expose logs_dir as /logs/agent.
        # Keep all plans, labels and the controller outside that mounted tree.
        self.private_workdir = self.logs_dir.parent / "private-controller"
        model_env = dict(self.extra_env)
        model_env.update(_json_option(api_env, dict, "api_env") or {})
        self.run_options = {
            "driver_command": _json_option(driver_command, list, "driver_command"),
            "checker_command": _json_option(checker_command, list, "checker_command"),
            "grader_command": _json_option(grader_command, list, "grader_command"),
            "api_env": model_env,
            "effort": str(effort), "context_tokens": int(context_tokens),
            "max_output_tokens": int(max_output_tokens),
        }

    async def setup(self, environment):
        # No inference, controller upload or dataset mount during setup.
        result = await environment.exec(command="mkdir -p /workspace/output")
        if result.return_code:
            raise RuntimeError("Could not initialize the trial output directory")

    async def run(self, instruction, environment, context: AgentContext):
        from .coordinator import run_trajectory

        # Harbor injects task_dir only into its built-in oracle agent. For this
        # custom agent, environment_dir is the real task's build directory.
        task_dir = self.task_dir or Path(environment.environment_dir).parent
        trajectory = json.loads((task_dir / "private" / "trajectory.json").read_text())
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        summary = await run_trajectory(
            trajectory=trajectory, workdir=self.private_workdir,
            sandbox=HarborSandbox(environment), harness=self.harness,
            model=self.model_name or "smoke/perfect", **self.run_options,
        )
        summary = sign_summary(summary, (task_dir / "private" / "verification.key").read_bytes())
        report_path = self.logs_dir / "results.json"
        report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        await environment.upload_file(source_path=report_path, target_path="/workspace/output/results.json")
        usage = summary.get("usage") or {}
        for field in ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd"):
            value = usage.get(field)
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                    raise ValueError(f"Invalid SUT usage field {field}")
                if field != "cost_usd" and not isinstance(value, int):
                    raise ValueError(f"Token usage field {field} must be an integer")
            setattr(context, field, value)
        context.metadata = {
            "status": summary.get("status"), "smoke": summary.get("smoke"),
            "protocol_valid": summary.get("protocol_valid"), "harness": self.harness,
            "summary_file": "results.json", "usage_scope": "sut_only",
        }


# Convenient stable alias for hand-written Harbor configs.
HarborVideoAgent = VideoPipelineAgent
