"""Exercise interrupted tick admission and hosted runtime failure."""

import asyncio
import sys
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from nyx import main as entrypoint  # noqa: E402
from nyx.db import Database, connect  # noqa: E402
from nyx.enums import EventType, Source, TickType  # noqa: E402
from nyx.events import bus as bus_module  # noqa: E402
from nyx.events.bus import EventAdmissionWriteTimeout, EventBus  # noqa: E402
from nyx.events.routing import ROUTE_SPECS  # noqa: E402
from nyx.policy import policy  # noqa: E402
from nyx.runtime import TickSchedule, root_event  # noqa: E402
from nyx.types import Event  # noqa: E402


def mutter_event() -> Event:
    return root_event(
        EventType.CLOCK_TICK,
        {"tick_type": TickType.MUTTER_CHECK.value},
        Source.INTERNAL,
    )


async def count(db: Database, sql: str, event_id: str) -> int:
    async with db.lock:
        cursor = await db.conn.execute(sql, (event_id,))
        row = await cursor.fetchone()
    assert row is not None
    return int(row["count"])


async def exercise_admission(db: Database) -> None:
    bus = EventBus(db)
    spec = next(spec for spec in ROUTE_SPECS if spec.tick_type is TickType.MUTTER_CHECK)
    bus.subscribe(spec, AsyncMock())
    insert_delivery = bus._insert_delivery_locked  # pyright: ignore[reportPrivateUsage]
    event = mutter_event()
    config = SimpleNamespace(activity=SimpleNamespace(grid_minutes=5))
    app = SimpleNamespace(bus=bus, config=config)
    schedule = TickSchedule(
        app, now=time(), mutter_check_interval=1, initiate_chat_interval=1,
        reflect_check_interval=1, root_event_factory=lambda *_: event,
    )
    log_count = "SELECT COUNT(*) AS count FROM event_log WHERE id=?"
    delivery_count = "SELECT COUNT(*) AS count FROM event_delivery WHERE event_id=?"
    attempts: list[str] = []

    async def interrupt_first_delivery(event_id: str, consumer_id: str) -> None:
        attempts.append(event_id)
        await insert_delivery(event_id, consumer_id)
        if len(attempts) == 1:
            await asyncio.Event().wait()

    publish = bus.publish

    async def verify_rollback_before_retry(pending: Event) -> None:
        if attempts:
            assert await count(db, log_count, pending.id) == 0
            assert await count(db, delivery_count, pending.id) == 0
        await publish(pending)

    with (
        patch.object(bus_module, "_ADMISSION_TIMEOUT_SECONDS", 0.3),
        patch.object(bus, "_insert_delivery_locked", interrupt_first_delivery),
        patch.object(bus, "publish", verify_rollback_before_retry),
    ):
        await schedule._publish(TickType.MUTTER_CHECK)  # pyright: ignore[reportPrivateUsage]
    assert attempts == [event.id, event.id]
    await bus.publish(event)
    assert bus.persisted_count == 1
    assert await count(db, log_count, event.id) == 1
    assert await count(db, delivery_count, event.id) == 1

    async def stall_delivery(_event_id: str, _consumer_id: str) -> None:
        await asyncio.Event().wait()

    with (
        patch.object(bus_module, "_ADMISSION_TIMEOUT_SECONDS", 0.3),
        patch.object(bus, "_insert_delivery_locked", stall_delivery),
        patch.object(bus, "publish", wraps=publish) as stalled,
        patch("nyx.runtime.policy", wraps=policy) as runtime_policy,
    ):
        runtime_policy.side_effect = lambda *args: (
            2 if args[1] == "runtime.admission_max_attempts" else policy(*args)
        )
        try:
            await schedule._publish(TickType.MUTTER_CHECK)  # pyright: ignore[reportPrivateUsage]
        except EventAdmissionWriteTimeout:
            assert stalled.call_count == 2
        else:
            raise AssertionError("persistent write timeouts must reach the supervisor")

    async def delay_delivery(event_id: str, consumer_id: str) -> None:
        await asyncio.sleep(0.4)
        await insert_delivery(event_id, consumer_id)

    another = mutter_event()
    with (
        patch.object(bus_module, "_ADMISSION_TIMEOUT_SECONDS", 0.7),
        patch.object(bus, "_insert_delivery_locked", delay_delivery),
    ):
        async with db.lock:
            waiting = asyncio.create_task(bus.publish(another))
            await asyncio.sleep(0.4)
            assert not waiting.done()
        await waiting
    assert await count(db, delivery_count, another.id) == 1


