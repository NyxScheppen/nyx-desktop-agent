"""Real SQLite/MemoryFacade paths, including interrupted commit boundaries."""

import asyncio
import json
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

from nyx.activity.facade import ActivityFacade
from nyx.activity.store import ActivityStore
from nyx.behavior.service import BehaviorService
from nyx.behavior.store import BehaviorStore, SkillStore, skill_snapshot
from nyx.config import ActivityConfig, DesireConfig, ExplorationConfig, MemoryConfig
from nyx.db import Database, connect
from nyx.desire.facade import DesireFacade
from nyx.desire.store import DesireStore
from nyx.enums import (
    ActivityStatus,
    ActivityType,
    DesireStatus,
    DesireType,
    EmotionCategory,
    EnergyState,
    EventType,
    GoalAction,
    MemoryKind,
    TickType,
)
from nyx.eval.evaluator import Evaluator
from nyx.events.bus import EventBus
from nyx.inner_life.reflection import Reflection
from nyx.inner_life.store import InnerLifeStore
from nyx.llm.client import LlmClient
from nyx.memory.facade import MemoryFacade
from nyx.memory.retrieval import MemoryRetrieval
from nyx.memory.store import MemoryStore
from nyx.research.service import ResearchService
from nyx.tools.file_io import build_file_io_tool
from nyx.tools.registry import ToolRegistry
from nyx.types import (
    CurrentState,
    DesireValue,
    Goal,
    InnerDocument,
    InnerTopic,
    LLMOutput,
    LongTermDesire,
    Memory,
    ShortTermDesire,
    Skill,
    Tool,
)

TEXT = "随机分配可减少混杂偏差，但仍需检查依从性和失访。"
URL = "https://example.test/causal"


class Script:
    def __init__(self) -> None:
        self.reject = False
        self.calls: list[str] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        module: str,
        output_type: str,
        correlation_id: str,
        **_kwargs: Any,
    ) -> LLMOutput:
        self.calls.append(output_type)
        data = json.loads(messages[1]["content"])
        result: dict[str, Any]
        if output_type == "exploration_decide":
            if data["results"] and not data["processed_sources"]:
                result = {"action": "read", "index": 0}
            elif data["remaining"]["searches"] == 4:
                result = {"action": "search", "query": data["question"]}
            else:
                result = {"action": "finish", "reason": "证据已检查"}
        elif output_type == "exploration_source_check":
            result = {
                "relevant": not self.reject,
                "usable": True,
                "reason": "资料偏题" if self.reject else "回答当前问题",
            }
        elif output_type == "source_digest":
            result = {
                "summary": TEXT,
                "content_category": "knowledge",
                "points": [{"topic": "因果判断", "content": TEXT}],
            }
        elif output_type == "exploration_finalize":
            result = {
                "summary": TEXT,
                "core_discovery": TEXT,
                "report": [
                    {
                        "section": "因果识别",
                        "claim": TEXT,
                        "citations": [{"quote": TEXT, "source_url": URL}],
                    }
                ],
            }
        elif output_type == "exploration_claim_support":
            result = {"supported": [True]}
        elif output_type == "behavior_reflection":
            result = {
                "observation": "本次使用了限定研究类型的搜索词。",
                "cause_analysis": "这次返回的资料与问题相关，不能推广到所有主题。",
                "effective_strategy": "限定研究类型。",
                "next_strategy": "搜索前先明确研究类型和判断目标。",
                "applicability": "外部资料检索",
                "evidence_refs": ["actions"],
                "skill_change_decision": "update",
                "skill_change_reason": "本次策略有证据支持。",
                "proposed_skill_text": "先明确研究类型和判断目标，再检索资料。",
            }
        else:
            result = {"facts": []}
        return LLMOutput(
            module,
            output_type,
            "script",
            json.dumps(result, ensure_ascii=False),
            correlation_id,
            call_id=f"call-{len(self.calls)}",
        )


@dataclass
class Harness:
    db: Database
    bus: EventBus
    memory: MemoryFacade
    memory_store: MemoryStore
    skills: SkillStore
    behavior: BehaviorService
    research: ResearchService
    script: Script
    fetches: list[str]


