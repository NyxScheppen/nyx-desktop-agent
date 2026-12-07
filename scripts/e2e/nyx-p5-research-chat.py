"""Exercise research questions, scope retry, and concurrent chat."""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage

from nyx.activity.store import ActivityStore
from nyx.app_context import _App
from nyx.config import Config
from nyx.enums import ActivityStatus, ActivityType, EventType
from nyx.events.event import internal_event
from nyx.llm.client import LlmCallTiming, LlmClient
from nyx.main import build_app, build_app_context
from nyx.policy import policy
from nyx.transports.outbox import TransportOutbox
from nyx.types import Activity, LlmMessage, LLMOutput

REFLECTION_DURING_RESEARCH = "reflection-during-research"
HELD_BACKGROUND = "held-background"


class Model:
    def __init__(self) -> None:
        self.call: ContextVar[tuple[str, str]] = ContextVar("test_model_call")
        self.retried = False
        self.research_started = asyncio.Event()
        self.release_research = asyncio.Event()
        self.chat_started = asyncio.Event()
        self.release_chat = asyncio.Event()
        self.reflection_queued = asyncio.Event()
        self.reflection_started = asyncio.Event()
        self.background_held = asyncio.Event()
        self.release_background = asyncio.Event()
        self.replies: list[str] = []

    async def ainvoke(self, messages: list[Any], **_kwargs: Any) -> AIMessage:
        output_type, correlation = self.call.get()
        if output_type == "exploration_scope":
            data = await self.scope_decision(messages)
        elif output_type == "reflection":
            if correlation == REFLECTION_DURING_RESEARCH:
                self.reflection_started.set()
            if correlation == HELD_BACKGROUND:
                self.background_held.set()
                await self.release_background.wait()
            data = {"summary": "完成反思。", "patches": []}
        elif output_type == "reply":
            if self.research_started.is_set():
                self.replies.append(correlation)
                self.chat_started.set()
                await self.release_chat.wait()
            data = {"speak": "我收到了。", "think": "", "needs_continuation": False}
        else:
            data = {
                "exploration_decide": {"action": "finish", "reason": "已收到出处"},
                "reply_disposition": {"decision": "reply"},
                "reason": {"summary": "直接回答。", "next_action": "answer"},
                "fact_extraction": {"facts": []},
            }.get(output_type, {})
        return AIMessage(content=json.dumps(data, ensure_ascii=False))

    async def scope_decision(self, messages: list[Any]) -> dict[str, str]:
        question = json.loads(messages[-1].content)["question"]
        if question == "并发研究测试":
            self.research_started.set()
            await self.release_research.wait()
        if "超时" in question and not self.retried:
            self.retried = True
            await asyncio.Event().wait()
        if "兜底" in question:
            data = json.loads(messages[-1].content)
            assert data["knowledge_memory"] == {"facts": [], "chunks": []}
            if "改写" in question:
                assert any(
                    item.get("answer") == "这一段还没写到。"
                    for item in data["previous_clarifications"]
                )
                return {"decision": "prune", "reason": "作者已说明这一段还没写到"}
            return {"decision": "aligned", "reason": "与作品相关"}
        return {
            "decision": "ask_user", "reason": "缺少正文",
            "question": (
                "能告诉我第二段的出处吗？" if "第二段" in question
                else "可以给我《验收小说》的出处吗？"
            ),
        }


class TestLlm(LlmClient):
    def __init__(self, fixture: Model) -> None:
        self.fixture = fixture
        model = cast(BaseChatModel, fixture)
        super().__init__(model, "test-model", single_attempt_factory=lambda: model)

    async def complete(
        self, messages: list[LlmMessage], *, module: str, output_type: str,
        correlation_id: str, json_mode: bool = False,
        tools: list[dict[str, Any]] | None = None,
        single_attempt_timing: LlmCallTiming | None = None,
        background: bool = False,
    ) -> LLMOutput:
        if correlation_id == REFLECTION_DURING_RESEARCH:
            self.fixture.reflection_queued.set()
        call = self.fixture.call.set((output_type, correlation_id))
        try:
            return await super().complete(
                messages, module=module, output_type=output_type,
                correlation_id=correlation_id, json_mode=json_mode, tools=tools,
                single_attempt_timing=single_attempt_timing,
                background=background,
            )
        finally:
            self.fixture.call.reset(call)