async def exercise_commit_timeout(db: Database) -> None:
    bus = EventBus(db)
    spec = next(spec for spec in ROUTE_SPECS if spec.tick_type is TickType.MUTTER_CHECK)
    bus.subscribe(spec, AsyncMock())
    config = SimpleNamespace(activity=SimpleNamespace(grid_minutes=5))
    schedule = TickSchedule(
        SimpleNamespace(bus=bus, config=config),
        now=time(),
        mutter_check_interval=1,
        initiate_chat_interval=1,
        reflect_check_interval=1,
    )
    old_timeout = db.operation_timeout
    original_commit = db.conn.commit
    db.operation_timeout = 0.1

    async def count_event(event: Event) -> tuple[int, int]:
        return (
            await count(
                db,
                "SELECT COUNT(*) AS count FROM event_log WHERE id=?",
                event.id,
            ),
            await count(
                db,
                "SELECT COUNT(*) AS count FROM event_delivery WHERE event_id=?",
                event.id,
            ),
        )

    async def waiter() -> None:
        async with db.transaction(label="runtime-recovery-waiter") as conn:
            await conn.execute("SELECT 1")

    try:
        event = mutter_event()
        first_commit = True

        async def timeout_before_commit() -> None:
            nonlocal first_commit
            if first_commit:
                first_commit = False
                await asyncio.sleep(0.2)
            await original_commit()

        db.conn.commit = timeout_before_commit
        schedule.root_event_factory = lambda *_: event
        publication = asyncio.create_task(
            schedule._publish(TickType.MUTTER_CHECK)  # pyright: ignore[reportPrivateUsage]
        )
        while not db.lock.locked():
            await asyncio.sleep(0)
        queued = [asyncio.create_task(waiter()) for _ in range(20)]
        await publication
        results = await asyncio.gather(*queued, return_exceptions=True)
        assert all(result is None for result in results)
        assert await count_event(event) == (1, 1)
        assert bus.persisted_count == 1

        event_after_commit = mutter_event()
        first_commit = True

        async def timeout_after_commit() -> None:
            nonlocal first_commit
            await original_commit()
            if first_commit:
                first_commit = False
                await asyncio.sleep(0.2)

        db.conn.commit = timeout_after_commit
        schedule.root_event_factory = lambda *_: event_after_commit
        await schedule._publish(TickType.MUTTER_CHECK)  # pyright: ignore[reportPrivateUsage]
        assert await count_event(event_after_commit) == (1, 1)
        assert bus.persisted_count == 2
    finally:
        db.conn.commit = original_commit
        db.operation_timeout = old_timeout


async def exercise_hosted_exit() -> None:
    async def role_stops() -> None:
        return

    async def background(_host: object = None) -> None:
        await asyncio.Event().wait()

    host = SimpleNamespace(lifecycle=None, close=AsyncMock())

    def activate() -> None:
        host.lifecycle = asyncio.create_task(role_stops())

    host.activate = activate
    config = SimpleNamespace(vision=SimpleNamespace(enabled=False))
    server = SimpleNamespace(serve=background)
    with (
        patch.dict("os.environ", {"PORT": "8000"}),
        patch.object(entrypoint, "load_config", return_value=config),
        patch.object(entrypoint._Host, "open", return_value=host),  # pyright: ignore[reportPrivateUsage]
        patch("nyx.api.routes.build_host_app"),
        patch.object(entrypoint.uvicorn, "Server", return_value=server),
        patch.object(entrypoint, "host_presence_loop", background),
    ):
        try:
            await asyncio.wait_for(entrypoint.main(), timeout=5)
        except RuntimeError as error:
            assert str(error) == policy("runtime", "main.hosted_character_failed", str)
        else:
            raise AssertionError("the hosted process must fail when its role stops")
    host.close.assert_awaited_once()


async def main() -> None:
    db = await connect(":memory:")
    try:
        await exercise_admission(db)
        await exercise_commit_timeout(db)
    finally:
        await db.close()
    await exercise_hosted_exit()
    print(
        "PASS runtime recovery: atomic retry, commit-timeout reconciliation, "
        "and hosted exit"
    )


if __name__ == "__main__":
    asyncio.run(main())
