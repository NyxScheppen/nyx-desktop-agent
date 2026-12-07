import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, cast
from uuid import uuid4

from nyx.config import DesireConfig
from nyx.desire.store import DesireStore
from nyx.desire.value import (
    REFUND_DELTA,
    action_priority,
    apply_pressure,
    at_peak,
    decay_value,
    default_value,
    is_expressible,
    raise_suppression,
    recover_suppression,
    reinforce_weight,
)
from nyx.enums import ActivityType, DesireStatus, DesireType, EventType, GoalAction
from nyx.eval.evaluator import Evaluator
from nyx.events.bus import EventBus
from nyx.events.event import SECONDS_PER_DAY, internal_event
from nyx.inner_life.emotion import ENERGY_REST_THRESHOLD
from nyx.llm.client import LlmClient
from nyx.memory.retrieval import EmbedFn, cosine
from nyx.policy import policy
from nyx.types import (
    DesireValue,
    Event,
    Goal,
    LongTermDesire,
    Memory,
    ShortTermDesire,
)

_LONG_TERM_PRESSURE_DELTA = policy(
    "desire", "lifecycle._LONG_TERM_PRESSURE_DELTA", float
)  # 每周期按长期 strength 缩放对应类型压力
_LONG_TERM_PROGRESS_DELTA = policy(
    "desire", "lifecycle._LONG_TERM_PROGRESS_DELTA", float
)  # 满足一次长期进度 +0.1
_DEDUP_SIM_THRESHOLD = policy(
    "desire", "lifecycle._DEDUP_SIM_THRESHOLD", float
)  # 欲望语义重复判定阈值（embedding 余弦）
_REST_PRESSURE_DELTA = policy(
    "desire", "lifecycle._REST_PRESSURE_DELTA", float
)  # 疲惫（精力 < 阈值）→ 休息欲 +0.1/周期
_CREATION_ACTIVITY_PRESSURE_DELTA = policy(
    "desire", "lifecycle._CREATION_ACTIVITY_PRESSURE_DELTA", float
)  # 读书/自由探索结束 → 创造欲 +0.15
_GOAL_ACTION_BY_DESIRE = policy(
    "desire", "lifecycle._GOAL_ACTION_BY_DESIRE", dict[DesireType, GoalAction]
)

_DESIRE_SYSTEM = policy("desire", "lifecycle._DESIRE_SYSTEM", str)


def _build_desire_prompt(
    type_: DesireType,
    seed: str | None,
    history: list[dict[str, Any]] | None = None,
    *,
    parent: LongTermDesire | None = None,
    canon: str = "",
    memories: list[str] | None = None,
    initiative_evidence: str | None = None,
    creation_context: dict[str, list[dict[str, str]]] | None = None,
) -> str:
    prompt = policy(
        "desire", "lifecycle.templates.build_desire_prompt_text", str
    ).format(
        p0=type_.value,
        p1=seed
        or policy("desire", "lifecycle.copy._build_desire_prompt_extra_text", str),
    )
    if type_ is DesireType.EXPLORATION:
        prompt += policy(
            "desire", "lifecycle.parameters.build_desire_prompt_value_text", str
        ) + json.dumps({
            "long_term_interest": parent.description if parent is not None else None,
            "character_reference": canon,
            "related_memories": memories or [],
            "related_research": history or [],
        }, ensure_ascii=False)
    if type_ is DesireType.CREATION:
        prompt += policy("desire", "lifecycle.parameters.creation_instruction", str)
        if creation_context is not None:
            prompt += policy(
                "desire", "lifecycle.templates.creation_context", str
            ).format(p0=json.dumps(creation_context, ensure_ascii=False))
    if type_ is DesireType.INTERACTION:
        prompt += policy("desire", "lifecycle.parameters.interaction_instruction", str)
        if initiative_evidence is not None:
            prompt += policy(
                "desire", "lifecycle.templates.initiative_evidence", str
            ).format(p0=initiative_evidence)
    return prompt


