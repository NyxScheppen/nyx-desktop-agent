"""Exercise autonomous research questions and scope retry through the running app."""

import asyncio
import json
import time
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage

from nyx.activity.store import ActivityStore
from nyx.config import Config
from nyx.enums import ActivityStatus, ActivityType, EventType
from nyx.llm.client import LlmCallTiming, LlmClient
from nyx.main import build_app, build_app_context
from nyx.policy import policy
from nyx.transports.outbox import TransportOutbox
from nyx.types import Activity, LlmMessage, LLMOutput


class Model:
    async def ainvoke(self, messages: list[Any], **_kwargs: Any) -> AIMessage:
        question = json.loads(messages[-1].content)["question"]
        if "超时" in question and not self.retried:
            self.retried = True
            await asyncio.Event().wait()
        return AIMessage(content=json.dumps({
            "decision": "ask_user", "reason": "缺少正文",
            "question": (
                "能告诉我第二段的出处吗？" if "第二段" in question
                else "可以给我《验收小说》的出处吗？"
            ),
        }, ensure_ascii=False))

    retried = False


class TestLlm(LlmClient):
    def __init__(self) -> None:
        model = cast(BaseChatModel, Model())
        super().__init__(model, "test-model", single_attempt_factory=lambda: model)

    async def complete(
        self, messages: list[LlmMessage], *, module: str, output_type: str,
        correlation_id: str, json_mode: bool = False,
        tools: list[dict[str, Any]] | None = None,
        single_attempt_timing: LlmCallTiming | None = None,
    ) -> LLMOutput:
        if output_type == "exploration_scope":
            return await super().complete(
                messages, module=module, output_type=output_type,
                correlation_id=correlation_id, json_mode=json_mode, tools=tools,
                single_attempt_timing=single_attempt_timing,
            )
        data = {
            "exploration_decide": {"action": "finish", "reason": "已收到出处"},
            "reply": {"speak": "我收到了。", "think": "", "needs_continuation": False},
        }.get(output_type, {})
        return LLMOutput(
            module=module, type=output_type,
            content=json.dumps(data, ensure_ascii=False),
            model="test-model", correlation_id=correlation_id, call_id=str(uuid4()),
            prompt_messages=messages,
        )


async def main() -> None:
    with (
        patch("nyx.app_context.LlmClient.from_config", return_value=TestLlm()),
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
    finally:
        await app.activity.quiesce()
        bus.cancel()
        await asyncio.gather(bus, return_exceptions=True)
        await app.database.close()


if __name__ == "__main__":
    asyncio.run(main())