@pytest.fixture
async def harness() -> AsyncGenerator[Harness, None]:
    database = await connect(":memory:")
    bus = EventBus(database)
    script = Script()
    llm = cast(LlmClient, script)
    evaluator = Evaluator()
    memory_store = MemoryStore(database)
    memory = MemoryFacade(
        memory_store,
        MemoryRetrieval(memory_store),
        bus,
        llm,
        evaluator,
        MemoryConfig(),
    )
    skills = SkillStore(database)
    await skills.seed(
        {
            "discussion": Skill("discussion", "研究方法初版", ("deep_research",)),
            "conversation": Skill("conversation", "对话方法初版", ()),
            "creation_essay": Skill("creation_essay", "随笔方法初版", ("file_io",)),
        }
    )
    behavior = BehaviorService(BehaviorStore(database), skills, bus, llm)
    memory.behavior = behavior
    tools = ToolRegistry()
    fetches: list[str] = []

    async def search(**_kwargs: Any) -> list[dict[str, str]]:
        return [{"title": "因果研究", "url": URL}]

    async def fetch(url: str) -> dict[str, str]:
        fetches.append(url)
        return {"text": TEXT}

    tools.register(Tool("web_search", "search", {}, search))
    research = ResearchService(
        behavior.store,
        skills,
        behavior,
        memory,
        tools,
        llm,
        evaluator,
        ExplorationConfig(web_enabled=True),
        "角色设定",
        fetch,
    )
    yield Harness(
        database, bus, memory, memory_store, skills, behavior, research, script, fetches
    )
    await bus.close()
    await database.close()


async def test_research_reflection_revision_and_replay(harness: Harness) -> None:
    h = harness
    result = await h.research.run("run1", "怎样判断因果关系", "dialogue", "chat1")
    assert result["status"] == "completed" and result["report"]
    assert (await h.skills.load("discussion")).version == 1
    requested = await h.bus.list_events(event_type=EventType.BEHAVIOR_REFLECTION)
    assert len(requested) == 1
    await h.behavior.apply_event(requested[0], h.memory)
    assert (await h.skills.load("discussion")).version == 2
    lessons = await h.memory_store.list_memories(kind=MemoryKind.LESSON)
    assert len(lessons) == 1
    assert TEXT in lessons[0].content and "【原文证据】" in lessons[0].content
    await h.behavior.apply_event(requested[0], h.memory)
    replay = await h.research.run("run1", "怎样判断因果关系", "dialogue", "chat1")
    assert replay == result and len(h.fetches) == 1
    assert len(await h.skills.history("discussion")) == 2
    assert len(await h.memory_store.list_memories(kind=MemoryKind.LESSON)) == 1
    assert (await h.skills.load("conversation")).version == 1


async def test_rejected_source_never_enters_knowledge(harness: Harness) -> None:
    h = harness
    h.script.reject = True
    await h.research.run("reject", "因果关系", "desire", "activity1")
    assert not await h.memory_store.list_knowledge_chunks()
    assert not await h.memory_store.list_memories(kind=MemoryKind.KNOWLEDGE)
    records = await h.behavior.store.list_records("behavior_reflection")
    assert records[0]["evidence"]["source_excerpts_raw"][0]["source_text_raw"] == TEXT
    actions = records[0]["evidence"]["actions_raw"]
    assert [action["name"] for action in actions].count("prune") == 1