def _parse_desire(
    raw: str, type_: DesireType, topic: str | None
) -> tuple[str, Goal]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(
            policy("desire", "lifecycle.templates.parse_desire_text", str).format(
                p0=type(data).__name__
            )
        )
    parsed = cast(dict[str, Any], data)
    description = parsed.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError(policy("desire", "lifecycle.copy.parse_desire_text", str))
    count = parsed.get("count")
    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
        raise ValueError(policy("desire", "lifecycle.copy.parse_desire_text_2", str))
    condition = None
    if type_ is DesireType.INTERACTION:
        condition = parsed.get("completion_condition")
        if not isinstance(condition, str) or not condition.strip():
            raise ValueError(
                policy("desire", "lifecycle.copy.parse_completion_condition", str)
            )
        condition = condition.strip()
    if type_ is not DesireType.EXPLORATION:
        count = policy("desire", "lifecycle.parameters.single_goal_count", int)
    goal = Goal(
        _GOAL_ACTION_BY_DESIRE[type_], count,
        topic if type_ is not DesireType.REST else None, condition,
    )
    return description.strip(), goal


ListMemories = Callable[[], Awaitable[list[Memory]]]
ListExplorations = Callable[[], Awaitable[list[dict[str, Any]]]]
CreationContext = Callable[[], Awaitable[dict[str, list[dict[str, str]]]]]


def _subtopic_freshness(subtopic: str, memories: list[Memory]) -> float | None:
    """子主题最新新鲜度：命中摘要/正文的最新记忆 freshness；无命中为 None。纯函数。"""
    if not subtopic.strip():
        return None  # 空串是 substring 通配符，不做匹配
    hits = [
        m.freshness for m in memories if subtopic in m.summary or subtopic in m.content
    ]
    return max(hits) if hits else None


def _pick_topic_seed(
    subtopics: list[str],
    memories: list[Memory],
    history: list[dict[str, Any]] | None = None,
) -> str | None:
    """按「没做过 / 新鲜度最低」取种子：没做过最优先，都做过取新鲜度最低者。纯函数。"""
    if not subtopics:
        return None

    def rank(topic: str) -> tuple[float, int, float]:
        freshness = _subtopic_freshness(topic, memories)
        hits = [item for item in history or [] if item.get("seed_topic") == topic]
        return (
            freshness if freshness is not None else -1.0,
            len(hits),
            max((float(item["started_at"]) for item in hits), default=0),
        )

    return min(subtopics, key=rank)


def _pick_parent_long_term(
    type_: DesireType,
    long_term: list[LongTermDesire],
) -> LongTermDesire | None:
    """Pick the strongest positive matching parent with deterministic FIFO ties."""
    matching = [
        desire for desire in long_term if desire.type is type_ and desire.strength > 0.0
    ]
    return min(
        matching,
        key=lambda desire: (-desire.strength, desire.created_at, desire.id),
        default=None,
    )


