"""Run a seven-day companion trajectory against an isolated Nyx host."""

import argparse
import asyncio
import json
import os
import runpy
import sys
import tempfile
import time
from contextlib import ExitStack
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from nyx.app_context import _App  # noqa: E402
from nyx.config import load_config  # noqa: E402
from nyx.enums import (  # noqa: E402
    EventType,
    InteractionKind,
    InteractionStatus,
    Source,
    TickType,
)
from nyx.events.event import SECONDS_PER_DAY  # noqa: E402
from nyx.initiative import Topic  # noqa: E402
from nyx.llm.client import LlmClient  # noqa: E402
from nyx.runtime import root_event  # noqa: E402
from nyx.timezone import USER_TIMEZONE  # noqa: E402

support = runpy.run_path(str(Path(__file__).with_name("nyx-p5-conversation-e2e.py")))
fixture_path = ROOT / "frontend" / "src" / "fixtures" / "companion-continuity.json"
dialogue = json.loads(fixture_path.read_text(encoding="utf-8"))["messages"]
PREFIX = "/api/characters/nyx"
QUERY = dialogue["query"]["text"]
INITIAL = dialogue["initial"]["text"]
DETAIL = dialogue["detail"]["text"]
CORRECTION = dialogue["correction"]["text"]
CHILD = dialogue["child"]["text"]
RACE_LATE = "并发写入，稍晚完成。"
RACE_EARLY = "并发写入，先完成。"


class Clock:
    def __init__(self) -> None:
        self.offset = 0.0

    def day(self, day: int) -> None:
        self.offset = (day - 1) * SECONDS_PER_DAY

    def time(self) -> float:
        return time.time() + self.offset

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