@pytest.mark.parametrize(
    "scenario", ["wrong_topic", "wrong_branch", "provider", "creation"]
)
async def test_autonomous_activity_replay_from_clean_database(
    harness: Harness, scenario: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness
    original = h.script.complete
    desire_store = DesireStore(h.db)
    activities = ActivityStore(h.db)
    now = time.time()
    topic = "莱恩哈特" if scenario.startswith("wrong") else "瘟疫"
    question = (
        "追查同名足球球员" if scenario == "wrong_topic" else f"核实小说里的{topic}"
    )
    config = ExplorationConfig(web_enabled=True, rate_limit_hours=0)
    llm = cast(LlmClient, h.script)
    desire = DesireFacade(
        desire_store, h.bus, llm, Evaluator(), DesireConfig(), h.memory.list_memories,
        list_explorations=activities.list_exploration_history,
        canon="尼克斯在《诺斯艾兰》中经历瘟疫，莱恩哈特是待确认的小说人物。",
    )

    async def get_state() -> CurrentState:
        return CurrentState(
            0, 0, EmotionCategory.NEUTRAL, InnerDocument([], 1, now),
            80, EnergyState.OKAY, None, [],
        )

    async def get_observation() -> dict[str, str]:
        return {}

    facade = ActivityFacade(
        activities, h.bus, llm, Evaluator(), h.research.tools, desire, h.memory,
        get_state, get_observation, ActivityConfig(), config, "角色",
        can_observe=lambda: False,
        skill_store=h.skills,
    )
    facade.research = h.research
    h.research.resume_activity = facade.resume_research_activity
    provider_recovered = False
    branch_queries: list[str] = []

    class BalanceError(RuntimeError):
        status_code = 402

    async def scripted(messages: list[dict[str, Any]], **kwargs: Any) -> LLMOutput:
        output_type = kwargs["output_type"]
        if (
            scenario == "provider" and output_type == "exploration_decide"
            and not provider_recovered and json.loads(messages[1]["content"])["results"]
        ):
            raise BalanceError("Insufficient Balance")
        fixtures: dict[str, dict[str, Any]] = {
            "exploration_scope": {
                "decision": "prune" if scenario == "wrong_topic" else "aligned",
                "reason": (
                    "同名球员无法说明小说人物" if scenario == "wrong_topic"
                    else "小说内证据"
                ),
            },
            "desire": {"description": "同一份词典里写三则条目", "count": 3},
            "creation_plan": {"theme": "私人词典", "form": "essay"},
            "creation": {"title": "私人词典", "content": "一.等待\n二.沉默\n三.道别"},
        }
        if scenario == "wrong_branch" and output_type == "exploration_decide":
            data = json.loads(messages[1]["content"])
            branch_queries.append(data["question"])
            steps = [
                {"action": "follow_up", "question": "查同名足球球员"},
                {"action": "search", "query": "莱恩哈特 足球"},
                {"action": "prune", "index": 0, "reason": "同名球员与小说无关"},
                {"action": "finish", "reason": "缺少小说原文"},
            ]
            fixtures[output_type] = steps[len(branch_queries) - 1]
        if output_type not in fixtures:
            return await original(messages, **kwargs)
        return LLMOutput(
            kwargs["module"], output_type, "script",
            json.dumps(fixtures[output_type], ensure_ascii=False),
            kwargs["correlation_id"],
        )

    monkeypatch.setattr(h.script, "complete", scripted)
    if scenario == "creation":
        h.research.tools.register(build_file_io_tool(tmp_path))
        await desire_store.upsert_value(
            DesireValue(DesireType.CREATION, 1, 1, 0.5, now)
        )
        generated, = await desire.evaluate()
        assert generated.goal is not None and generated.goal.count == 1
        generated.goal.count = 3  # Simulate a persisted goal from the old policy.
        await desire_store.update_desire(generated)
        desire_id = generated.id
    else:
        await desire_store.insert_long_term(LongTermDesire(
            "lore", now, DesireType.EXPLORATION, "理解小说里的自己", "理解小说里的自己",
            0.5, 0, [topic],
        ))
        desire_id = scenario
        await desire_store.add_desire(ShortTermDesire(
            desire_id, now, DesireType.EXPLORATION, 1, question,
            Goal(GoalAction.READ, 1, topic), parent_long_term_id="lore",
        ))

    async def tick() -> None:
        await facade.on_tick(TickType.SCHEDULE_BLOCK_START)
        task = cast(asyncio.Task[None] | None, getattr(facade, "_task"))
        if task is not None:
            await task

    await tick()
    if scenario == "provider":
        records = await h.behavior.store.list_records("research_run")
        assert len(records) == 1 and records[0]["status"] == "paused"
        run_id = records[0]["id"]
        assert not await h.behavior.store.list_records("behavior_reflection")
        saved = await activities.get(records[0]["activity"]["id"])
        assert saved is not None and saved.status is ActivityStatus.PAUSED
        await tick()
        assert len(await h.behavior.store.list_records("research_run")) == 1
        provider_recovered = True
        result = await h.research.resume(run_id)
        assert result["outcome"] == "won" and result["run_id"] == run_id
        assert sum(action["name"] == "web_search" for action in result["actions"]) == 1
        assert h.fetches == [URL]

    ends = await h.bus.list_events(event_type=EventType.ACTIVITY_END)
    for event in ends:
        await desire.add_value(event, "test.activity_end")
        await desire.add_value(event, "test.activity_end")
    settled = await desire_store.get_desire(desire_id)
    assert settled is not None
    assert settled.status is (
        DesireStatus.SATISFIED if scenario in {"provider", "creation"}
        else DesireStatus.EXPIRED
    )
    await tick()
    records = await h.behavior.store.list_records("research_run")
    reflections = await h.behavior.store.list_records("behavior_reflection")
    if scenario == "creation":
        files = list((tmp_path / "creations").glob("*.md"))
        assert len(files) == 1 and "三.道别" in files[0].read_text(encoding="utf-8")
        assert settled.goal is not None
        assert settled.goal.count == settled.goal_progress == 1
        results = await activities.list_results(10, activity_type=ActivityType.CREATION)
        assert len(results) == 1
    else:
        assert len(records) == len(reflections) == 1
    if scenario.startswith("wrong"):
        assert not h.fetches
        actions = reflections[0]["evidence"]["actions_raw"]
        assert any(action["name"] == "prune" for action in actions)
        if scenario == "wrong_branch":
            assert branch_queries == [
                question, "查同名足球球员", "查同名足球球员", question
            ]


async def test_experience_recall_filters_skill_before_ranking(harness: Harness) -> None:
    h = harness
    for index in range(25):
        target = "discussion" if index == 0 else "conversation"
        lesson = await h.memory.prepare_behavior_experience(
            str(index),
            f"因果关系策略 {target} {index}",
            "因果关系策略",
        )
        await h.memory_store.add(lesson)
        await h.behavior.store.save(
            "behavior_reflection",
            {
                "id": str(index),
                "status": "completed",
                "target_skill": target,
                "experience_id": lesson.id,
                "experience_content_raw": lesson.content,
            },
        )
    unknown = await h.memory.prepare_behavior_experience(
        "unknown",
        "因果关系策略 无法证明归属",
        "因果关系策略",
    )
    await h.memory_store.add(unknown)
    assert await h.memory_store.count_new(None, 0) == 0
    assert await h.memory_store.count_new(MemoryKind.LESSON, 0) == 26
    research_lessons = await h.memory.search_behavior_experiences(
        "因果关系", "discussion"
    )
    assert [item.id for item in research_lessons] == ["experience:0"]
    conversation = await h.memory.search_behavior_experiences(
        "因果关系", "conversation"
    )
    assert conversation and all("conversation" in item.content for item in conversation)
    await h.research.run("isolated", "因果关系", "dialogue", "isolated")
    record = await h.behavior.store.get("research_run", "isolated")
    assert record
    assert record["activity"]["progress"]["exploration"]["strategy_lessons"] == [
        "因果关系策略 discussion 0",
    ]
    await h.memory_store.delete_many(["experience:0"])
    assert not await h.memory.search_behavior_experiences("因果关系", "discussion")


async def test_user_ooc_correction_enters_inner_reflection(harness: Harness) -> None:
    h = harness
    feedback = "这句太像客服了，OOC；我希望你表达自己的想法。"
    correction_id = ""
    excluded: list[str] = []
    for trigger, text in (
        ("user_correction", feedback),
        ("ooc", feedback),
        ("research", "检索策略"),
        ("user_correction", ""),
    ):
        key = f"feedback-{trigger}-{len(excluded)}"
        event = await h.behavior.submit(
            key, "conversation",
            {
                "trigger_type": trigger,
                "user_feedback_raw": text,
                "assistant_output_raw": "让我来帮你处理您的请求。",
                "evidence_ids": ["actions"],
            },
            key,
        )
        assert await h.memory.count_new(None, 0) == int(bool(correction_id))
        await h.behavior.apply_event(event, h.memory)
        await h.behavior.apply_event(event, h.memory)
        record = await h.behavior.store.get(
            "behavior_reflection", event.content["reflection_id"]
        )
        assert record and record.get("experience_id")
        if trigger == "user_correction" and text:
            correction_id = record["experience_id"]
        else:
            excluded.append(record["experience_id"])
    eligible = await h.memory.inner_reflection_memories()
    assert [item.id for item in eligible] == [correction_id]
    assert feedback in eligible[0].content
    assert await h.memory.count_new(None, 0) == 1
    assert await h.memory.count_new(MemoryKind.LESSON, 0) == 4

    class ReflectionModel:
        prompt = ""

        async def complete(
            self, messages: list[dict[str, Any]], **kwargs: Any,
        ) -> LLMOutput:
            self.prompt = messages[1]["content"]
            return LLMOutput(
                "inner_life", "reflection", "fixture",
                '{"summary":"回看用户纠正", "patches":[], "long_term_desires":[]}',
                kwargs["correlation_id"],
            )

    model = ReflectionModel()
    llm = cast(LlmClient, model)
    store = InnerLifeStore(h.db)
    await store.upsert_document(InnerDocument(
        [InnerTopic("identity", "self", "自我理解", "我是有自己想法的同伴。")], 1, 0,
    ))
    evaluator = Evaluator()
    desire = DesireFacade(
        DesireStore(h.db), h.bus, llm, evaluator, DesireConfig(),
        h.memory.list_memories,
    )
    reflection = Reflection(store, h.memory, desire, llm, evaluator, DesireConfig())
    await reflection.prepare("inner-feedback")
    assert f"[memory:{correction_id}]" in model.prompt and feedback in model.prompt
    assert all(f"[memory:{item}]" not in model.prompt for item in excluded)

    saved = await h.memory_store.get(correction_id)
    assert saved is not None
    await h.memory_store.strengthen(correction_id, saved.created_at + 100)
    assert await h.memory.count_new(None, saved.created_at + 1) == 0
    await h.memory_store.delete_many([correction_id])
    assert not await h.memory.inner_reflection_memories()
    assert await h.memory.count_new(None, 0) == 0


async def test_ooc_keeps_execution_role_reference_across_restart(
    harness: Harness,
) -> None:
    h = harness
    reference = {"canon": "你是 Alice，表达直接。", "inner_document": {"revision": 3}}
    await h.skills.for_execution("alice-turn", "conversation", "聊天", reference)
    await h.skills.for_execution(
        "alice-turn", "conversation", "重放", {"canon": "新设定"}
    )
    evaluator = Evaluator(on_failure=h.memory.record_failure_signal)
    await evaluator.evaluate(
        LLMOutput(
            "expression",
            "speak",
            "script",
            "作为一个AI，无法回答",
            "alice-turn",
        )
    )
    records = await h.behavior.store.list_records("behavior_reflection")
    assert len(records) == 1
    assert records[0]["evidence"]["role_reference_raw"] == reference
    assert not await h.memory_store.list_memories(kind=MemoryKind.LESSON)


async def test_fetch_failure_is_terminal_and_does_not_use_snippets(
    harness: Harness,
) -> None:
    h = harness

    async def fail(**_kwargs: Any) -> dict[str, str]:
        return {"error": "fetch refused"}

    h.research.fetch_source = fail
    result = await h.research.run("failure", "因果关系", "dialogue", "chat2")
    assert result["status"] == "failed" and "fetch refused" in result["error"]
    assert not await h.memory_store.list_knowledge_chunks()
    assert "exploration_finalize" not in h.script.calls
    assert await h.research.run("failure", "因果关系", "dialogue", "chat2") == result


async def test_interrupt_digest_resumes_without_refetch(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness
    original = h.memory.digest_source_block

    async def interrupt(*_args: Any, **_kwargs: Any) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr(h.memory, "digest_source_block", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await h.research.run("pause", "因果关系", "dialogue", "chat3")
    assert not await h.behavior.store.list_records("behavior_reflection")
    monkeypatch.setattr(h.memory, "digest_source_block", original)
    result = await h.research.resume("pause")
    assert result["status"] == "completed" and len(h.fetches) == 1


async def test_experience_rollback_prevents_skill_update(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness
    event = await h.behavior.submit(
        "rollback",
        "discussion",
        {
            "evidence_ids": ["actions"],
            "topic_raw": "测试问题",
            "skill_snapshot_raw": skill_snapshot(await h.skills.load("discussion")),
        },
        "rollback",
    )
    original = h.memory.commit_behavior_experience

    async def fail_after_write(memory: Memory, cid: str) -> None:
        await original(memory, cid)
        raise RuntimeError("commit probe")

    monkeypatch.setattr(h.memory, "commit_behavior_experience", fail_after_write)
    with pytest.raises(RuntimeError, match="commit probe"):
        await h.behavior.apply_event(event, h.memory)
    assert (await h.skills.load("discussion")).version == 1
    assert not await h.memory_store.list_memories(kind=MemoryKind.LESSON)
    monkeypatch.setattr(h.memory, "commit_behavior_experience", original)
    await h.behavior.apply_event(event, h.memory)
    assert (await h.skills.load("discussion")).version == 2
    assert h.script.calls.count("behavior_reflection") == 1


async def test_execution_snapshot_stays_pinned_and_direct_skill_write_rejected(
    harness: Harness,
) -> None:
    h = harness
    pinned = await h.skills.for_execution("turn", "discussion", "原问题")
    async with h.db.transaction():
        with pytest.raises(ValueError, match="行为反思"):
            await h.skills.apply("missing", "discussion", 1, "越过反思")
    event = await h.behavior.submit(
        "update",
        "discussion",
        {
            "evidence_ids": ["actions"],
            "topic_raw": "问题",
        },
        "update",
    )
    await h.behavior.apply_event(event, h.memory)
    resumed = await h.skills.for_execution("turn", "discussion", "恢复问题")
    assert pinned == resumed and pinned.version == 1
    assert (await h.skills.for_execution("next", "discussion", "新问题")).version == 2


@pytest.mark.parametrize("error_type", ["lost_ack", "db_timeout"])
async def test_uncertain_knowledge_commit_reuses_receipt(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    error_type: str,
) -> None:
    import sqlite3

    h = harness
    original = h.memory.remember_research_knowledge

    async def lost_ack(*args: Any, **kwargs: Any) -> Any:
        await original(*args, **kwargs)
        if error_type == "db_timeout":
            from nyx.db import DatabaseOperationTimeout

            raise DatabaseOperationTimeout("DB commit acknowledgement timed out")
        raise sqlite3.OperationalError("lost commit acknowledgement")

    monkeypatch.setattr(h.memory, "remember_research_knowledge", lost_ack)
    result = await h.research.run("uncertain", "因果关系", "dialogue", "uncertain")
    assert result["status"] == "uncertain"
    assert not await h.behavior.store.list_records("behavior_reflection")
    assert len(await h.memory_store.list_memories(kind=MemoryKind.KNOWLEDGE)) == 1
    monkeypatch.setattr(h.memory, "remember_research_knowledge", original)
    result = await h.research.resume("uncertain")
    assert result["status"] == "completed" and len(h.fetches) == 1
    assert len(await h.memory_store.list_memories(kind=MemoryKind.KNOWLEDGE)) == 1


async def test_wait_answer_and_explicit_cancel_are_durable(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness
    original = h.script.complete

    async def ask(messages: list[dict[str, Any]], **kwargs: Any) -> LLMOutput:
        data = json.loads(messages[-1]["content"])
        if kwargs["output_type"] == "exploration_decide" and not data["user_answers"]:
            return LLMOutput(
                "activity",
                kwargs["output_type"],
                "script",
                '{"action":"ask_user","question":"哪类因果研究？"}',
                kwargs["correlation_id"],
            )
        return await original(messages, **kwargs)

    monkeypatch.setattr(h.script, "complete", ask)
    result = await h.research.run("wait", "因果关系", "dialogue", "wait")
    assert result["status"] == "waiting_user"
    assert not await h.behavior.store.list_records("behavior_reflection")
    with pytest.raises(ValueError, match="回答"):
        await h.research.resume("wait")
    result = await h.research.resume("wait", "随机试验")
    assert result["status"] == "completed"
    record = await h.behavior.store.get("research_run", "wait")
    assert record and any(
        a.get("text") == "随机试验"
        for a in record["activity"]["progress"]["exploration"]["actions"]
    )
    await h.research.run("cancel", "因果关系", "dialogue", "cancel")
    result = await h.research.cancel("cancel")
    assert result["status"] == "cancelled"
    assert await h.research.resume("cancel") == result
    assert await h.research.cancel("cancel") == result


async def test_active_cancel_settles_and_keeps_actual_trace(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness
    reached = asyncio.Event()

    async def pause(**_kwargs: Any) -> dict[str, str]:
        reached.set()
        await asyncio.Event().wait()
        return {}

    monkeypatch.setattr(h.research, "fetch_source", pause)
    task = asyncio.create_task(
        h.research.run("active", "因果关系", "dialogue", "active")
    )
    await asyncio.wait_for(reached.wait(), 5)
    cancelled = await h.research.cancel("active")
    assert cancelled["status"] == "cancelled"
    assert (await task)["status"] == "cancelled"
    record = await h.behavior.store.get("research_run", "active")
    assert record and record["settled"]
    assert any(
        a["status"] == "interrupted"
        for a in record["activity"]["progress"]["exploration"]["actions"]
    )


async def test_stale_skill_proposal_requires_new_behavior_reflection(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness
    evidence = {"evidence_ids": ["actions"], "topic_raw": "研究问题"}
    first = await h.behavior.submit("first", "discussion", evidence, "first")
    apply = h.behavior._apply_skill  # pyright: ignore[reportPrivateUsage]

    async def interrupt(_record: dict[str, Any]) -> None:
        raise RuntimeError("stop after persisted reflection")

    monkeypatch.setattr(h.behavior, "_apply_skill", interrupt)
    with pytest.raises(RuntimeError):
        await h.behavior.apply_event(first, h.memory)
    monkeypatch.setattr(h.behavior, "_apply_skill", apply)
    second = await h.behavior.submit("second", "discussion", evidence, "second")
    await h.behavior.apply_event(second, h.memory)
    await h.behavior.apply_event(first, h.memory)
    old = await h.behavior.store.get(
        "behavior_reflection", first.content["reflection_id"]
    )
    assert old and old["skill_update_status"] == "conflict"
    events = await h.bus.list_events(event_type=EventType.BEHAVIOR_REFLECTION)
    recheck = next(e for e in events if e.id not in {first.id, second.id})
    await h.behavior.apply_event(recheck, h.memory)
    assert (await h.skills.load("discussion")).version == 2
    latest = await h.behavior.store.get(
        "behavior_reflection", recheck.content["reflection_id"]
    )
    assert latest and latest["skill_update_status"] == "no_change"


async def test_ooc_attribution_filters_non_reply_outputs(harness: Harness) -> None:
    from nyx.behavior.context import behavior_context

    h = harness
    context = {
        "scenario": "reply",
        "output_module": "expression",
        "output_type": "speak",
        "topic_raw": "聊天",
        "assistant_output_raw": "不符合角色的答复",
        "skill_snapshot_raw": skill_snapshot(await h.skills.load("conversation")),
    }
    token = behavior_context.set(context)
    try:
        await h.behavior.record_signal("ooc", "voice", "需要检查", "voice")
        context["output_module"] = "behavior"
        await h.behavior.record_signal("ooc", "voice", "不能递归", "reflection")
        context["scenario"] = "research"
        await h.behavior.record_signal(
            "tool_failure", "research", "不能串线", "research"
        )
    finally:
        behavior_context.reset(token)
    records = await h.behavior.store.list_records("behavior_reflection")
    assert len(records) == 1 and records[0]["target_skill"] == "conversation"
    assert records[0]["evidence"]["assistant_output_raw"] == "不符合角色的答复"


async def test_invalid_reflection_keeps_originals_and_stops_after_three_attempts(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness

    async def invalid(*_args: Any, **kwargs: Any) -> LLMOutput:
        return LLMOutput(
            "behavior",
            "behavior_reflection",
            "script",
            "{invalid",
            kwargs["correlation_id"],
        )

    monkeypatch.setattr(h.script, "complete", invalid)
    event = await h.behavior.submit(
        "invalid", "conversation", {"evidence_ids": []}, "invalid"
    )
    await h.behavior.apply_event(event, h.memory)
    await h.behavior.apply_event(event, h.memory)
    record = await h.behavior.store.get(
        "behavior_reflection", event.content["reflection_id"]
    )
    assert record and record["skill_update_status"] == "invalid_output"
    assert len(record["model_attempts"]) == 3
    assert all(a["output_raw"] == "{invalid" for a in record["model_attempts"])
    assert (await h.skills.load("conversation")).version == 1
    assert not await h.memory_store.list_memories(kind=MemoryKind.LESSON)
