"""Exercise research questions, scope retry, and concurrent chat."""

import asyncio
import hashlib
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
from openai import PermissionDeniedError

from nyx.activity.lifecycle import goal_met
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
        self.fail_provider_request = False

    async def ainvoke(self, messages: list[Any], **_kwargs: Any) -> AIMessage:
        output_type, correlation = self.call.get()
        if output_type == "exploration_scope" and self.fail_provider_request:
            request = httpx.Request(
                "POST", "https://provider.example/v1/chat/completions"
            )
            response = httpx.Response(403, request=request)
            raise PermissionDeniedError(
                "Error code: 403 - Insufficient account balance",
                response=response,
                body={
                    "code": "INSUFFICIENT_BALANCE",
                    "message": "Insufficient account balance",
                },
            )
        if output_type == "exploration_scope":
            data = await self.scope_decision(messages)
        elif output_type == "exploration_user_answer_assessment":
            answer = json.loads(messages[-1].content)["answer"]
            data = {
                "resolved": answer != "其实我也不太知道。",
                "reason": "按完整答复判断是否回应缺口",
                "summary": answer,
            }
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
        if "德里赫特" in question:
            data = json.loads(messages[-1].content)
            assert data["knowledge_memory"] == {"facts": [], "chunks": []}
            related = [
                item
                for item in data["previous_clarifications"]
                if item.get("relevance") == "same_entity"
            ]
            assert len(related) == 1, data["previous_clarifications"]
            assert "德里赫特" in related[0]["answer"]
            assert "莱恩哈特" not in related[0]["answer"]
            assert "地名" not in related[0]["answer"]
            return {
                "decision": "ask_user",
                "reason": "人物身份已有作者答复，只缺少与身世线的关系",
                "question": (
                    "德里赫特与尼克斯从北方小镇求学、瘟疫后成为旅行医生的经历"
                    "有什么关系？"
                ),
            }
        if question == "并发研究测试":
            self.research_started.set()
            await self.release_research.wait()
        if "超时" in question and not self.retried:
            self.retried = True
            await asyncio.Event().wait()
        if "兜底" in question:
            data = json.loads(messages[-1].content)
            assert data["knowledge_memory"] == {"facts": [], "chunks": []}
            answered = [
                item
                for item in data["previous_clarifications"]
                if item.get("topic") == question
                and item.get("answer") == "这一段还没写到。"
            ]
            if answered:
                assert answered[0].get("question")
                return {
                    "decision": "ask_user",
                    "reason": "复用作者对同一缺口的答复",
                    "question": answered[0]["question"],
                }
            if "另一个" in question:
                return {
                    "decision": "ask_user",
                    "reason": "该具体缺口尚无澄清",
                    "question": "这本书里另一个具体问题的出处在哪一章？",
                }
            return {"decision": "aligned", "reason": "与作品相关"}
        return {
            "decision": "ask_user", "reason": "缺少正文",
            "question": (
                "能告诉我第二段的出处吗？"
                if "第二段" in question
                else (
                    "能告诉我第一段的出处吗？"
                    if "第一段" in question
                    else "可以给我《验收小说》的出处吗？"
                )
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
        async def start(
            question: str,
            *,
            parent_long_term_id: str | None = None,
            topic: str | None = None,
        ) -> str:
            research_scope = {"interest": "文学", "topic": topic or question}
            progress: dict[str, Any] = {
                "intent": question,
                "research_scope": research_scope,
                "exploration": {"initial_question": question},
            }
            if parent_long_term_id is not None:
                progress["parent_long_term_id"] = parent_long_term_id
            activity = Activity(
                str(uuid4()), ActivityType.FREE_EXPLORATION, "test",
                ActivityStatus.RUNNING, progress, time.time(),
            )
            await store.insert(activity)
            await app.activity._execute(activity)  # pyright: ignore[reportPrivateUsage]
            return f"research:activity:{activity.id}"

        legacy = "你手边有这段的原文吗？"
        with patch("nyx.research.service._chat_question_text", return_value=legacy):
            first = await start("查《验收小说》的第一段")
            await app.expression.sync_research_questions(research)
        same_first = await start("查《验收小说》的第一段")
        second = await start("查《验收小说》的第二段")
        await app.expression.sync_research_questions(research)
        await app.expression.sync_research_questions(research)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_app(app)), base_url="http://127.0.0.1:8000",
        ) as client:
            response = await client.get("/api/events/log", params={"event_type": "ask"})
            events = response.json()
            assert len(events) == 3 and all(
                event["type"] == EventType.ASK for event in events
            ), events
            legacy_event = None
            events_by_attempt = {}
            for event in events:
                raw_event = await app.bus.get_event(event["id"])
                assert raw_event is not None
                if raw_event.content["content"] == legacy:
                    legacy_event = event
                    continue
                events_by_attempt[event["content"]["attempt_id"]] = event
            assert legacy_event is not None
            events_by_run = {
                event["content"]["research_run_id"]: event
                for event in events_by_attempt.values()
            }
            assert set(events_by_run) == {first, second}
            assert len(events_by_attempt) == 2
            first_event = events_by_run[first]
            second_event = events_by_run[second]
            raw = await app.bus.get_event(legacy_event["id"])
            assert raw is not None and raw.content["content"] == legacy
            first_text = first_event["content"]["content"]
            second_text = second_event["content"]["content"]
            assert "《验收小说》的第一段" in first_text
            assert "能告诉我第一段的出处吗？" in first_text
            assert "《验收小说》的第二段" in second_text
            assert "能告诉我第二段的出处吗？" in second_text
            attempts = {
                run_id: event["content"]["attempt_id"]
                for run_id, event in events_by_run.items()
            }
            assert attempts[first] != attempts[second]
            assert (
                legacy_event["content"]["attempt_id"] == attempts[first]
            )
            same_first_row = await research.store.get("research_run", same_first)
            assert same_first_row
            assert same_first_row.get("chat_attempt_id") == attempts[first]
            await outbox.scan()
            assert await outbox.claim() is None, "The question belongs to main chat"
            pending = (await client.get("/api/questions/pending")).json()["questions"]
            assert len(pending) == 2 and all(
                "expires_at" not in item for item in pending
            )
            pending_by_attempt = {
                item["attempt_id"]: item for item in pending
            }
            assert set(pending_by_attempt) == set(attempts.values())
            assert pending_by_attempt[attempts[first]]["text"] == first_text
            assert pending_by_attempt[attempts[second]]["text"] == second_text
            user_events_before = await app.bus.list_events(
                event_type=EventType.USER_MESSAGE
            )
            first_request_id = str(uuid4())
            reply = await client.post(
                f"/api/questions/{attempts[first]}/answer",
                json={
                    "answer": "第一段在第一章。",
                    "request_id": first_request_id,
                },
            )
            assert reply.status_code == 200 and reply.json()["status"] == "answered"
            retry = await client.post(
                f"/api/questions/{attempts[first]}/answer",
                json={
                    "answer": "第一段在第一章。",
                    "request_id": first_request_id,
                },
            )
            assert retry.status_code == 200 and retry.json()["status"] == "answered"
            assert await app.bus.list_events(
                event_type=EventType.USER_MESSAGE
            ) == user_events_before
            async with asyncio.timeout(10):
                while True:
                    first_row = await research.store.get("research_run", first)
                    same_first_row = await research.store.get(
                        "research_run", same_first
                    )
                    second_row = await research.store.get("research_run", second)
                    if first_row and same_first_row and second_row and (
                        first_row["status"] == "paused"
                        and same_first_row["status"] == "paused"
                        and second_row["status"] == "waiting_user"
                    ):
                        break
                    await asyncio.sleep(0.01)
            first_row = await research.store.get("research_run", first)
            same_first_row = await research.store.get("research_run", same_first)
            second_row = await research.store.get("research_run", second)
            assert first_row and same_first_row and second_row
            first_actions = first_row["activity"]["progress"]["exploration"][
                "actions"
            ]
            same_first_actions = same_first_row["activity"]["progress"][
                "exploration"
            ]["actions"]
            second_actions = second_row["activity"]["progress"]["exploration"][
                "actions"
            ]
            assert [
                action["text"] for action in first_actions
                if action["name"] == "user_answer"
            ] == ["第一段在第一章。"]
            assert [
                action["text"] for action in same_first_actions
                if action["name"] == "user_answer"
            ] == ["第一段在第一章。"]
            assert not any(action["name"] == "user_answer" for action in second_actions)
            second_request_id = str(uuid4())
            reply = await client.post(
                f"/api/questions/{attempts[second]}/answer",
                json={
                    "answer": "第二段在第二章。",
                    "request_id": second_request_id,
                },
            )
            assert reply.status_code == 200 and reply.json()["status"] == "answered"
            assert await app.bus.list_events(
                event_type=EventType.USER_MESSAGE
            ) == user_events_before
            async with asyncio.timeout(10):
                while await app.expression.pending_questions():
                    await asyncio.sleep(0.01)
            for key, expected_answer in (
                (first, "第一段在第一章。"),
                (same_first, "第一段在第一章。"),
                (second, "第二段在第二章。"),
            ):
                row = await research.store.get("research_run", key)
                assert row is not None and row["status"] == "paused"
                actions = row["activity"]["progress"]["exploration"]["actions"]
                assert [x["text"] for x in actions if x["name"] == "user_answer"] == [
                    expected_answer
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
                assert row["result"]["outcome"] == "resolved_by_user"
                assert row["result"]["unresolved_questions"] == []
                assert row["result"]["core_discovery"] == ""
                assert row["result"]["knowledge"] == []
                assert goal_met({"action": "explore"}, row["result"])
                assessment = next(
                    action["assessment"]
                    for action in row["activity"]["progress"]["exploration"]["actions"]
                    if action["name"] == "user_answer"
                )
                assert assessment["resolved"] is True
            print(
                "PASS identical evidence requests share replies; "
                "distinct gaps stay separate"
            )

        fiction_parent = str(uuid4())
        for old_question, answered_question, old_answer, old_parent in (
            (
                "尼克斯大学时期有哪些朋友？",
                "关于《验收小说》，尼克斯大学时期有哪些朋友？",
                "有一个毒舌的男生德里赫特，一个贵族小姐莉莉丝。",
                fiction_parent,
            ),
            (
                "《另一部作品》里的德里赫特是谁？",
                "关于《另一部作品》，德里赫特是谁？",
                "德里赫特是一个地名。",
                str(uuid4()),
            ),
            (
                "尼克斯旅行时认识了谁？",
                "关于《验收小说》，尼克斯旅行时认识了谁？",
                "莱恩哈特是旅行医生的老师。",
                fiction_parent,
            ),
        ):
            old_id = f"research:activity:{uuid4()}"
            await research.store.save("research_run", {
                "id": old_id,
                "origin": "desire",
                "correlation_id": old_parent,
                "status": "failed",
                "created_at": time.time(),
                "question": old_question,
                "activity": {"progress": {
                    "parent_long_term_id": old_parent,
                    "exploration": {"actions": [{
                        "name": "user_answer",
                    "question": answered_question,
                        "text": old_answer,
                    }]},
                }},
            })
        character_run = await start(
            "确认《验收小说》里德里赫特与尼克斯身世线的关系。",
            parent_long_term_id=fiction_parent,
            topic="德里赫特",
        )
        character_record = await research.store.get("research_run", character_run)
        assert character_record and character_record["status"] == "waiting_user"
        character_checkpoint = character_record["activity"]["progress"]["exploration"]
        assert [action["name"] for action in character_checkpoint["actions"]] == [
            "select_topic", "ask_user",
        ]
        assert "人物" not in character_checkpoint["waiting_question"]
        assert "地名" not in character_checkpoint["waiting_question"]
        assert "经历有什么关系" in character_checkpoint["waiting_question"]
        print("PASS related author facts narrow the next question before retrieval")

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
            duplicate = await start("兜底查《待完稿验收小说》的原文")
            duplicate_row = await research.store.get("research_run", duplicate)
            assert duplicate_row
            assert duplicate_row["result"]["outcome"] == "resolved_by_user"
            assert "chat_attempt_id" not in duplicate_row
            unrelated = await start(
                "兜底查《待完稿验收小说》的另一个问题"
            )
            unrelated_row = await research.store.get("research_run", unrelated)
            assert unrelated_row and unrelated_row["status"] == "waiting_user"
            assert "chat_attempt_id" in unrelated_row
            await app.activity.resume_pending_research(time.time())
            async with asyncio.timeout(10):
                while True:
                    row = await research.store.get("research_run", missing)
                    if (
                        row and row.get("settled")
                        and not await app.activity.get_current()
                    ):
                        break
                    await asyncio.sleep(0.01)
            assert row["result"]["outcome"] == "resolved_by_user"
            print("PASS automatic memory lookup, chat fallback and prior author answer")

            for answer, expected, exhausted in (
                ("其实我也不太知道。", "exhausted", False),
                ("我不知道具体页码，但第一段在第一章。", "resolved_by_user", False),
                ("其实我也不太知道。", "exhausted", True),
                ("我不知道具体页码，但第一段在第一章。", "resolved_by_user", True),
            ):
                run_id = await start(f"查《答复判断小说{expected}{exhausted}》的第一段")
                row = await research.store.get("research_run", run_id)
                assert row and row["status"] == "waiting_user"
                if exhausted:
                    row["activity"]["progress"]["exploration"].update(
                        elapsed_seconds=policy(
                            "research", "engine._MAX_SECONDS", float
                        ),
                        steps=policy("research", "engine._MAX_STEPS", int),
                        tokens=policy("research", "engine._MAX_TOKENS", int),
                    )
                    await research.store.save("research_run", row)
                response = await client.post(
                    f"/api/questions/{row['chat_attempt_id']}/answer",
                    json={"answer": answer, "request_id": str(uuid4())},
                )
                assert response.status_code == 200
                async with asyncio.timeout(10):
                    while True:
                        await app.activity.resume_pending_research(time.time())
                        row = await research.store.get("research_run", run_id)
                        if (
                            row and row.get("settled")
                            and not await app.activity.get_current()
                        ):
                            break
                        await asyncio.sleep(0.01)
                assert row["result"]["outcome"] == expected
                assert row["result"]["core_discovery"] == ""
                assert row["result"]["knowledge"] == []
                if expected == "exhausted":
                    assert row["result"]["unresolved_questions"]
                    assert not goal_met({"action": "explore"}, row["result"])
                    reflection_id = (
                        "behavior:"
                        + hashlib.sha256(run_id.encode()).hexdigest()
                    )
                    reflection = await research.store.get(
                        "behavior_reflection", reflection_id
                    )
                    assert reflection and reflection["evidence"][
                        "result_raw"
                    ]["outcome"] == "exhausted"
            print(
                "PASS unknown stays unresolved; concrete answer resolves research "
                "even after the search budget is exhausted"
            )

        model.fail_provider_request = True
        try:
            provider_failure = await start("余额不足服务错误验收")
        finally:
            model.fail_provider_request = False
        provider_record = await research.store.get("research_run", provider_failure)
        assert (
            provider_record
            and provider_record["status"] == "paused"
            and not provider_record.get("settled")
        )
        provider_reflection_id = (
            "behavior:"
            + hashlib.sha256(provider_failure.encode()).hexdigest()
        )
        assert await research.store.get(
            "behavior_reflection", provider_reflection_id
        ) is None
        print("PASS provider errors pause without creating behavior lessons")

        legacy_reflection_id = f"behavior:legacy-provider:{uuid4()}"
        await research.store.save("behavior_reflection", {
            "id": legacy_reflection_id,
            "status": "queued",
            "created_at": time.time(),
            "correlation_id": legacy_reflection_id,
            "target_skill": "discussion",
            "skill_update_status": "pending",
            "evidence": {
                "trigger_type": "research_outcome",
                "result_raw": {
                    "outcome": "failed",
                    "error": "Error code: 403 INSUFFICIENT_BALANCE",
                },
            },
            "logs": [],
        })
        await app.behavior.apply_event(
            internal_event(
                EventType.BEHAVIOR_REFLECTION,
                {"reflection_id": legacy_reflection_id},
                legacy_reflection_id,
            ),
            app.memory,
        )
        legacy_reflection = await research.store.get(
            "behavior_reflection", legacy_reflection_id
        )
        assert legacy_reflection and legacy_reflection["status"] == "skipped"
        print("PASS legacy provider reflections are skipped without model calls")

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
