"""Exercise hosted database retries, process replacement and owned shutdown."""

import asyncio
import io
import logging
import os
import signal
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from psycopg import OperationalError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from nyx import hosted  # noqa: E402


async def exercise_probe() -> None:
    connection = AsyncMock()
    with patch.object(hosted, "connect_postgres", return_value=connection):
        await hosted.probe_database("postgresql://fixture/nyx")
    connection.execute.assert_awaited_once_with("SELECT 1")
    connection.close.assert_awaited_once()

    async def stalled_query(_sql: str) -> None:
        await asyncio.Event().wait()

    connection.reset_mock()
    connection.execute.side_effect = stalled_query
    with (
        patch.object(hosted, "connect_postgres", return_value=connection),
        patch.object(hosted, "_PROBE_TIMEOUT", 0.05),
    ):
        try:
            await hosted.probe_database("postgresql://fixture/nyx")
        except TimeoutError:
            pass
        else:
            raise AssertionError("a stalled probe must time out")
    connection.close.assert_awaited_once()


async def exercise_restarts(folder: Path) -> None:
    program = folder / "crash_once.py"
    program.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "journal = Path(sys.argv[1])\n"
        "started = journal.exists()\n"
        "with journal.open('a') as output:\n"
        "    output.write(str(os.getpid()) + '\\n')\n"
        "raise SystemExit(0 if started else 7)\n",
        encoding="utf-8",
    )
    original_sleep = asyncio.sleep
    logger = logging.getLogger(hosted.__name__)
    secret = "postgresql://fixture:secret-value@fixture/nyx"
    for reset, expected in (
        (3600, [0.01, 0.02, 0.03, 0.03]),
        (5, [0.01, 0.02, 0.01, 0.02]),
    ):
        journal = folder / f"starts-{reset}.txt"
        delays: list[float] = []
        output = io.StringIO()
        probes = AsyncMock(side_effect=[
            OperationalError(secret), TimeoutError(), None,
            OperationalError(secret), None,
        ])

        async def wait(delay: float) -> None:
            delays.append(delay)
            await original_sleep(0)

        with (
            patch.dict(os.environ, {"NYX_DATABASE_URL": secret}),
            patch.object(hosted, "probe_database", probes),
            patch.object(hosted, "_INITIAL_DELAY", 0.01),
            patch.object(hosted, "_MAX_DELAY", 0.03),
            patch.object(hosted, "_RESET_SECONDS", reset),
            patch.object(hosted, "monotonic", side_effect=[0, 10, 10, 10]),
            patch.object(hosted.asyncio, "sleep", wait),
            patch.object(logger, "handlers", [logging.StreamHandler(output)]),
            patch.object(logger, "propagate", False),
        ):
            result = await hosted.supervise((
                sys.executable, str(program), str(journal),
            ))
        assert result == 0
        assert probes.await_count == 5
        assert delays == expected, delays
        pids = journal.read_text(encoding="utf-8").splitlines()
        assert len(pids) == len(set(pids)) == 2
        assert "secret-value" not in output.getvalue()


async def exercise_cancel_wait() -> None:
    for stall in (True, False):
        entered = asyncio.Event()

        async def probe(_url: str) -> None:
            entered.set()
            if stall:
                await asyncio.Event().wait()
            raise OperationalError("fixture offline")

        with (
            patch.dict(os.environ, {"NYX_DATABASE_URL": "postgresql://fixture/nyx"}),
            patch.object(hosted, "probe_database", probe),
            patch.object(hosted, "_INITIAL_DELAY", 60),
            patch.object(hosted, "_MAX_DELAY", 60),
            patch.object(hosted.asyncio, "create_subprocess_exec") as spawn,
        ):
            task = asyncio.create_task(hosted.supervise((sys.executable,)))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=5)
            spawn.assert_not_called()


async def wait_for_file(path: Path) -> None:
    async def wait() -> None:
        while not path.exists() or not path.read_text(encoding="utf-8"):
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), timeout=10)


