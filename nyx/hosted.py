"""Supervise the hosted backend across database outages and process crashes."""

import asyncio
import logging
import os
import signal
import sys
from collections.abc import Sequence
from contextlib import suppress
from time import monotonic
from types import FrameType

from psycopg import Error as PostgresError

from nyx.db import connect_postgres, resolve_postgres_url
from nyx.policy import policy

_INITIAL_DELAY = policy(
    "runtime", "hosted.retry_initial_seconds", float,
)
_MAX_DELAY = policy(
    "runtime", "hosted.retry_max_seconds", float,
)
_MULTIPLIER = policy(
    "runtime", "hosted.retry_multiplier", float,
)
_RESET_SECONDS = policy(
    "runtime", "hosted.restart_reset_seconds", float,
)
_SHUTDOWN_TIMEOUT = policy(
    "runtime", "hosted.shutdown_timeout_seconds", float,
)
_PROBE_TIMEOUT = policy(
    "storage", "recovery.probe_timeout_seconds", float,
)


async def probe_database(url: str) -> None:
    """Check a fresh connection without touching application state."""
    async with asyncio.timeout(_PROBE_TIMEOUT):
        connection = await connect_postgres(url)
        try:
            await connection.execute("SELECT 1")
        finally:
            await connection.close()


async def stop_process(process: asyncio.subprocess.Process) -> None:
    """Reap the owned backend and its process group before another starts."""
    with suppress(ProcessLookupError):
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGTERM)
        elif process.returncode is None:
            process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=_SHUTDOWN_TIMEOUT)
    except TimeoutError:
        logging.getLogger(__name__).error(
            policy("runtime", "hosted.copy.shutdown_timeout", str), process.pid,
        )
    finally:
        with suppress(ProcessLookupError):
            if os.name != "nt":
                os.killpg(process.pid, signal.SIGKILL)
            elif process.returncode is None:
                process.kill()
        await process.wait()


async def supervise(command: Sequence[str]) -> int:
    """Retry connection probes and failed processes with capped backoff."""
    if (
        min(_INITIAL_DELAY, _RESET_SECONDS, _SHUTDOWN_TIMEOUT, _PROBE_TIMEOUT) <= 0
        or _MAX_DELAY < _INITIAL_DELAY
        or _MULTIPLIER <= 1
    ):
        raise ValueError(policy("runtime", "hosted.copy.invalid_policy", str))
    url = resolve_postgres_url()
    delay = _INITIAL_DELAY
    logger = logging.getLogger(__name__)
    while True:
        try:
            if url is not None:
                await probe_database(url)
        except (PostgresError, OSError, TimeoutError) as error:
            # Driver messages can contain credentials and connection URLs.
            logger.warning(
                policy("runtime", "hosted.copy.database_retry", str),
                type(error).__name__, delay,
            )
        else:
            started = monotonic()
            spawning = asyncio.create_task(asyncio.create_subprocess_exec(
                *command, start_new_session=os.name != "nt",
            ))
            try:
                process = await asyncio.shield(spawning)
            except asyncio.CancelledError:
                process = await spawning
                await stop_process(process)
                raise
            logger.info(
                policy("runtime", "hosted.copy.started", str), process.pid,
            )
            try:
                returncode = await process.wait()
                uptime = monotonic() - started
            finally:
                await stop_process(process)
            if returncode == 0:
                return returncode
            if uptime >= _RESET_SECONDS:
                delay = _INITIAL_DELAY
            logger.error(
                policy("runtime", "hosted.copy.restart", str), returncode, delay,
            )
        await asyncio.sleep(delay)
        delay = min(delay * _MULTIPLIER, _MAX_DELAY)


async def main() -> int:
    """Forward shutdown into the owned process and cancel pending retries."""
    logging.basicConfig(level=policy("runtime", "hosted.log_level", str))
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    stopping = False

    def stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal stopping
        if not stopping:
            stopping = True
            loop.call_soon_threadsafe(task.cancel)

    handlers = {
        sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        return await supervise((sys.executable, "-m", "nyx.main"))
    except asyncio.CancelledError:
        logging.getLogger(__name__).info(
            policy("runtime", "hosted.copy.stopped", str),
        )
        return 0
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