async def chat_during_research(
    app: _App, client: httpx.AsyncClient, start: Callable[[str], Awaitable[str]],
    model: Model,
) -> None:
    async def wait_for_reply(identity: str) -> None:
        while not await app.bus.list_events(
            correlation_id=identity, event_type=EventType.SPEAK,
        ):
            await asyncio.sleep(0.01)

    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(start("并发研究测试"))
        await model.research_started.wait()
        reflection = internal_event(
            EventType.REFLECTION, {}, REFLECTION_DURING_RESEARCH
        )
        await app.bus.publish(reflection)
        await model.reflection_queued.wait()
        first = await client.post(
            "/api/chat", json={"message": "并发聊天问题一", "discussion": False},
        )
        first.raise_for_status()
        first_id = first.json()["event_id"]
        await model.chat_started.wait()
        second = await client.post("/api/chat", json={"message": "并发聊天问题二"})
        second.raise_for_status()
        second_id = second.json()["event_id"]
        assert model.replies == [first_id]
        assert not model.reflection_started.is_set()
        model.release_chat.set()
        await wait_for_reply(first_id)
        current = await app.activity.get_current()
        assert current is not None and current.type is ActivityType.FREE_EXPLORATION
        assert not task.done() and not model.reflection_started.is_set()
        model.release_research.set()
        await model.reflection_started.wait()
        await wait_for_reply(second_id)
        assert model.replies == [first_id, second_id]
        while not await app.bus.has_effect(reflection.id, "inner_life.reflection"):
            await asyncio.sleep(0.01)
    print("PASS chat replies while research waits; reflection queues behind research")


