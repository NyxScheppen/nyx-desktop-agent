"""Private process and command protocol for the companionship sandbox."""

from __future__ import annotations

import asyncio
import json
import os
import struct
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from uuid import uuid4

from nyx.config import Config
from nyx.policy import policy

_RESPONSE_TIMEOUT = policy("eval", "sandbox.response_timeout_seconds", int)
_SHUTDOWN_TIMEOUT = policy("eval", "sandbox.shutdown_timeout_seconds", int)
_FRAME = struct.Struct("!I")


class SandboxUnavailable(RuntimeError):
    pass


class SandboxRestarted(RuntimeError):
    pass


class Sandbox:
    """Own one isolated runtime for this host, accessed only through its pipes."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._lock = asyncio.Lock()
        self._directory: TemporaryDirectory[str] | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._session: str | None = None
        self._closed = False

    async def start(self) -> dict[str, Any]:
        async with self._lock:
            if self._closed:
                raise SandboxRestarted
            if self._process is not None and self._process.returncode is None:
                return await self._request("snapshot")
            await self._stop()
            self._session = str(uuid4())
            self._directory = TemporaryDirectory(prefix="nyx-sandbox-")
            # Pass only the environment needed to start the child.
            environment = {
                key: os.environ[key]
                for key in ("SYSTEMROOT", "WINDIR", "PATH", "LANG", "LC_ALL")
                if key in os.environ
            }
            environment.update({
                "PYTHONUTF8": "1",
                "TEMP": self._directory.name,
                "TMP": self._directory.name,
                "TMPDIR": self._directory.name,
            })
            args = [sys.executable]
            if not getattr(sys, "frozen", False):
                environment["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
                args.extend(("-m", "nyx.main"))
            try:
                self._process = await asyncio.create_subprocess_exec(
                    *args, "--sandbox-worker",
                    cwd=self._directory.name, env=environment,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                return await self._request(
                    "start", config=asdict(self._config),
                    api_key=os.environ.get(self._config.llm.api_key_env, ""),
                )
            except asyncio.CancelledError:
                await self._stop()
                raise
            except (OSError, SandboxUnavailable):
                await self._stop()
                raise SandboxUnavailable from None

    async def command(
        self, session: str, operation: str, **data: object,
    ) -> dict[str, Any]:
        async with self._lock:
            if (
                self._closed or self._session != session or self._process is None
                or self._process.returncode is not None
            ):
                raise SandboxRestarted
            return await self._request(operation, **data)

    async def _request(self, operation: str, **data: object) -> dict[str, Any]:
        process = self._process
        assert process is not None and process.stdin and process.stdout
        try:
            async with asyncio.timeout(_RESPONSE_TIMEOUT):
                wire = json.dumps({"operation": operation, **data}).encode() + b"\n"
                process.stdin.write(wire)
                await process.stdin.drain()
                header = await process.stdout.readexactly(_FRAME.size)
                (length,) = _FRAME.unpack(header)
                raw = await process.stdout.readexactly(length)
                result = cast(dict[str, Any], json.loads(raw))
        except asyncio.CancelledError:
            await self._stop()
            raise
        except (OSError, ValueError, EOFError, TimeoutError):
            await self._stop()
            raise SandboxUnavailable from None
        if not result["ok"]:
            raise SandboxUnavailable
        return {"session": self._session, **result["data"]}

    async def close(self) -> None:
        self._closed = True
        if self._lock.locked() and self._process and self._process.returncode is None:
            try:
                self._process.kill()
            except ProcessLookupError:
                pass
        async with self._lock:
            await self._stop()

    async def _stop(self) -> None:
        process, self._process = self._process, None
        self._session = None
        try:
            if process is not None:
                try:
                    await asyncio.wait_for(process.communicate(), _SHUTDOWN_TIMEOUT)
                except TimeoutError:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.communicate()
        finally:
            if self._directory is not None:
                await asyncio.to_thread(self._directory.cleanup)
                self._directory = None


async def run_worker() -> None:
    """Run the pipe protocol in a child with its own clock and local resources."""
    from nyx.sandbox_worker import Worker

    output = sys.stdout.buffer
    sys.stdout = sys.stderr
    worker = Worker()
    try:
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            try:
                result = {"ok": True, "data": await worker.execute(json.loads(line))}
                wire = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
            except Exception:
                # Keep child prompts and secrets out of error responses.
                wire = b'{"ok":false}'
            try:
                output.write(_FRAME.pack(len(wire)) + wire)
                output.flush()
            except BrokenPipeError:
                break
    finally:
        await worker.close()