async def exercise_cancel_process(folder: Path) -> None:
    spawn = asyncio.create_subprocess_exec
    processes: list[asyncio.subprocess.Process] = []

    async def capture(
        *args: Any, **kwargs: Any,
    ) -> asyncio.subprocess.Process:
        process = await spawn(*args, **kwargs)
        processes.append(process)
        return process

    modes = (False,) if os.name == "nt" else (False, True)
    for ignore_term in modes:
        marker = folder / f"running-{ignore_term}.txt"
        code = (
            "import os, signal, sys, time; "
            + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_term else "")
            + "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"
        )
        with (
            patch.object(hosted.asyncio, "create_subprocess_exec", capture),
            patch.object(hosted, "_SHUTDOWN_TIMEOUT", 0.1),
        ):
            task = asyncio.create_task(hosted.supervise((
                sys.executable, "-c", code, str(marker),
            )))
            try:
                await wait_for_file(marker)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=5)
        assert processes[-1].returncode is not None
        if ignore_term:
            assert processes[-1].returncode == -signal.SIGKILL
    assert len(processes) == len(modes)


async def exercise_signal(folder: Path) -> None:
    if os.name == "nt":
        return
    marker = folder / "signal-child.txt"
    wrapper = folder / "signal-supervisor.py"
    child_code = (
        "import os, sys, time; "
        "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"
    )
    command = (sys.executable, "-c", child_code, str(marker))
    wrapper.write_text(
        "import asyncio, sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from nyx import hosted\n"
        "supervise = hosted.supervise\n"
        "async def fixture(_command):\n"
        f"    return await supervise({command!r})\n"
        "hosted.supervise = fixture\n"
        "raise SystemExit(asyncio.run(hosted.main()))\n",
        encoding="utf-8",
    )
    process = await asyncio.create_subprocess_exec(sys.executable, str(wrapper))
    try:
        await wait_for_file(marker)
        process.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(process.wait(), timeout=10) == 0
        pid = int(marker.read_text(encoding="utf-8"))
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("the stopped supervisor left its child alive")
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def exercise_cancel_spawn() -> None:
    spawned = asyncio.Event()
    release = asyncio.Event()
    spawn = asyncio.create_subprocess_exec
    processes: list[asyncio.subprocess.Process] = []

    async def delayed_spawn(
        *args: Any, **kwargs: Any,
    ) -> asyncio.subprocess.Process:
        process = await spawn(*args, **kwargs)
        processes.append(process)
        spawned.set()
        await release.wait()
        return process

    with patch.object(hosted.asyncio, "create_subprocess_exec", delayed_spawn):
        task = asyncio.create_task(hosted.supervise((
            sys.executable, "-c", "import time; time.sleep(60)",
        )))
        try:
            await asyncio.wait_for(spawned.wait(), timeout=5)
        finally:
            task.cancel()
            release.set()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
    assert len(processes) == 1
    assert processes[0].returncode is not None


async def exercise_invalid_policy() -> None:
    with (
        patch.object(hosted, "_INITIAL_DELAY", 0),
        patch.object(hosted.asyncio, "create_subprocess_exec") as spawn,
    ):
        try:
            await hosted.supervise((sys.executable,))
        except ValueError:
            pass
        else:
            raise AssertionError("invalid retry policy must fail")
        spawn.assert_not_called()


async def main() -> None:
    with (
        tempfile.TemporaryDirectory(prefix="nyx-hosted-recovery-") as directory,
        patch.dict(os.environ, {"NYX_DATABASE_URL": ""}),
    ):
        folder = Path(directory)
        await exercise_probe()
        await exercise_restarts(folder)
        await exercise_cancel_wait()
        await exercise_cancel_process(folder)
        await exercise_signal(folder)
        await exercise_cancel_spawn()
        await exercise_invalid_policy()
    print(
        "PASS hosted recovery: probe timeout, database outage, crash restart, "
        "capped backoff, recovery reset, secret redaction and owned shutdown"
    )


if __name__ == "__main__":
    asyncio.run(main())