async def main() -> None:
    model = Model()
    with (
        patch("nyx.app_context.LlmClient.from_config", return_value=TestLlm(model)),
        patch("nyx.app_context.build_embed", return_value=None),
    ):
        app = await build_app_context(Config())
    assert app.database is not None and app.research is not None
    research = app.research
    store = ActivityStore(app.database)
    bus = asyncio.create_task(app.bus.run())
    try:
        outbox = TransportOutbox(app.database, "onebot")
        await outbox.initialize()
        async def start(question: str) -> str:
            activity = Activity(
                str(uuid4()), ActivityType.FREE_EXPLORATION, "test",
                ActivityStatus.RUNNING, {
                    "intent": question,
                    "research_scope": {"interest": "文学", "topic": question},
                }, time.time(),
            )
            await store.insert(activity)
            await app.activity._execute(activity)  # pyright: ignore[reportPrivateUsage]
            return f"research:activity:{activity.id}"

        legacy = "你手边有这段的原文吗？"
        with patch("nyx.research.service._chat_question_text", return_value=legacy):
            first = await start("查《验收小说》的第一段")
            await app.expression.sync_research_questions(research)
        second = await start("查《验收小说》的第二段")
        await app.expression.sync_research_questions(research)
        await app.expression.sync_research_questions(research)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_app(app)), base_url="http://127.0.0.1:8000",
        ) as client:
            response = await client.get("/api/events/log", params={"event_type": "ask"})
            events = response.json()
            assert len(events) == 1 and events[0]["type"] == EventType.ASK, events
            assert events[0]["content"]["research_run_id"] == first
            raw = await app.bus.get_event(events[0]["id"])
            assert raw is not None and raw.content["content"] == legacy
            text = events[0]["content"]["content"]
            assert "《验收小说》的第一段" in text and "《验收小说》的第二段" in text
            assert "能告诉我第二段的出处吗？" in text
            await outbox.scan()
            assert await outbox.claim() is None, "The question belongs to main chat"
            attempt = events[0]["content"]["attempt_id"]
            pending = (await client.get("/api/questions/pending")).json()["questions"]
            assert len(pending) == 1 and "expires_at" not in pending[0]
            assert pending[0]["attempt_id"] == attempt and pending[0]["text"] == text
            for _ in range(2):
                reply = await client.post(
                    "/api/chat",
                    json={"message": "出处在第一章。", "reply_to": attempt},
                )
                assert reply.status_code == 200, reply.text
            async with asyncio.timeout(10):
                while await app.expression.pending_questions():
                    await asyncio.sleep(0.01)
            for key in (first, second):
                row = await research.store.get("research_run", key)
                assert row is not None and row["status"] == "paused"
                actions = row["activity"]["progress"]["exploration"]["actions"]
                assert [x["text"] for x in actions if x["name"] == "user_answer"] == [
                    "出处在第一章。"
                ]
                async with asyncio.timeout(10):
                    while True:
                        await app.activity.resume_pending_research(time.time())
                        row = await research.store.get("research_run", key)
                        if (
                            row and row.get("settled")
                            and not await app.activity.get_current()
                        ):
                            break
                        await asyncio.sleep(0.01)
            print("PASS one chat question per source; the reply resumes both runs")

        def short_scope(system: str, key: str, expected: Any) -> Any:
            if (system, key) == ("research", "engine.scope_attempt_seconds"):
                return 0.2
            return policy(system, key, expected)

        with patch("nyx.research.engine.policy", side_effect=short_scope):
            timed = await start("范围超时测试")
        row = await research.store.get("research_run", timed)
        assert row and row["status"] == "paused" and not row.get("settled")
        await app.activity.resume_pending_research(time.time())
        paused = await research.store.get("research_run", timed)
        assert paused and paused["status"] == "paused"
        await app.activity.resume_pending_research(row["resume_requested_at"])
        async with asyncio.timeout(10):
            while True:
                row = await research.store.get("research_run", timed)
                if row and row["status"] == "waiting_user":
                    break
                await asyncio.sleep(0.01)
        checkpoint = row["activity"]["progress"]["exploration"]
        assert [a["name"] for a in checkpoint["actions"]].count("select_topic") == 1
        attempts = checkpoint["scope_attempts"]
        assert [a["status"] for a in attempts] == ["timeout", "success"]
        assert [a["retry_count"] for a in attempts] == [0, 1]
        assert all(a["request_started"] for a in attempts)
        assert attempts[0]["request_seconds"] >= 0.1
        print("PASS timeout saves timing and retries from the existing checkpoint")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_app(app)),
            base_url="http://127.0.0.1:8000",
        ) as client:
            missing = await start("兜底查《待完稿验收小说》的原文")
            row = await research.store.get("research_run", missing)
            assert row and row["status"] == "waiting_user"
            checkpoint = row["activity"]["progress"]["exploration"]
            assert [a["name"] for a in checkpoint["actions"]] == [
                "select_topic", "knowledge_search", "finish", "ask_user",
            ]
            reply = await client.post("/api/chat", json={
                "message": "这一段还没写到。", "reply_to": row["chat_attempt_id"],
            })
            assert reply.status_code == 200
            async with asyncio.timeout(10):
                while True:
                    row = await research.store.get("research_run", missing)
                    if row and row["status"] == "paused":
                        break
                    await asyncio.sleep(0.01)
            duplicate = await start("改写兜底查《待完稿验收小说》的原文")
            duplicate_row = await research.store.get("research_run", duplicate)
            assert duplicate_row and duplicate_row["result"]["outcome"] == "pruned"
            assert "chat_attempt_id" not in duplicate_row
            await app.activity.resume_pending_research(time.time())
            async with asyncio.timeout(10):
                while True:
                    row = await research.store.get("research_run", missing)
                    if row and row.get("settled") and not await app.activity.get_current():
                        break
                    await asyncio.sleep(0.01)
            print("PASS automatic memory lookup, chat fallback and prior author answer")

        blocker = asyncio.create_task(research.llm.complete(
            [], module="behavior", output_type="reflection",
            correlation_id=HELD_BACKGROUND,
        ))
        try:
            await model.background_held.wait()
            with patch("nyx.research.engine.policy", side_effect=short_scope):
                queued = await start("排队时查《排队验收小说》的出处")
            row = await research.store.get("research_run", queued)
            assert row and row["status"] == "paused" and not row.get("settled")
            checkpoint = row["activity"]["progress"]["exploration"]
            assert checkpoint["scope_attempts"][0]["status"] == "queue_timeout"
            assert not checkpoint["scope_attempts"][0]["request_started"]
            assert checkpoint["elapsed_seconds"] < 0.2
        finally:
            model.release_background.set()
            await blocker
        await app.activity.resume_pending_research(row["resume_requested_at"])
        async with asyncio.timeout(10):
            while True:
                row = await research.store.get("research_run", queued)
                if row and row["status"] == "waiting_user":
                    break
                await asyncio.sleep(0.01)
        print("PASS background queue timeout leaves working time and resumes")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_app(app)),
            base_url="http://127.0.0.1:8000",
        ) as client:
            await chat_during_research(app, client, start, model)
    finally:
        await app.activity.quiesce()
        bus.cancel()
        await asyncio.gather(bus, return_exceptions=True)
        await app.database.close()


if __name__ == "__main__":
    asyncio.run(main())