class Model(support["Model"]):
    def __init__(self, real: LlmClient | None, deadline: float = 15) -> None:
        super().__init__()
        self.real = real
        self.deadline = deadline

    async def complete(self, messages: list[Any], **kwargs: Any) -> Any:
        kind = kwargs["output_type"]
        prompt = "\n".join(entry["content"] for entry in messages)
        latest = messages[-1]["content"]
        projected = json.loads(latest) if kind == "branch_fact_extraction" else None
        use_real = (
            kind == "reply"
            or (kind == "branch_reply" and latest not in {RACE_EARLY, RACE_LATE})
            or (projected is not None and projected["question"] == QUERY)
        )
        if self.real is not None and use_real:
            self.calls.append((kind, kwargs["correlation_id"], messages))
            await self.gate(kind)
            return await self.real.complete(messages, **kwargs)
        output = await super().complete(messages, **kwargs)
        if projected is not None:
            sources = projected["sources"]
            facts = [
                {
                    "subject": "用户",
                    "predicate": "最喜欢的饮品",
                    "object": drink,
                    "mode": "functional",
                    "asserted": True,
                    "quote": source["text"],
                    "source_id": source["source_id"],
                }
                for source in reversed(sources)
                for text, drink in ((INITIAL, "咖啡"), (CHILD, "可可"))
                if source["text"] == text
            ]
            output.content = json.dumps(
                {
                    "facts": [
                        *facts,
                        {
                            "subject": "用户",
                            "predicate": "最喜欢的饮品",
                            "object": "茶",
                            "mode": "functional",
                            "asserted": True,
                            "quote": CORRECTION,
                            "source_id": "outside-branch",
                        },
                    ]
                },
                ensure_ascii=False,
            )
        elif kind == "branch_reply":
            if messages[-1]["content"] != QUERY:
                output.content = "记住了。"
            else:
                output.content = "可可" if CHILD in prompt else "咖啡"
        elif kind == "reply" and QUERY in messages[-1]["content"]:
            drink = "茶" if "茶叶风铃" in prompt or "喜欢喝茶" in prompt else "咖啡"
            output.content = json.dumps(
                {"speak": drink, "think": "", "needs_continuation": False},
                ensure_ascii=False,
            )
        elif kind == "fact_extraction":
            if CORRECTION in prompt or INITIAL in prompt:
                value = "茶" if CORRECTION in prompt else "咖啡"
                output.content = json.dumps(
                    {
                        "facts": [
                            {
                                "subject": "用户",
                                "predicate": "饮品偏好",
                                "object": value,
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
        elif kind == "reflection":
            output.content = json.dumps(
                {
                    "summary": "从近期谈话复核了共读约定和更正的饮品。",
                    "patches": [],
                },
                ensure_ascii=False,
            )
        elif kind == "scheduled_interaction":
            output.content = dialogue["reminder"]["text"]
        return output


async def api(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    status: int = 200,
    **options: Any,
) -> Any:
    response = await client.request(method, PREFIX + path, **options)
    assert response.status_code == status, (path, response.status_code, response.text)
    return response.json()


async def tick(app: _App, kind: TickType, consumer: str) -> None:
    event = root_event(EventType.CLOCK_TICK, {"tick_type": kind.value}, Source.INTERNAL)
    await app.bus.publish(event)
    await delivered(app, event.id, consumer)


async def delivered(app: _App, identity: str, consumer: str) -> None:
    assert app.database is not None
    db = app.database

    async def finished() -> bool:
        async with db.lock:
            cursor = await db.conn.execute(
                "SELECT status FROM event_delivery WHERE event_id=? AND consumer_id=?",
                (identity, consumer),
            )
            row = await cursor.fetchone()
        assert row is None or row["status"] != "dead_letter", (identity, consumer)
        return row is not None and row["status"] == "succeeded"

    await support["until"](finished)


async def main_chat(
    app: _App,
    client: httpx.AsyncClient,
    stream: asyncio.Queue[Any],
    text: str,
    *,
    timeout: float = 15,
) -> Any:
    identity = await support["send"](client, text)
    await support["terminal"](stream, identity, timeout=timeout)
    return await support["settled"](app, [identity])


async def branch_reply(
    client: httpx.AsyncClient,
    branch: str,
    head: str,
    message: str,
    request_id: str | None = None,
    status: int = 200,
) -> Any:
    return await api(
        client,
        "POST",
        f"/chat/branches/{branch}/turns",
        status,
        json={
            "request_id": request_id or str(uuid4()),
            "expected_head": head,
            "message": message,
        },
    )


async def assert_waiting_defers_autonomous(
    app: _App,
    client: httpx.AsyncClient,
    clock: Clock,
    model: Model,
    source: Any,
) -> None:
    initiative = app.initiative
    assert initiative is not None
    clock.day(5)
    due = datetime.fromtimestamp(clock.time() + 120, USER_TIMEZONE)
    followup = await initiative.create(
        "autonomous",
        "continue_chat",
        due.replace(tzinfo=None).isoformat(timespec="minutes"),
        "once",
        "白鹭书店",
        Topic(event_id=source.id),
        source,
        False,
    )
    clock.offset += 120
    async with support["stream"](client) as stream:
        model.pause = "reply"
        model.entered.clear()
        model.release.clear()
        in_flight = await support["send"](client, dialogue["return"]["text"])
        await asyncio.wait_for(model.entered.wait(), 15)
        try:
            assert await initiative.busy()
            await tick(
                app,
                TickType.SCHEDULED_INTERACTION_CHECK,
                "expression.scheduled_interaction_check",
            )
            state = await initiative.get(followup.id)
            assert state.status == "active", state
            events = await app.bus.list_events(event_type=EventType.INITIATE_CHAT)
            assert all(
                event.content.get("schedule_id") != followup.id for event in events
            )
        finally:
            model.release.set()
        await support["terminal"](stream, in_flight, timeout=model.deadline)
        await support["settled"](app, [in_flight])
    report("day5_wait_defers_followup", followup=followup.id)


def report(stage: str, **evidence: Any) -> None:
    print(json.dumps({"stage": stage, "status": "PASS", **evidence}, ensure_ascii=True))


async def trajectory(
    folder: Path,
    clock: Clock,
    model: Model,
    *,
    postgres: bool,
) -> None:
    fixture = partial(support["fixture"], postgres=postgres)
    stream_context = support["stream"]
    stage = "day1_completion"
    try:
        async with fixture(folder, model, fast=True) as (app, client, _):
            if model.real is not None:
                client.timeout = httpx.Timeout(model.deadline)
            async with stream_context(client) as stream:
                model.pause = "reply"
                model.entered.clear()
                first_input = await support["send"](client, INITIAL)
                await asyncio.wait_for(model.entered.wait(), 15)
                second_input = await support["send"](client, DETAIL)
                model.release.set()
                await support["terminal"](stream, first_input, timeout=model.deadline)
                first = await support["settled"](app, [first_input, second_input])
                source = await app.bus.get_event(first.correlation_id)
                assert source is not None and app.initiative is not None
                due = clock.time() + 3 * SECONDS_PER_DAY
                local = datetime.fromtimestamp(due, USER_TIMEZONE)
                item = await app.initiative.create(
                    "user",
                    "reminder",
                    local.replace(tzinfo=None).isoformat(timespec="minutes"),
                    "once",
                    "带书",
                    Topic(event_id=source.id),
                    source,
                    False,
                )
                report(stage, terminal=first.id, reminder=item.id)

                stage = "day3_fact_and_correction"
                clock.day(3)
                await app.memory.maintain_conversation_segments(clock.time())
                fact_values = [
                    fact.object_value for fact in await app.memory.recent_facts()
                ]
                assert "咖啡" in fact_values, fact_values
                recall = await main_chat(
                    app, client, stream, QUERY, timeout=model.deadline
                )
                assert "咖啡" in recall.content["content"], recall
                corrected = await main_chat(
                    app,
                    client,
                    stream,
                    CORRECTION,
                    timeout=model.deadline,
                )
                old_segment = await app.memory._store.archived_conversation_turn(
                    f"{recall.correlation_id}:user"
                )
                new_segment = await app.memory._store.archived_conversation_turn(
                    f"{corrected.correlation_id}:user"
                )
                assert old_segment is not None and new_segment is not None
                assert old_segment.id == new_segment.id
                report(
                    stage,
                    old_reply=recall.id,
                    corrected=corrected.id,
                    shared_segment=old_segment.id,
                )

        stage = "day4_restart_and_reminder"
        clock.day(4)
        async with fixture(folder, model, fast=True) as (app, client, _):
            if model.real is not None:
                client.timeout = httpx.Timeout(model.deadline)
            assert app.initiative is not None
            await app.memory.maintain_conversation_segments(clock.time())
            facts = await app.memory.recent_facts()
            assert "茶" in [fact.object_value for fact in facts], facts
            await tick(
                app,
                TickType.SCHEDULED_INTERACTION_CHECK,
                "expression.scheduled_interaction_check",
            )
            reminders = await app.bus.list_events(event_type=EventType.INITIATE_CHAT)
            sent = [
                event
                for event in reminders
                if event.content.get("schedule_id") == item.id
            ]
            assert len(sent) == 1, reminders
            await tick(
                app,
                TickType.SCHEDULED_INTERACTION_CHECK,
                "expression.scheduled_interaction_check",
            )
            reminders = await app.bus.list_events(event_type=EventType.INITIATE_CHAT)
            assert [
                event.id
                for event in reminders
                if event.content.get("schedule_id") == item.id
            ] == [sent[0].id]
            report(
                stage,
                reminder_event=sent[0].id,
                fact_sources=[
                    fact.source_segment_id
                    for fact in facts
                    if fact.object_value == "茶"
                ],
            )

            stage = "day5_wait_defers_followup"
            followup_source = await app.bus.get_event(second_input)
            assert followup_source is not None
            await assert_waiting_defers_autonomous(
                app,
                client,
                clock,
                model,
                followup_source,
            )

            stage = "day6_reflection"
            clock.day(6)
            before = await app.inner_life.get_document()
            event = root_event(
                EventType.REFLECTION,
                {"reason": "memory_contradiction"},
                Source.INTERNAL,
            )
            await app.bus.publish(event)
            await delivered(app, event.id, "inner_life.reflection")
            after = await app.inner_life.get_document()
            done = await app.bus.list_events(
                correlation_id=event.id,
                event_type=EventType.REFLECTION_DONE,
            )
            assert (
                before.revision == after.revision
                and after.updated_at > before.updated_at
            )
            assert len(done) == 1 and done[0].content["document_changed"] is False
            report(stage, trigger=event.id, revision=after.revision)

            stage = "day7_fork_and_conflicts"
            clock.day(7)
            main = await api(client, "GET", "/chat/turns")
            assert first.id in [turn["id"] for turn in main["turns"]]
            assert corrected.id in [turn["id"] for turn in main["turns"]]
            invalid_id = str(uuid4())
            await api(
                client,
                "POST",
                "/chat/branches",
                404,
                json={"request_id": invalid_id, "cut_turn_id": invalid_id},
            )
            fork_id = str(uuid4())
            fork = {"request_id": fork_id, "cut_turn_id": recall.id}
            branch = await api(client, "POST", "/chat/branches", json=fork)
            assert await api(client, "POST", "/chat/branches", json=fork) == branch
            reply = await branch_reply(client, fork_id, recall.id, QUERY)
            assert "咖啡" in reply["reply"] and "茶" not in reply["reply"], reply
            prompt = next(
                messages
                for kind, identity, messages in model.calls
                if kind == "branch_reply" and identity == reply["id"]
            )
            assert INITIAL in [message["content"] for message in prompt]
            assert DETAIL in [message["content"] for message in prompt]
            assert all("茶叶风铃" not in message["content"] for message in prompt)
            if model.real is None:
                assert any('"object": "咖啡"' in item["content"] for item in prompt)
            await branch_reply(client, fork_id, recall.id, CHILD, status=409)
            request = str(uuid4())
            child = await branch_reply(client, fork_id, reply["id"], CHILD, request)
            assert (
                await branch_reply(client, fork_id, reply["id"], CHILD, request)
                == child
            )
            nested_id = str(uuid4())
            await api(
                client,
                "POST",
                "/chat/branches",
                json={
                    "request_id": nested_id,
                    "parent_id": fork_id,
                    "cut_turn_id": reply["id"],
                },
            )
            await api(
                client,
                "POST",
                "/chat/branches",
                404,
                json={
                    "request_id": str(uuid4()),
                    "parent_id": fork_id,
                    "cut_turn_id": corrected.id,
                },
            )
            model.pause = "branch_reply"
            model.entered.clear()
            model.release.clear()
            losing_request = asyncio.create_task(
                branch_reply(client, nested_id, reply["id"], RACE_LATE, status=409)
            )
            try:
                await asyncio.wait_for(model.entered.wait(), 15)
                won = await branch_reply(client, nested_id, reply["id"], RACE_EARLY)
            finally:
                model.release.set()
                await losing_request
            report(stage, branch=fork_id, nested=nested_id, cut=recall.id)

        stage = "day7_branch_restart"
        async with fixture(folder, model, fast=True) as (app, client, _):
            if model.real is not None:
                client.timeout = httpx.Timeout(model.deadline)
            alternate = await api(
                client, "GET", "/chat/turns", params={"branch_id": fork_id}
            )
            assert [turn["id"] for turn in alternate["turns"]] == [
                first.id,
                recall.id,
                reply["id"],
                child["id"],
            ]
            changed = await branch_reply(client, fork_id, child["id"], QUERY)
            assert "可可" in changed["reply"] and "茶" not in changed["reply"], changed
            if model.real is None:
                changed_context = next(
                    messages
                    for kind, identity, messages in model.calls
                    if kind == "branch_reply" and identity == changed["id"]
                )
                assert any(
                    '"object": "可可"' in item["content"] for item in changed_context
                )
                assert all(
                    '"object": "咖啡"' not in item["content"]
                    for item in changed_context
                )
            nested = await branch_reply(client, nested_id, won["id"], QUERY)
            assert "咖啡" in nested["reply"] and "可可" not in nested["reply"], nested
            async with stream_context(client) as stream:
                current = await main_chat(
                    app,
                    client,
                    stream,
                    QUERY,
                    timeout=model.deadline,
                )
            assert (
                "茶" in current.content["content"]
                and "可可" not in current.content["content"]
            ), current
            report(stage, main=current.id, branch=changed["id"], nested=nested["id"])

            stage = "day7_branch_answers_expired_question"
            store = app.expression._interaction_store
            assert store is not None
            attempt_id = await app.expression.register_question(
                "你现在方便回答这个问题吗？",
                InteractionKind.CHAT_ASK,
                "branch-question",
                first_input,
            )
            question_events = await app.bus.list_events(
                correlation_id=first_input, event_type=EventType.ASK,
            )
            assert question_events
            question_id = question_events[-1].id
            async with app.database.transaction() as conn:
                await conn.execute(
                    "UPDATE expression_interaction_attempt SET status=?, expires_at=? "
                    "WHERE id=?",
                    (InteractionStatus.EXPIRED.value, clock.time() - 1, attempt_id),
                )
            expired_branch_id = str(uuid4())
            expired_branch = await api(
                client,
                "POST",
                "/chat/branches",
                json={
                    "request_id": expired_branch_id,
                    "cut_turn_id": question_id,
                },
            )
            expired_reply_id = str(uuid4())
            expired_reply = await branch_reply(
                client,
                expired_branch["id"],
                expired_branch["head_turn_id"],
                "我现在可以回答了。",
                request_id=expired_reply_id,
            )
            expired_retry = await branch_reply(
                client,
                expired_branch["id"],
                expired_branch["head_turn_id"],
                "我现在可以回答了。",
                request_id=expired_reply_id,
            )
            answered = await store.get(attempt_id)
            assert (
                expired_reply["answered_attempt_id"] == attempt_id
                and expired_retry["answered_attempt_id"] == attempt_id
                and answered is not None
                and answered.status is InteractionStatus.ANSWERED
                and answered.answer_event_id == expired_reply["id"]
            ), (expired_reply, answered)
            report(
                stage,
                branch=expired_branch["id"],
                question=question_id,
                attempt=attempt_id,
            )
    except BaseException:
        print(json.dumps({"stage": stage, "status": "FAIL"}), flush=True)
        raise


async def main(real_model: bool, postgres: bool) -> None:
    postgres_url = os.environ.get("NYX_DATABASE_URL", "")
    if postgres and not postgres_url:
        raise ValueError("--postgres requires an isolated NYX_DATABASE_URL")
    real = None
    deadline = 15.0
    if real_model:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
        llm = load_config().llm
        real = LlmClient.from_config(llm)
        # A fact question can make both an extraction call and a reply call.
        deadline += 2 * llm.timeout
    clock = Clock()
    with (
        tempfile.TemporaryDirectory(prefix="nyx-continuity-") as directory,
        ExitStack() as stack,
    ):
        if postgres:
            stack.enter_context(
                patch.dict(os.environ, {"NYX_DATABASE_URL": postgres_url})
            )
        for module in (
            "runtime",
            "events.event",
            "initiative",
            "expression.facade",
            "expression.branches",
            "memory.facade",
            "memory.facts",
            "inner_life.reflection",
        ):
            stack.enter_context(patch(f"nyx.{module}.time", clock))
        folder = Path(directory)
        try:
            await trajectory(folder, clock, Model(real, deadline), postgres=postgres)
        finally:
            prefix_file = folder / "schema-prefix"
            if postgres and prefix_file.is_file():
                from psycopg import AsyncConnection, sql

                prefix = prefix_file.read_text(encoding="utf-8") + "_"
                if not (
                    len(prefix) == 16
                    and prefix.startswith("p5_")
                    and all(char in "0123456789abcdef" for char in prefix[3:-1])
                    and prefix.endswith("_")
                ):
                    raise ValueError("unexpected test schema prefix")
                async with await AsyncConnection.connect(
                    postgres_url,
                    autocommit=True,
                ) as connection:
                    names = await (
                        await connection.execute(
                            "SELECT nspname FROM pg_namespace "
                            "WHERE left(nspname, %s)=%s",
                            (len(prefix), prefix),
                        )
                    ).fetchall()
                    for (name,) in names:
                        await connection.execute(
                            sql.SQL("DROP SCHEMA {} CASCADE").format(
                                sql.Identifier(name)
                            )
                        )
    report(
        "continuity",
        virtual_days=7,
        backend="postgres" if postgres else "sqlite",
        reply_model="configured" if real_model else "controlled",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real-model", action="store_true")
    parser.add_argument("--postgres", action="store_true")
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    args = parser.parse_args()
    asyncio.run(main(args.real_model, args.postgres))