class DesireLifecycle:
    """欲望全周期编排：观察加压、达峰生成、满足/淘汰回写。

    值机制纯函数在 value.py（10）；三表 CRUD 在 DesireStore；本类只编排。
    """

    def __init__(
        self,
        store: DesireStore,
        bus: EventBus,
        llm: LlmClient,
        evaluator: Evaluator,
        config: DesireConfig,
        list_memories: ListMemories,
        embed: EmbedFn | None = None,
        list_explorations: ListExplorations | None = None,
        *,
        canon: str = "",
        creation_context: CreationContext | None = None,
    ) -> None:
        self._store = store
        self._bus = bus
        self._llm = llm
        self._evaluator = evaluator
        self._config = config
        self._list_memories = list_memories
        self._embed = embed
        self._list_explorations = list_explorations
        self._canon = canon
        self._creation_context = creation_context
        self._logger = logging.getLogger(__name__)
        self._eval_lock = asyncio.Lock()

    async def acknowledge_observation(
        self, event: Event, consumer_id: str | None = None
    ) -> None:
        """Acknowledge legacy observation deliveries without changing desire."""
        if consumer_id is not None:
            async with self._store.db.transaction():
                await self._bus.try_mark_effect_in_transaction(event.id, consumer_id)

    async def _pressure(self, type_: DesireType, delta: float) -> None:
        """某类型欲望压力值 +delta（desire_value 缺省初始化后加压）。"""
        await self._store.apply_value_delta(type_, delta, time.time())

    async def pressure_creation(self, delta: float) -> None:
        """创造欲加压（反思/活动结束触发，delta 由调用方决定）。"""
        await self._pressure(DesireType.CREATION, delta)

    async def satisfy_from_activity_end(
        self, event: Event, consumer_id: str | None = None
    ) -> None:
        """ACTIVITY_END → 解析满足信号（desire_id + goal_met），调 satisfy；
        读书/自由探索结束额外加压创造欲（创作结束不压，避免自循环）。"""
        if consumer_id is None:
            await self._satisfy_from_activity_end(event)
            return
        async with self._store.db.transaction():
            applied = await self._bus.try_mark_effect_in_transaction(
                event.id, consumer_id
            )
            if not applied:
                return
            await self._satisfy_from_activity_end(event, in_transaction=True)

    async def _satisfy_from_activity_end(
        self, event: Event, *, in_transaction: bool = False
    ) -> None:
        desire_id = event.content.get("desire_id")
        goal_met = event.content.get("goal_met")
        if isinstance(desire_id, str) and isinstance(goal_met, bool):
            if event.content.get("stop_desire") is True:
                await self.finish_attempt(desire_id, in_transaction=in_transaction)
            else:
                await self.satisfy(desire_id, goal_met, in_transaction=in_transaction)
        activity_type = event.content.get("type")
        if activity_type == ActivityType.READING.value or (
            activity_type == ActivityType.FREE_EXPLORATION.value
            and event.content.get("stop_desire") is not True
        ):
            await self._pressure(DesireType.CREATION, _CREATION_ACTIVITY_PRESSURE_DELTA)

    async def run_eval(
        self,
        energy: float = policy("desire", "lifecycle.parameters.run_eval_energy", float),
        *,
        event_id: str | None = None,
        initiative_ref: str | None = None,
        initiative_evidence: str | None = None,
    ) -> list[ShortTermDesire]:
        """DESIRE_EVAL：衰减 → 长期加压 → 疲惫加压 → 达峰判定 → 只生成最迫切的 1 个。"""
        async with self._eval_lock:
            now = time.time()
            async with self._store.db.transaction():
                apply_periodic = (
                    event_id is None
                    or await self._store.try_mark_eval_applied(event_id, now)
                )
                long_term = await self._store.list_long_term()
                values: dict[DesireType, DesireValue] = {
                    v.type: v for v in await self._store.list_values()
                }
                for t in DesireType:
                    if t not in values:
                        values[t] = default_value(t)
                        values[t].updated_at = now
                    dv = values[t]
                    if apply_periodic:
                        elapsed_days = max(0.0, now - dv.updated_at) / SECONDS_PER_DAY
                        dv.value = decay_value(
                            dv.value, elapsed_days, self._config.value_decay
                        )
                        dv.suppression_threshold = recover_suppression(
                            dv.suppression_threshold, now - dv.updated_at
                        )
                        dv.updated_at = now
                        await self._store.upsert_value(dv)
                if apply_periodic and energy < ENERGY_REST_THRESHOLD:
                    values[DesireType.REST].value = apply_pressure(
                        values[DesireType.REST].value, _REST_PRESSURE_DELTA
                    )
                    await self._store.upsert_value(values[DesireType.REST])
                if apply_periodic:
                    for lt in long_term:
                        if lt.strength <= 0.0:
                            continue
                        values[lt.type].value = apply_pressure(
                            values[lt.type].value,
                            _LONG_TERM_PRESSURE_DELTA * lt.strength,
                        )
                        await self._store.upsert_value(values[lt.type])
                    for d in await self._store.list_suppressed():
                        dv = values[d.type]
                        if is_expressible(dv.value, dv.suppression_threshold):
                            d.status = DesireStatus.PENDING
                            await self._store.update_desire(d)

            attempts = {
                t: await self._store.get_generation_attempt(t) for t in DesireType
            }
            baseline = self._config.peak_threshold
            interaction_peak = (
                max(0.0, baseline - policy("initiative", "topic.peak_reduction", float))
                if initiative_ref is not None
                else baseline
            )
            expressible = [
                values[t]
                for t in DesireType
                if at_peak(
                    values[t].value,
                    interaction_peak if t is DesireType.INTERACTION else baseline,
                )
                and is_expressible(values[t].value, values[t].suppression_threshold)
            ]
            pending_types = [t for t in DesireType if attempts[t] is not None]
            if pending_types:
                target = values[pending_types[0]]
            elif expressible:
                target = max(expressible, key=lambda dv: dv.value)
            else:
                return []

            pending_attempt = attempts[target.type]
            history = (
                await self._list_explorations()
                if target.type is DesireType.EXPLORATION
                and self._list_explorations is not None
                else []
            )
            if pending_attempt is not None:
                (
                    desire_id,
                    created_at,
                    peak_value,
                    seed,
                    parent_long_term_id,
                    raw_content,
                    initiative_ref,
                ) = pending_attempt
                try:
                    description, goal = _parse_desire(raw_content, target.type, seed)
                except ValueError:
                    await self._store.delete_generation_attempt(desire_id)
                    self._logger.exception(
                        policy("desire", "lifecycle.copy.run_eval_text_4", str),
                        target.type.value,
                        desire_id,
                    )
                    return []
            else:
                peak_value = target.value
                if target.type is not DesireType.INTERACTION:
                    initiative_ref = None
                parent = _pick_parent_long_term(target.type, long_term)
                parent_long_term_id = parent.id if parent is not None else None
                subtopics = (
                    [topic for topic in parent.subtopics if topic.strip()]
                    if parent is not None
                    else []
                )
                memories = (
                    await self._list_memories()
                    if subtopics or target.type is DesireType.EXPLORATION else []
                )
                seed = (
                    _pick_topic_seed(subtopics, memories, history)
                    if subtopics
                    else parent.name.strip()
                    if parent is not None
                    else None
                )
                desire_id = str(uuid4())
                related_history = await self._related_history(seed, history)
                related_memories = []
                if target.type is DesireType.EXPLORATION and seed:
                    limit = policy(
                        "desire", "lifecycle.parameters.topic_memory_limit", int
                    )
                    chars = policy(
                        "desire", "lifecycle.parameters.topic_memory_chars", int
                    )
                    related_memories = [
                        m.content[:chars] for m in memories
                        if seed in m.summary or seed in m.content
                    ][:limit]
                creation_context = (
                    await self._creation_context()
                    if target.type is DesireType.CREATION
                    and self._creation_context is not None
                    else None
                )
                output = await self._llm.complete(
                    [
                        {"role": "system", "content": _DESIRE_SYSTEM},
                        {
                            "role": "user",
                            "content": _build_desire_prompt(
                                target.type, seed, related_history, parent=parent,
                                canon=self._canon, memories=related_memories,
                                initiative_evidence=initiative_evidence,
                                creation_context=creation_context,
                            ),
                        },
                    ],
                    module="desire",
                    output_type="desire",
                    correlation_id=desire_id,
                    json_mode=True,
                )
                await self._evaluator.evaluate(output)
                try:
                    description, goal = _parse_desire(output.content, target.type, seed)
                except ValueError:
                    self._logger.exception(
                        policy("desire", "lifecycle.copy.run_eval_text_5", str),
                        target.type.value,
                        desire_id,
                    )
                    return []
                await self._store.insert_generation_attempt(
                    desire_id,
                    target.type,
                    now,
                    peak_value,
                    seed,
                    parent_long_term_id,
                    output.content,
                    initiative_ref,
                )
                created_at = now

        # Exploration compares concrete questions; a broad seed is not a duplicate.
        new_topic = goal.topic
        pending_with_drive = [
            desire
            for desire in await self._store.list_pending()
            if desire.strength > 0.0
        ]
        historical_questions: list[str] = []
        if target.type is DesireType.EXPLORATION:
            desires = await self._store.list_short_term()
            expired = {d.id for d in desires if d.status is DesireStatus.EXPIRED}
            pending_with_drive = [
                d
                for d in desires
                if d.type is DesireType.EXPLORATION
                and d.status
                in {
                    DesireStatus.PENDING,
                    DesireStatus.ACTIVE,
                    DesireStatus.SUPPRESSED,
                }
                and d.strength > 0
            ]
            historical_questions = [
                str(item["question"])
                for item in history
                if (
                    (
                        item["status"] == "completed"
                        and item.get("desire_id") not in expired
                    )
                    or item.get("outcome") in {"pruned", "exhausted"}
                    or item.get("waiting_question")
                )
                and item.get("question")
            ]
        if new_topic is not None and target.type is not DesireType.EXPLORATION:
            for d in pending_with_drive:
                if d.goal is not None and d.goal.topic == new_topic:
                    self._logger.info(
                        policy("desire", "lifecycle.copy.run_eval_text_2", str),
                        target.type.value,
                    )
                    async with self._store.db.transaction():
                        await self._store.reset_value_if_unchanged(
                            target.type, target.updated_at, now
                        )
                        await self._store.delete_generation_attempt(desire_id)
                    return []
        questions = [d.description for d in pending_with_drive] + historical_questions
        duplicate = description.strip() in {q.strip() for q in questions}
        if self._embed is not None and not duplicate:
            try:
                vec = await self._embed(description)
                for question in questions:
                    other = await self._embed(question)
                    if cosine(vec, other) >= _DEDUP_SIM_THRESHOLD:
                        duplicate = True
                        break
            except Exception:
                self._logger.exception(
                    policy("desire", "lifecycle.copy.run_eval_text_3", str)
                )
        if duplicate:
            self._logger.info(
                policy("desire", "lifecycle.copy.run_eval_text", str), target.type.value
            )
            async with self._store.db.transaction():
                await self._store.reset_value_if_unchanged(
                    target.type, target.updated_at, now
                )
                await self._store.delete_generation_attempt(desire_id)
            return []

        # 8. 入队
        desire = ShortTermDesire(
            id=desire_id,
            created_at=created_at,
            type=target.type,
            strength=peak_value,
            description=description,
            goal=goal,
            retry_count=0,
            status=DesireStatus.PENDING,
            parent_long_term_id=parent_long_term_id,
            initiative_ref=initiative_ref,
        )

        event = internal_event(
            EventType.DESIRE_GENERATED, {"desire_id": desire.id}, desire.id
        )
        expression_weights = {
            value.type: value.expression_weight for value in values.values()
        }
        async with self._store.db.transaction():
            await self._store.reset_value_if_unchanged(
                target.type, target.updated_at, now
            )
            await self._store.add_desire(desire)
            removed = await self._store.trim_pending(
                self._config.short_term_capacity, expression_weights
            )
            await self._store.delete_generation_attempt(desire.id)
            if desire.id not in removed:
                await self._bus.append_in_transaction(event)
        if desire.id in removed:
            return []
        await self._bus.announce_committed(event)
        return [desire]

    async def _related_history(
        self,
        seed: str | None,
        history: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Sample relevant outcomes without limiting the history dedup examines."""
        scored: list[tuple[float, dict[str, Any]]] = []
        vector = await self._embed(seed) if self._embed and seed and history else None
        for item in history:
            score = 1.0 if item.get("seed_topic") == seed else 0.0
            if vector is not None and self._embed is not None:
                score += cosine(vector, await self._embed(str(item["question"])))
            if score > policy(
                "desire", "lifecycle.parameters.related_history_value_factor", float
            ):
                scored.append((score, item))
        scored.sort(
            key=lambda pair: (
                bool(pair[1].get("waiting_question") or pair[1].get("user_answer")),
                pair[0],
            ),
            reverse=True,
        )
        return [
            item
            for _score, item in scored[
                : policy(
                    "desire",
                    "lifecycle.parameters.related_history_result_chars_or_items",
                    int,
                )
            ]
        ]

    async def satisfy(
        self, desire_id: str, goal_met: bool, *, in_transaction: bool = False
    ) -> None:
        """达成/未达成回写。goal 非 None 时按 count 累计 goal_progress，达标才满足；
        goal None 沿用单次满足。终态（SATISFIED/EXPIRED）幂等：重复投递 no-op。"""
        if in_transaction:
            await self._satisfy_request(desire_id, goal_met, in_transaction=True)
            return
        async with self._store.db.transaction():
            event = await self._satisfy_request(
                desire_id, goal_met, in_transaction=True
            )
        if event is not None:
            await self._bus.announce_committed(event)

    async def await_late_reply_in_transaction(self, desire_id: str) -> None:
        """End active waiting without applying failure feedback."""
        desire = await self._store.get_desire(desire_id)
        if (
            desire is not None
            and desire.type is DesireType.INTERACTION
            and desire.status is DesireStatus.ACTIVE
        ):
            desire.status = DesireStatus.AWAITING_REPLY
            await self._store.update_desire(desire)

    async def satisfy_in_transaction(
        self, desire_id: str, goal_met: bool, *, late_reply: bool = False
    ) -> Event | None:
        """Settle inside the caller's transaction and return the stored event."""
        return await self._satisfy_request(
            desire_id, goal_met, in_transaction=True, late_reply=late_reply
        )

    async def _satisfy_request(
        self, desire_id: str, goal_met: bool, *, in_transaction: bool,
        late_reply: bool = False,
    ) -> "Event | None":
        desire = await self._store.get_desire(desire_id)
        if desire is None or desire.status is DesireStatus.SATISFIED:
            return None
        if desire.status in (DesireStatus.EXPIRED, DesireStatus.AWAITING_REPLY) and (
            not late_reply or not goal_met or desire.type is not DesireType.INTERACTION
        ):
            return None
        if desire.status is DesireStatus.ACTIVE:
            desire.status = DesireStatus.PENDING
        if goal_met and desire.goal is not None:
            if desire.type in (DesireType.CREATION, DesireType.INTERACTION):
                desire.goal.count = policy(
                    "desire", "lifecycle.parameters.single_goal_count", int
                )
                desire.goal_progress = desire.goal.count
            else:
                desire.goal_progress += 1
            if desire.goal_progress < desire.goal.count:
                await self._store.update_desire(desire)
                return None
            return await self._satisfy(desire, in_transaction=in_transaction)
        if goal_met:
            return await self._satisfy(desire, in_transaction=in_transaction)
        desire.retry_count += 1
        if desire.retry_count > self._config.retry_limit:
            return await self._expire(desire, in_transaction=in_transaction)
        await self._store.update_desire(desire)
        return None

    async def finish_attempt(
        self, desire_id: str, *, in_transaction: bool = False
    ) -> None:
        """Finish a terminal activity failure and preserve the terminal event."""
        if in_transaction:
            await self._finish_attempt(desire_id)
            return
        async with self._store.db.transaction():
            event = await self._finish_attempt(desire_id)
        if event is not None:
            await self._bus.announce_committed(event)

    async def _finish_attempt(self, desire_id: str) -> Event | None:
        desire = await self._store.get_desire(desire_id)
        if desire is None or desire.status in (
            DesireStatus.SATISFIED, DesireStatus.EXPIRED
        ):
            return None
        desire.retry_count += 1
        return await self._expire(desire, in_transaction=True)

    async def expire(self, desire_id: str) -> None:
        """淘汰：出队 + 值回增 + 抑制阈值上浮。终态幂等：重复投递 no-op。"""
        async with self._store.db.transaction():
            event = await self._expire_request(desire_id)
        if event is not None:
            await self._bus.announce_committed(event)

    async def expire_in_transaction(self, desire_id: str) -> Event | None:
        """Expire inside the caller's transaction and return the stored event."""
        return await self._expire_request(desire_id)

    async def _expire_request(self, desire_id: str) -> "Event | None":
        desire = await self._store.get_desire(desire_id)
        if desire is None or desire.status in (
            DesireStatus.SATISFIED,
            DesireStatus.EXPIRED,
        ):
            return None
        return await self._expire(desire, in_transaction=True)

    async def mark_active(self, desire_id: str) -> None:
        """PENDING → ACTIVE：活动开始消费。仅 PENDING 可转，其余幂等 no-op。"""
        await self._store.claim_for_activity(desire_id)

    async def resume_for_activity(
        self, desire_id: str, *, already_claimed: bool = False
    ) -> bool:
        """Reactivate a desire whose resumable activity was interrupted."""
        if already_claimed:
            desire = await self._store.get_desire(desire_id)
            if desire is not None and desire.status is DesireStatus.ACTIVE:
                return True
        if self._store.db.in_transaction:
            cursor = await self._store.db.conn.execute(
                "UPDATE short_term_desire SET status = ? WHERE id = ? AND status = ?",
                (
                    DesireStatus.ACTIVE.value,
                    desire_id,
                    DesireStatus.SUPPRESSED.value,
                ),
            )
            return cursor.rowcount == 1
        async with self._store.db.transaction():
            cursor = await self._store.db.conn.execute(
                "UPDATE short_term_desire SET status = ? WHERE id = ? AND status = ?",
                (
                    DesireStatus.ACTIVE.value,
                    desire_id,
                    DesireStatus.SUPPRESSED.value,
                ),
            )
        return cursor.rowcount == 1

    async def claim_for_activity(
        self, desire_id: str, *, in_transaction: bool = False
    ) -> bool:
        """Claim a PENDING desire exactly once for an activity."""
        return await self._store.claim_for_activity(desire_id)

    async def claim_for_interaction(self, desire_id: str) -> bool:
        """Claim a PENDING desire exactly once for proactive interaction."""
        return await self._store.claim_for_activity(desire_id)

    async def release_interaction_claim(self, desire_id: str) -> bool:
        """Return an initiative claim to PENDING without touching pressure."""
        if self._store.db.in_transaction:
            cursor = await self._store.db.conn.execute(
                "UPDATE short_term_desire SET status = ? WHERE id = ? AND status = ?",
                (
                    DesireStatus.PENDING.value,
                    desire_id,
                    DesireStatus.ACTIVE.value,
                ),
            )
            return cursor.rowcount == 1
        async with self._store.db.transaction():
            cursor = await self._store.db.conn.execute(
                "UPDATE short_term_desire SET status = ? WHERE id = ? AND status = ?",
                (
                    DesireStatus.PENDING.value,
                    desire_id,
                    DesireStatus.ACTIVE.value,
                ),
            )
        return cursor.rowcount == 1

    async def mark_suppressed(self, desire_id: str) -> None:
        """ACTIVE → SUPPRESSED：活动中断/异常停车，不立即重试。仅 ACTIVE 可转。"""
        if self._store.db.in_transaction:
            await self._store.db.conn.execute(
                "UPDATE short_term_desire SET status = ? WHERE id = ? AND status = ?",
                (
                    DesireStatus.SUPPRESSED.value,
                    desire_id,
                    DesireStatus.ACTIVE.value,
                ),
            )
            return
        async with self._store.db.transaction():
            await self._store.db.conn.execute(
                "UPDATE short_term_desire SET status = ? WHERE id = ? AND status = ?",
                (
                    DesireStatus.SUPPRESSED.value,
                    desire_id,
                    DesireStatus.ACTIVE.value,
                ),
            )

    async def release_active(self, desire_id: str) -> None:
        """ACTIVE → PENDING：活动有进展但本次不结算满足/失败。"""
        if self._store.db.in_transaction:
            await self._store.db.conn.execute(
                "UPDATE short_term_desire SET status = ? WHERE id = ? AND status = ?",
                (
                    DesireStatus.PENDING.value,
                    desire_id,
                    DesireStatus.ACTIVE.value,
                ),
            )
            return
        async with self._store.db.transaction():
            await self._store.db.conn.execute(
                "UPDATE short_term_desire SET status = ? WHERE id = ? AND status = ?",
                (
                    DesireStatus.PENDING.value,
                    desire_id,
                    DesireStatus.ACTIVE.value,
                ),
            )

    async def _satisfy(
        self, desire: ShortTermDesire, *, in_transaction: bool = False
    ) -> Event:
        desire.status = DesireStatus.SATISFIED
        await self._store.update_desire(desire)
        await self._reinforce(desire)
        event = internal_event(
            EventType.DESIRE_SATISFIED,
            {"desire_id": desire.id},
            desire.id,
        )
        await self._bus.append_in_transaction(event)
        return event

    async def _expire(
        self, desire: ShortTermDesire, *, in_transaction: bool = False
    ) -> Event:
        desire.status = DesireStatus.EXPIRED
        await self._store.update_desire(desire)
        await self._suppress(desire.type)
        event = internal_event(
            EventType.DESIRE_EXPIRED,
            {"desire_id": desire.id},
            desire.id,
        )
        await self._bus.append_in_transaction(event)
        return event

    async def _reinforce(self, desire: ShortTermDesire) -> None:
        """Reinforce expression and settle the explicitly recorded parent."""
        dv = await self._store.get_value(desire.type)
        priority = action_priority(
            desire.strength,
            dv.expression_weight if dv is not None else 0.0,
        )
        if dv is not None:
            dv.expression_weight = reinforce_weight(dv.expression_weight)
            await self._store.upsert_value(dv)
        if desire.parent_long_term_id is None:
            return
        for parent in await self._store.list_long_term():
            if parent.id != desire.parent_long_term_id:
                continue
            parent.progress = min(1.0, parent.progress + _LONG_TERM_PROGRESS_DELTA)
            parent.strength = max(0.0, parent.strength - priority)
            await self._store.update_long_term(parent)
            return

    async def _suppress(self, type_: DesireType) -> None:
        """失败/淘汰后：值回增（压力回灌）+ 抑制阈值上浮（习得性抑制）。"""
        dv = await self._store.get_value(type_)
        if dv is None:
            return
        dv.value = apply_pressure(dv.value, REFUND_DELTA)
        now = time.time()
        dv.suppression_threshold = raise_suppression(
            recover_suppression(dv.suppression_threshold, now - dv.updated_at)
        )
        dv.updated_at = now
        await self._store.upsert_value(dv)
