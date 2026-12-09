"""Harbor filesystem adapter and an explicitly unisolated fixture test double."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path, PurePosixPath
import re
import shutil
from types import SimpleNamespace


class HarborSandbox:
    """Delegate operations to the real Harbor environment assigned to this trial."""

    def __init__(self, environment):
        self.environment = environment

    async def upload_file(self, local, remote):
        await self.environment.upload_file(source_path=Path(local), target_path=str(remote))

    async def download_file(self, remote, local):
        local = Path(local)
        local.parent.mkdir(parents=True, exist_ok=True)
        await self.environment.download_file(source_path=str(remote), target_path=local)

    async def upload_dir(self, local, remote):
        await self.environment.upload_dir(source_dir=Path(local), target_dir=str(remote))

    async def exec(self, command, cwd=None, env=None, timeout_sec=None):
        return await self.environment.exec(
            command=command, cwd=cwd, env=env, timeout_sec=timeout_sec
        )


class LocalSandbox:
    """NOT a sandbox: run only the bundled synthetic fixture in a temporary root.

    This test double exercises the coordinator's I/O contract without Docker.
    It offers no process, filesystem or network isolation. JSON uploads are
    byte-preserving; the fixture driver maps its own JSON paths using
    VIDEO_SANDBOX_ROOT. Never use this class for a real or untrusted harness.
    """

    is_test_double = True
    _PREFIXES = ("/workspace", "/observations", "/logs", "/tests", "/solution", "/opt/harbor-video")

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        for prefix in self._PREFIXES:
            self.path(prefix).mkdir(parents=True, exist_ok=True)

    def path(self, remote):
        value = PurePosixPath(str(remote))
        if not value.is_absolute() or ".." in value.parts:
            raise ValueError(f"Expected an absolute sandbox path without '..': {remote}")
        result = self.root.joinpath(*value.parts[1:])
        if not result.resolve().is_relative_to(self.root):
            raise ValueError(f"Sandbox test path escapes its fixture root: {remote}")
        return result

    async def upload_file(self, local, remote):
        target = self.path(remote)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(local), target)

    async def download_file(self, remote, local):
        local = Path(local)
        local.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.path(remote), local)

    async def upload_dir(self, local, remote):
        shutil.copytree(Path(local), self.path(remote), dirs_exist_ok=True)

    def _translate(self, text):
        # Replace whole remote path prefixes; /workspace-other remains untouched.
        pattern = r"(?<![A-Za-z0-9_/.-])(" + "|".join(re.escape(p) for p in self._PREFIXES) + r")(?=/|[^A-Za-z0-9_.-]|$)"
        return re.sub(pattern, lambda match: str(self.path(match.group(1))), str(text))

    async def exec(self, command, cwd=None, env=None, timeout_sec=None):
        effective_env = dict(os.environ)
        effective_env.update({k: self._translate(v) for k, v in (env or {}).items()})
        effective_env["VIDEO_SANDBOX_ROOT"] = str(self.root)
        working_dir = self.path(cwd or "/workspace")
        working_dir.mkdir(parents=True, exist_ok=True)
        process = await asyncio.create_subprocess_exec(
            "/bin/bash", "-c", self._translate(command), cwd=working_dir,
            env=effective_env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_sec)
        except (TimeoutError, asyncio.CancelledError):
            import signal
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.communicate()
            raise
        return SimpleNamespace(
            stdout=stdout.decode(errors="replace"), stderr=stderr.decode(errors="replace"),
            return_code=process.returncode,
        )
