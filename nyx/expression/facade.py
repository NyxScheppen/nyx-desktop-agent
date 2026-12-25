# pyright: reportPrivateUsage=false, reportUnknownMemberType=false
# _MUTTER_RATE 跨模块私有 import（spec 明确）；ainvoke 返回部分未知（langgraph）
"""ExpressionFacade：回复流程 + 碎碎念 + 搭话。

事件统一 publish，LLM 产出统一 evaluate。
"""

import asyncio
import json
import logging
import random
import re
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext
from dataclasses import asdict
from typing import Any, Literal, cast
from uuid import uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver

from nyx.activity.facade import ActivityFacade
from nyx.behavior.context import behavior_context
from nyx.behavior.store import SkillStore, skill_snapshot
from nyx.config import ExpressionConfig
from nyx.desire.facade import DesireFacade
from nyx.enums import (
    ContextMode,
    DesireStatus,
    EventType,
    InteractionKind,
    InteractionStatus,
    MemoryKind,
    Source,
)
from nyx.eval.evaluator import Evaluator
from nyx.events.bus import EventBus
from nyx.events.event import internal_text_event
from nyx.expression.branches import (
    BranchEvidence,
    BranchInput,
    BranchTurn,
    project_branch_facts,
)
from nyx.expression.classifier import (
    classify_user_intent,
    derive_request_text,
    has_calendar_intent,
    has_explicit_tool_intent,
    is_question,
    should_load_discussion,
)
from nyx.expression.mutter import (
    _LLM_MUTTER_RATE,
    _MUTTER_RATE,
    MutterCategory,
    activity_subject,
    clean_fragment,
    pick_mutter_category,
    pick_mutter_template,
)
from nyx.expression.photos import ChatPhotos
from nyx.expression.pipeline import ReplyDeps, ReplyState, build_reply_graph
from nyx.expression.prompt import (
    MUTTER_WANDER_TASK,
    activity_summary,
    build_initiate_chat_prompt,
    build_initiative_record,
    build_system_prompt,
    build_temporal_block,
    format_prompt_time,
)
from nyx.expression.store import ExpressionInteractionStore, InitiativeRecord
from nyx.initiative import (
    Initiative,
    ScheduledInteraction,
    Topic,
    local_time,
    scheduled_topic,
)
from nyx.inner_life.facade import InnerLifeFacade
from nyx.llm.client import InitiationSkipped, LlmClient
from nyx.llm.validation import validated
from nyx.memory.facade import MemoryFacade
from nyx.memory.retrieval import EmbedFn, cosine
from nyx.planning import PLAN_NUDGE_ORIGIN, PlanNudge
from nyx.policy import PolicyError, policy
from nyx.research.service import ResearchService
from nyx.tools.registry import ToolRegistry
from nyx.types import (
    Activity,
    ActivityContext,
    CurrentState,
    Event,
    ExpressionHistory,
    InteractionAttempt,
    LlmMessage,
    LLMOutput,
    Message,
    ReplyAnnotation,
    ShortTermDesire,
    Skill,
)

_LOGGER = logging.getLogger(__name__)
_INITIAL_REPLY_DECISION_TIMEOUT_SECONDS = policy(
    "expression", "reply_disposition.initial_timeout_seconds", float,
)
if _INITIAL_REPLY_DECISION_TIMEOUT_SECONDS <= 0:
    raise PolicyError("expression.reply_disposition.initial_timeout_seconds")
ReplyDecision = Literal["reply", "recorded", "deferred"]
_RESTORABLE_HISTORY_EVENTS = (
    EventType.USER_MESSAGE,
    EventType.SPEAK,
    EventType.ASK,
    EventType.REPLY_DISPOSITION,
    EventType.INITIATE_CHAT,
    EventType.READING_QUESTION,
    EventType.READING_ASSOCIATION,
)


class ExpressionFacade:
    """表达：回复 / 搭话 / 碎碎念。依赖经构造注入，会话历史内存维护。"""

    def __init__(
        self,
        bus: EventBus,
        llm: LlmClient,
        evaluator: Evaluator,
        memory: MemoryFacade,
        activity: ActivityFacade,
        desire: DesireFacade,
        inner_life: InnerLifeFacade,
        canon: str,
        ask_guidance: str,
        config: ExpressionConfig,
        tools: ToolRegistry,
        interaction_store: ExpressionInteractionStore | None = None,
        knowledge_boundary: str | None = None,
        observation_reader: Callable[[], Awaitable[Mapping[str, object]]] | None = None,
        claim_return: Callable[[], dict[str, float] | None] | None = None,
        finish_return: Callable[[dict[str, float] | None], None] | None = None,
        release_return: Callable[[dict[str, float] | None], None] | None = None,
        reading_context_reader: (Callable[[str, str], Awaitable[str]] | None) = None,
        skills: Mapping[str, Skill] | None = None,
        skill_store: SkillStore | None = None,
        checkpointer: BaseCheckpointSaver[str] | None = None,
        initiative_embed: EmbedFn | None = None,
        initiative: Initiative | None = None,
        book_title: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> None:
        self._bus = bus
        self._llm = llm
        self._evaluator = evaluator
        self._memory = memory
        self._tools = tools
        self._activity = activity
        self._desire = desire
        self._inner_life = inner_life
        self._canon = canon
        self._ask_guidance = ask_guidance
        self._config = config
        self._interaction_store = interaction_store
        self._initiative = initiative
        self._initiative_embed = initiative_embed
        self._initiative_vectors: OrderedDict[str, list[float]] = OrderedDict()
        self._knowledge_boundary = knowledge_boundary
        self._observation_reader = observation_reader
        self._claim_return = claim_return
        self._finish_return = finish_return
        self._release_return = release_return
        self._reading_context_reader = reading_context_reader
        self._skills = skills or {}
        self._skill_store = skill_store
        self._checkpointer = checkpointer or InMemorySaver()
        self._history: deque[Message] = deque(maxlen=config.max_context_len)
        self.user_reply_lock = asyncio.Lock()
        self._deferred_cursor = 0
        self._history_restored = False
        self._last_slow_at = 0.0
        # 待用户回应状态：问句（wait_user）与搭话（被忽略回灌）各一组。
        self._waiting_user = False
        self._ask_text = ""
        self._ask_at = 0.0
        self._ask_cid: str | None = None
        # 近期说过的碎碎念（去重：同一句不连发）
        self._mutter_seen: deque[str] = deque(
            maxlen=policy("expression", "facade.parameters.init___maxlen", int)
        )
        # 图拓扑恒定（仅 history 跨 reply 变化），建一次复用（对齐 Exploration）
        self._graph = build_reply_graph(
            ReplyDeps(
                llm=self._llm,
                evaluator=self._evaluator,
                memory=self._memory,
                inner_life=self._inner_life,
                canon=self._canon,
                ask_guidance=self._ask_guidance,
                config=self._config,
                history=self._history,
                tools=tools,
                knowledge_boundary=knowledge_boundary,
                collect_reply_inputs=self._collect_reply_inputs,
                finalize_user_reply=self._finalize_user_reply,
                archive_user_reply=self._archive_user_reply,
                has_pending_reply_inputs=self._has_pending_reply_inputs,
                previous_calendar_page=self._previous_calendar_page,
                photos=ChatPhotos(interaction_store.db)
                if interaction_store is not None else None,
                checkpointer=self._checkpointer,
                book_title=book_title,
            )
        )

    async def _execution_skill(
        self, correlation_id: str, message: str, discussion: bool | None,
    ) -> Skill | None:
        name = "discussion" if discussion is True or (
            discussion is None and should_load_discussion(message)
        ) else "conversation"
        if self._skill_store is not None:
            state = await self._inner_life.get_state()
            return await self._skill_store.for_execution(
                correlation_id, name, message,
                {"canon": self._canon, "inner_document": asdict(state.inner_document)},
            )
        return self._skills.get(name)

    async def _pending_reply_inputs(
        self,
        inputs: list[Event],
        answered_attempt_id: str | None,
    ) -> tuple[list[Event], bool]:
        root = inputs[0]
        size = sum(len(item.content["message"]) for item in inputs)
        if (
            root.content.get("annotation") is not None
            or len(inputs)
            >= policy(
                "expression", "facade.parameters.pending_reply_inputs_value_limit", int
            )
            or size
            >= policy(
                "expression", "facade.parameters.pending_reply_inputs_size_limit", int
            )
        ):
            return [], True
        pending = await self._bus.list_pending_after(
            "expression.user_message",
            inputs[-1].id,
            limit=policy("expression", "input.max_events", int) + 1 - len(inputs),
        )
        accepted: list[Event] = []
        for event in pending:
            text = event.content.get("message")
            if event.type is not EventType.USER_MESSAGE or not isinstance(text, str):
                raise ValueError(
                    policy("expression", "facade.copy.pending_reply_inputs_text", str)
                )
            if (
                event.content.get("annotation") is not None
                or event.content.get("discussion") != root.content.get("discussion")
                or (
                    event.content.get("reply_to") is not None
                    and event.content["reply_to"] != answered_attempt_id
                    and (
                        answered_attempt_id is None
                        or event.content["reply_to"] != root.content.get("reply_to")
                    )
                )
                or len(inputs) + len(accepted)
                >= policy(
                    "expression",
                    "facade.parameters.pending_reply_inputs_value_limit_2",
                    int,
                )
                or size + len(text)
                > policy(
                    "expression",
                    "facade.parameters.pending_reply_inputs_value_limit_3",
                    int,
                )
            ):
                return accepted, True
            accepted.append(event)
            size += len(text)
        return accepted, len(inputs) + len(accepted) >= policy(
            "expression", "facade.parameters.pending_reply_inputs_result_limit", int
        ) or size >= policy(
            "expression", "facade.parameters.pending_reply_inputs_size_limit_2", int
        )

    async def _has_pending_reply_inputs(
        self,
        input_event_ids: list[str],
        answered_attempt_id: str | None,
    ) -> bool:
        if not input_event_ids:
            return False
        inputs: list[Event] = []
        for identity in input_event_ids:
            event = await self._bus.get_event(identity)
            if event is None or event.type is not EventType.USER_MESSAGE:
                raise ValueError(
                    policy(
                        "expression", "facade.copy.has_pending_reply_inputs_text", str
                    )
                )
            inputs.append(event)
        accepted, _ = await self._pending_reply_inputs(inputs, answered_attempt_id)
        return bool(accepted)

    async def _collect_reply_inputs(self, state: ReplyState) -> dict[str, Any]:
        inputs = state["input_events"]
        updates: dict[str, Any] = {"needs_refresh": False}
        if state["input_mode"] == "durable" and not state["input_closed"]:
            answered = state["answered_attempt"]
            accepted, closed = await self._pending_reply_inputs(
                inputs,
                answered.id if answered else None,
            )
            updates["input_closed"] = closed
            if accepted:
                inputs = [*inputs, *accepted]
                revision = state["input_revision"] + 1
                updates.update(
                    input_events=inputs,
                    input_revision=revision,
                    think=[],
                    speak=state["speak"] if state["fallback"] else [],
                    ask=None,
                    round=0,
                    round_times=[],
                    needs_continuation=False,
                    draft_revision=revision if state["fallback"] else -1,
                    draft_event_ids=[e.id for e in inputs] if state["fallback"] else [],
                    next_action="answer",
                )
        texts = (
            [item.content["message"] for item in inputs]
            if inputs
            else [state["message"]]
        )
        start, message = derive_request_text(texts)
        discussion = inputs[0].content.get("discussion") if inputs else None
        # Direct calls already received their explicit mode at the reply entrance.
        skill = (
            state["skill"]
            if not inputs
            else (
                await self._execution_skill(
                    state["correlation_id"], message, discussion
                )
            )
        )
        reading = state["reading_context"]
        answered = state["answered_attempt"]
        if (
            inputs
            and answered is not None
            and (
                answered.kind is InteractionKind.READING_QUESTION
                and self._reading_context_reader is not None
            )
        ):
            reading = await self._reading_context_reader(
                answered.source_id,
                f"{answered.text}\n{message}",
            )
        return {
            **updates,
            "message": message,
            "request_start_index": start,
            "intent": classify_user_intent(message),
            "skill": skill,
            "reading_context": reading,
        }

    async def _reply_decision(
        self, event: Event, state: CurrentState, *, reconsider: bool,
    ) -> ReplyDecision:
        prompt = (
            policy("expression", "reply_disposition.reconsider_prompt", str)
            if reconsider else
            policy("expression", "reply_disposition.initial_prompt", str)
        )
        invalid_output = policy("expression", "reply_disposition.invalid_output", str)
        user = json.dumps(
            {
                "reconsider": reconsider,
                "energy": state.energy,
                "emotion": state.emotion.value,
                "activity": state.current_activity,
                "sent_at": format_prompt_time(event.timestamp),
                "now": format_prompt_time(time.time()),
                "message": event.content["message"],
                "conversation": [
                    {"role": item.role, "text": item.content}
                    for item in self._history if item.event_id != event.id
                ],
            },
            ensure_ascii=False,
        )

        async def produce(error: str | None) -> ReplyDecision:
            output = await self._llm.complete(
                [
                    {"role": "system", "content": f"{self._canon}\n\n{prompt}"},
                    {"role": "user", "content": f"{user}\n{error}" if error else user},
                ],
                module="expression",
                output_type="reply_disposition",
                correlation_id=event.id,
                json_mode=True,
                background=reconsider,
            )
            await self._evaluator.evaluate(output)
            data: object = json.loads(output.content)
            if isinstance(data, dict):
                decision = cast(dict[str, object], data).get("decision")
                if decision in ("reply", "recorded", "deferred"):
                    return decision
            raise ValueError(invalid_output)

        return await validated(produce)

    async def _commit_reply_disposition(
        self, event: Event, decision: Literal["recorded", "deferred"],
    ) -> None:
        await self._bus.publish(Event(
            id=f"{event.id}:reply-disposition:{decision}",
            timestamp=time.time(),
            source=Source.INTERNAL,
            type=EventType.REPLY_DISPOSITION,
            content={"decision": decision},
            correlation_id=event.id,
        ))

    async def _match_late_reply(self, event: Event) -> bool:
        store = self._interaction_store
        if store is None:
            return False
        if await store.owned_reply(event.id) is not None:
            return True
        candidates = await store.initiative_reply_candidates(event.timestamp)
        if not any(_wait_ended(attempt, event.timestamp) for attempt in candidates):
            return False

        recent_count = policy("expression", "initiative_history.recent_priority", int)
        limit = policy("expression", "initiative_history.related_candidates", int)
        message = event.content["message"]
        if len(candidates) > limit:
            related = await self._initiative_candidates(message, [
                InitiativeRecord(item.id, item.text, item.created_at, item.status, None)
                for item in candidates
            ])
            by_id = {item.id: item for item in candidates}
            ordered = dict.fromkeys([
                *(item.id for item in candidates[:recent_count]),
                *(record.id for record in related),
                *(item.id for item in candidates),
            ])
            candidates = [by_id[identity] for identity in list(ordered)[:limit]]
        evidence = []
        late_targets: set[str] = set()
        for attempt in candidates:
            if attempt.kind is InteractionKind.INITIATE_CHAT:
                opening, _ = await self._initiative_history(attempt)
            else:
                opening = attempt
            waiting = not _wait_ended(attempt, event.timestamp)
            if not waiting:
                late_targets.add(attempt.id)
            evidence.append({
                "id": attempt.id, "opening": opening.text,
                "opened_at": format_prompt_time(opening.created_at),
                "followup": attempt.text if opening.id != attempt.id else None,
                "waiting": waiting,
            })
        if not late_targets:
            return False

        async def produce(retry: str | None) -> str | None:
            messages = [
                LlmMessage(role="system", content=policy(
                    "expression", "initiative_history.late_reply_match", str
                )),
                LlmMessage(role="user", content=json.dumps(
                    {
                        "message": message,
                        "message_at": format_prompt_time(event.timestamp),
                        "candidates": evidence,
                    }, ensure_ascii=False
                )),
            ]
            if retry is not None:
                messages.append(LlmMessage(role="user", content=retry))
            output = await self._llm.complete(
                messages, module="expression", output_type="late_initiative_reply",
                correlation_id=event.id, json_mode=True,
            )
            await self._evaluator.evaluate(output)
            data: Any = json.loads(output.content)
            if isinstance(data, dict) and "attempt_id" in data:
                match = cast(dict[str, object], data)["attempt_id"]
                if match is None or isinstance(match, str) and any(
                    attempt.id == match for attempt in candidates
                ):
                    return match
            raise ValueError(policy(
                "expression", "initiative_history.late_reply_invalid_match", str
            ))

        try:
            match = await validated(produce)
        except PolicyError:
            raise
        except Exception:
            _LOGGER.warning(policy(
                "expression", "initiative_history.late_reply_match_error", str
            ), event.id, exc_info=True)
            return False
        return match in late_targets and (
            await self.answer_waiting(event.id, match) is not None
        )

    async def record_without_reply(self, event: Event) -> bool:
        """Recover or create a decision that ends the current reply wait."""
        for decision in ("recorded", "deferred"):
            if await self._bus.get_event(f"{event.id}:reply-disposition:{decision}"):
                await self._archive_recorded_user(event)
                return True
        text = event.content["message"]
        discussion = event.content.get("discussion")
        if (
            event.content.get("reply_to") is None
            and "quote_message_id" not in event.content
            and event.content.get("annotation") is None
            and await self._match_late_reply(event)
        ):
            return False
        if (
            event.content.get("reply_to") is not None
            or event.content.get("photo_id") is not None
            or event.content.get("annotation") is not None
            or (
                self._interaction_store is not None
                and "quote_message_id" not in event.content
                and await self._interaction_store.has_open_initiative()
            )
            or discussion is True
            or (discussion is None and should_load_discussion(text))
            or has_explicit_tool_intent(text)
            or policy(
                "initiative", "calendar_tools.paging_followup", re.Pattern[str]
            ).fullmatch(text)
            or (
                policy("initiative", "calendar_tools.followup", re.Pattern[str])
                .search(text)
                and has_calendar_intent(next(
                    (item.content for item in reversed(self._history)
                     if item.role == "user"),
                    "",
                ))
            )
            or await self._checkpointer.aget_tuple(
                {"configurable": {"thread_id": event.id}}
            ) is not None
        ):
            return False
        fallback = policy(
            "expression", "reply_disposition.initial_failure_decision", str
        )
        if fallback not in ("reply", "recorded", "deferred"):
            raise PolicyError("expression.reply_disposition.initial_failure_decision")
        state = await self._inner_life.get_state()
        try:
            async with asyncio.timeout(_INITIAL_REPLY_DECISION_TIMEOUT_SECONDS):
                decision = await self._reply_decision(event, state, reconsider=False)
        except PolicyError:
            raise
        except Exception:
            _LOGGER.warning(
                policy("expression", "reply_disposition.initial_failure_log", str),
                event.id,
                exc_info=True,
            )
            decision = fallback
        if decision == "reply":
            return False
        await self._commit_reply_disposition(event, decision)
        await self._archive_recorded_user(event)
        return True

    async def reconsider_deferred_reply(self, service: Initiative) -> bool:
        """Revisit one saved message and durably admit generation if chosen."""
        if (
            not self._llm.can_initiate()
            or self.user_reply_lock.locked()
            or await service.busy()
            or await self.pending_questions(blocking_only=True)
        ):
            return False
        state = await self._inner_life.get_state()
        if state.energy < policy(
            "expression", "reply_disposition.reconsider_min_energy", float
        ):
            return False
        async with service.db.lock:
            cursor = await service.db.conn.execute(
                "SELECT deferred.event_seq, original.id "
                "FROM event_log deferred JOIN event_log original "
                "ON original.id=deferred.correlation_id "
                "JOIN event_delivery delivery ON delivery.event_id=original.id "
                "AND delivery.consumer_id='expression.user_message' "
                "WHERE deferred.type='reply_disposition' "
                "AND deferred.id=original.id || ':reply-disposition:deferred' "
                "AND delivery.status='succeeded' "
                "AND NOT EXISTS (SELECT 1 FROM event_log closed "
                "WHERE closed.id IN (original.id || ':reply-disposition:recorded', "
                "original.id || ':deferred-reply-ready')) "
                "ORDER BY CASE WHEN deferred.event_seq > ? THEN 0 ELSE 1 END, "
                "deferred.event_seq LIMIT 1",
                (self._deferred_cursor,),
            )
            row = await cursor.fetchone()
        if row is None:
            return False
        self._deferred_cursor = int(row["event_seq"])
        event = await self._bus.get_event(row["id"])
        if event is None:
            return False
        history = tuple(self._history)
        decision = await self._reply_decision(event, state, reconsider=True)
        async with self.user_reply_lock:
            if (
                not self._llm.can_initiate()
                or tuple(self._history) != history
                or await service.busy()
                or await self.pending_questions(blocking_only=True)
            ):
                return False
            if decision == "recorded":
                await self._commit_reply_disposition(event, decision)
            if decision != "reply":
                return False
            await self._bus.publish(Event(
                id=f"{event.id}:deferred-reply-ready",
                timestamp=time.time(),
                source=Source.INTERNAL,
                type=EventType.DEFERRED_REPLY_READY,
                content={},
                correlation_id=event.id,
            ))
        return True

    async def resume_deferred_reply(self, event: Event) -> None:
        async with self.user_reply_lock:
            original = await self._bus.get_event(event.correlation_id)
            if original is None or original.type is not EventType.USER_MESSAGE:
                raise ValueError(
                    policy("expression", "reply_disposition.missing_original", str)
                )
            if await self._terminal_user_reply(original.id) is not None:
                await self._archive_user_reply(original.id)
                return
            await self.reply(original.content["message"], original.id, deferred=True)

    async def _terminal_user_reply(self, root_event_id: str) -> Event | None:
        events = await self._bus.list_events(correlation_id=root_event_id)
        return next(
            (e for e in events if e.type in (EventType.SPEAK, EventType.ASK)), None
        )

    async def _delivered_reply_text(self, terminal: Event) -> str:
        if (
            "reply_complete" in terminal.content
            or "reply_to_event_ids" in terminal.content
        ):
            return terminal.content["content"]
        events = await self._bus.list_events(correlation_id=terminal.correlation_id)
        delivered = sorted(
            (e for e in events if e.type in (EventType.SPEAK, EventType.ASK)),
            key=lambda e: (e.timestamp, e.id),
        )
        return "\n".join(e.content["content"] for e in delivered)

    async def _covered_reply_inputs(self, terminal: Event) -> list[Event]:
        complete = terminal.content.get("reply_complete")
        ids: Any = terminal.content.get("reply_to_event_ids")
        if (
            "reply_complete" not in terminal.content
            and "reply_to_event_ids" not in terminal.content
        ):
            ids = [terminal.correlation_id]
        elif (
            complete is not True
            or not isinstance(ids, list)
            or not 1
            <= len(cast(list[Any], ids))
            <= policy(
                "expression", "facade.parameters.covered_reply_inputs_value_limit", int
            )
            or any(not isinstance(i, str) or not i for i in cast(list[Any], ids))
            or len(set(cast(list[Any], ids))) != len(cast(list[Any], ids))
            or ids[0] != terminal.correlation_id
        ):
            raise ValueError(
                policy("expression", "facade.copy.covered_reply_inputs_text", str)
            )
        inputs: list[Event] = []
        for identity in cast(list[str], ids):
            event = await self._bus.get_event(identity)
            if (
                event is None
                or event.type is not EventType.USER_MESSAGE
                or not isinstance(event.content.get("message"), str)
            ):
                raise ValueError(
                    policy("expression", "facade.copy.covered_reply_inputs_text_2", str)
                )
            inputs.append(event)
        database = getattr(self._bus, "_db", None)
        if database is not None:
            guard = nullcontext() if database.in_transaction else database.transaction()
            async with guard:
                cursor = await database.conn.execute(
                    "SELECT id FROM event_log WHERE id IN ("
                    + ",".join("?" for _ in inputs)
                    + ") ORDER BY event_seq",
                    cast(list[str], ids),
                )
                if [row["id"] for row in await cursor.fetchall()] != ids:
                    raise ValueError(
                        policy(
                            "expression", "facade.copy.covered_reply_inputs_text_3", str
                        )
                    )
        return inputs

    async def read_branch_terminal(self, identity: str, position: int) -> BranchTurn:
        event = await self._bus.get_event(identity)
        if event is None or event.type not in (EventType.SPEAK, EventType.ASK):
            raise KeyError(identity)
        inputs = await self._covered_reply_inputs(event)
        return BranchTurn(
            identity, position, event.timestamp,
            [
                BranchInput(
                    item.id, item.content["message"], item.content.get("photo_id"),
                )
                for item in inputs
            ],
            await self._delivered_reply_text(event),
            reply_kind=event.type.value,
        )

    async def generate_branch_reply(
        self, messages: list[LlmMessage], evidence: list[BranchEvidence], identity: str,
    ) -> str:
        guidance = policy("expression", "conversation_branches.prompt", str)
        system = LlmMessage(role="system", content=f"{self._canon}\n\n{guidance}")
        facts = await project_branch_facts(
            self._llm, messages[-1]["content"], evidence, identity,
        )
        context = [system] if facts is None else [system, facts]
        output = await self._llm.complete(
            [*context, *messages], module="expression",
            output_type="branch_reply", correlation_id=identity,
        )
        return output.content

    async def answer_branch_question(
        self, question_id: str, reply_id: str, reply_at: float,
    ) -> str | None:
        """Close a chat or initiative wait answered by a branch turn.

        The caller runs inside the branch turn transaction.  A branch has no
        mainline user event to hand to ``answer_waiting``, so the interaction
        store records the stable branch turn ID as the answer reference.
        """
        store = self._interaction_store
        if store is None:
            return None
        question = await self._bus.get_event(question_id)
        if question is None or question.type is not EventType.ASK:
            return None
        attempt_id = question.content.get("attempt_id")
        if not isinstance(attempt_id, str):
            return None
        attempt = await store.claim_branch_reply(reply_id, attempt_id, reply_at)
        if attempt is None:
            return None
        if (
            attempt.kind is InteractionKind.INITIATE_CHAT
            and attempt.status is InteractionStatus.LATE_CLAIMED
        ):
            await self._desire.await_late_reply_in_transaction(attempt.source_id)
        if not await store.finish_answer(attempt.id, reply_id):
            raise RuntimeError(
                policy("expression", "facade.copy.commit_attempt_events_text", str)
            )
        return attempt.id

    async def _initiative_history(
        self, attempt: InteractionAttempt
    ) -> tuple[InteractionAttempt, list[dict[str, str | list[str]]]]:
        """Follow committed continuations back to the opening."""
        store = self._interaction_store
        assert store is not None
        turns: list[dict[str, str | list[str]]] = []
        while terminal := await self._terminal_user_reply(attempt.correlation_id):
            previous_id = terminal.content.get("answered_initiative_id")
            if not isinstance(previous_id, str):
                break
            previous = await store.get(previous_id)
            if previous is None or previous.source_id != attempt.source_id:
                break
            inputs = await self._covered_reply_inputs(terminal)
            texts = [str(event.content["message"]) for event in inputs]
            start, _ = derive_request_text(texts)
            turns.append({"user": texts[start:], "nyx": attempt.text})
            attempt = previous
        turns.reverse()
        return attempt, turns

    async def _judge_initiative(
        self, state: ReplyState, attempt: InteractionAttempt
    ) -> Literal["satisfied", "in_progress", "unmet"] | None:
        desire = await self._desire.get_desire(attempt.source_id)
        if desire is None or (
            desire.status is not DesireStatus.ACTIVE
            and not (
                attempt.status is InteractionStatus.LATE_CLAIMED
                and desire.status in (DesireStatus.AWAITING_REPLY, DesireStatus.EXPIRED)
            )
        ):
            return None
        opening, previous = await self._initiative_history(attempt)
        current = [
            event.content["message"]
            for event in state["input_events"][state["request_start_index"]:]
        ]
        evidence = json.dumps({
            "goal": _interaction_condition(desire),
            "opening": opening.text,
            "previous_turns": previous,
            "current_turn": current,
        }, ensure_ascii=False)

        async def produce(
            retry: str | None,
        ) -> Literal["satisfied", "in_progress", "unmet"]:
            messages = [
                LlmMessage(
                    role="system", content=policy("desire", "interaction.judge", str)
                ),
                LlmMessage(role="user", content=evidence),
            ]
            if retry is not None:
                messages.append(LlmMessage(role="user", content=retry))
            output = await self._llm.complete(
                messages, module="desire", output_type="interaction_goal",
                correlation_id=state["correlation_id"], json_mode=True,
            )
            await self._evaluator.evaluate(output)
            data: Any = json.loads(output.content)
            verdict = cast(dict[str, object], data).get("verdict") if isinstance(
                data, dict
            ) else None
            if verdict in ("satisfied", "in_progress", "unmet"):
                return verdict
            raise ValueError(policy("desire", "interaction.invalid_verdict", str))

        try:
            return await validated(produce)
        except Exception:
            _LOGGER.exception(
                policy("desire", "interaction.judge_failed", str),
                state["correlation_id"],
            )
            return "in_progress"

    async def _finalize_user_reply(
        self,
        state: ReplyState,
    ) -> Literal["committed", "refresh", "replayed"]:
        if state.get("deferred_reply") and state["fallback"]:
            raise ValueError(
                policy(
                    "expression", "reply_disposition.deferred_generation_failed", str
                )
            )
        body = "\n".join(state["speak"])
        if not body:
            raise ValueError(
                policy("expression", "facade.copy.finalize_user_reply_text", str)
            )
        correlation = state["correlation_id"]
        answered = state["answered_attempt"]
        initiative = (
            answered if answered is not None
            and answered.kind is InteractionKind.INITIATE_CHAT
            and answered.status in (
                InteractionStatus.CLAIMED, InteractionStatus.LATE_CLAIMED
            ) else None
        )
        late = (
            initiative is not None
            and initiative.status is InteractionStatus.LATE_CLAIMED
        )
        verdict = (
            await self._judge_initiative(state, initiative)
            if initiative is not None else None
        )
        attempt: InteractionAttempt | None = None
        if state["ask"] is not None and not state["fallback"]:
            now = time.time()
            attempt = InteractionAttempt(
                id=str(uuid4()),
                kind=InteractionKind.CHAT_ASK,
                source_id=correlation,
                correlation_id=correlation,
                text=body,
                created_at=now,
                expires_at=now + self._config.ask_timeout,
            )
            terminal = _ask_event(
                body, attempt.id, correlation, attempt.kind, attempt.expires_at
            )
        else:
            terminal = internal_text_event(EventType.SPEAK, body, correlation)
        if state["fallback"]:
            terminal.content.update(response_kind="fallback", attempt_id=None)
        elif page := state.get("calendar_page"):
            terminal.content["calendar_page"] = page
        durable = state["input_mode"] == "durable"
        if state.get("deferred_reply"):
            terminal.content["deferred_reply"] = True
        if initiative is not None and verdict == "in_progress" and durable:
            now = time.time()
            attempt = InteractionAttempt(
                id=str(uuid4()), kind=initiative.kind, source_id=initiative.source_id,
                correlation_id=correlation, text=body, created_at=now,
                expires_at=now if late else now + self._config.chat_ignore_timeout,
                status=InteractionStatus.EXPIRED if late else InteractionStatus.WAITING,
            )
            terminal.content.update(
                attempt_id=attempt.id, expires_at=attempt.expires_at,
                kind=attempt.kind.value, answered_initiative_id=initiative.id,
                is_question=is_question(body),
            )
        if answered is not None:
            terminal.content["answered_attempt_id"] = answered.id
        if durable:
            terminal.content.update(
                reply_complete=True,
                reply_to_event_ids=[e.id for e in state["input_events"]],
            )
        events: list[Event] = []
        thought = "\n".join(t for t in state["think"] if t)
        if thought and not state["fallback"]:
            events.append(internal_text_event(EventType.THINK, thought, correlation))
        events.append(terminal)
        claim = None if state["fallback"] else state["claimed_return"]
        database = getattr(self._bus, "_db", None)
        if database is None:
            if attempt is not None:
                await self._commit_attempt_events(
                    attempt, events, claim, state["answered_attempt"]
                )
            else:
                await self._commit_reply_events(
                    events, state["answered_attempt"], claim
                )
            state["committed_reply"] = terminal
            return "committed"
        appended = 0
        settlement: Event | None = None
        try:
            async with database.transaction():
                if durable:
                    existing = await self._terminal_user_reply(correlation)
                    if existing is not None:
                        await self._covered_reply_inputs(existing)
                        state["committed_reply"] = existing
                        return "replayed"
                    ids = [e.id for e in state["input_events"]]
                    if (
                        state["draft_revision"] != state["input_revision"]
                        or state["draft_event_ids"] != ids
                    ):
                        raise ValueError(
                            policy(
                                "expression",
                                "facade.copy.finalize_user_reply_text_2",
                                str,
                            )
                        )
                    for original in state["input_events"]:
                        if await self._bus.get_event(original.id) != original:
                            raise ValueError(
                                policy(
                                    "expression",
                                    "facade.copy.finalize_user_reply_text_3",
                                    str,
                                )
                            )
                    if not state["input_closed"]:
                        answered = state["answered_attempt"]
                        accepted, closed = await self._pending_reply_inputs(
                            state["input_events"],
                            answered.id if answered else None,
                        )
                        if accepted:
                            return "refresh"
                        state["input_closed"] = closed
                if self._interaction_store is not None:
                    if attempt is not None:
                        await self._interaction_store.create(attempt)
                    answered = state["answered_attempt"]
                    if (
                        answered is not None
                        and not await self._interaction_store.finish_answer(
                            answered.id,
                            answered.answer_event_id or "",
                        )
                    ):
                        raise RuntimeError(
                            policy(
                                "expression",
                                "facade.copy.commit_attempt_events_text",
                                str,
                            )
                        )
                    if initiative is not None and verdict in ("satisfied", "unmet"):
                        before = self._bus.persisted_count
                        try:
                            if verdict == "satisfied":
                                settlement = await self._desire.satisfy_in_transaction(
                                    initiative.source_id, late_reply=late
                                )
                            else:
                                settlement = await self._desire.expire_in_transaction(
                                    initiative.source_id
                                )
                        finally:
                            appended += self._bus.persisted_count - before
                for event in events:
                    before = self._bus.persisted_count
                    try:
                        await self._bus.append_in_transaction(event)
                    finally:
                        appended += self._bus.persisted_count - before
                if durable:
                    for event in state["input_events"][1:]:
                        await self._bus.try_mark_effect_in_transaction(
                            event.id, "expression.user_message"
                        )
        except BaseException as error:
            try:
                committed = await self._bus.is_durable(terminal.id)
            except Exception:
                raise error
            if committed:
                state["committed_reply"] = terminal
                self._finish_return_claim(claim)
            else:
                self._bus.persisted_count -= appended
            raise
        state["committed_reply"] = terminal
        self._finish_return_claim(claim)
        for event in events:
            await self._bus.announce_committed(event)
        if settlement is not None:
            await self._bus.announce_committed(settlement)
        return "committed"

    async def _merge_reply_history(self, messages: list[Message]) -> None:
        by_id = {m.event_id: m for m in self._history if m.event_id is not None}
        merged = list(self._history)
        for message in messages:
            if message.event_id is None or message.event_id not in by_id:
                merged.append(message)
                if message.event_id is not None:
                    by_id[message.event_id] = message
        database = getattr(self._bus, "_db", None)
        if database is not None and by_id:
            async with database.lock:
                cursor = await database.conn.execute(
                    "SELECT id, event_seq FROM event_log WHERE id IN ("
                    + ",".join("?" for _ in by_id)
                    + ")",
                    list(by_id),
                )
                positions = {r["id"]: r["event_seq"] for r in await cursor.fetchall()}
            # Direct originals have no event ID; keep them beside their reply.
            position = max(positions.values(), default=0) + 1
            ordered: list[tuple[int, Message]] = []
            for message in reversed(merged):
                position = positions.get(message.event_id, position)
                ordered.append((position, message))
            merged = [m for _, m in sorted(reversed(ordered), key=lambda item: item[0])]
        self._history.clear()
        self._history.extend(merged[-self._config.max_context_len :])

    async def _previous_calendar_page(self) -> dict[str, object] | None:
        for message in reversed(list(self._history)):
            if message.role == "user":
                break
            if message.event_id is None:
                continue
            event = await self._bus.get_event(message.event_id)
            if event is not None and event.type in (EventType.SPEAK, EventType.ASK):
                return event.content.get("calendar_page")
        return None

    async def _archive_recorded_user(self, event: Event) -> None:
        text = event.content["message"]
        await self._memory.append_conversation_turn(
            f"{event.id}:user", text, event.timestamp
        )
        await self._merge_reply_history([
            Message(
                role="user", content=text, timestamp=event.timestamp, event_id=event.id
            )
        ])

    async def _archive_user_reply(
        self,
        root_event_id: str,
        state: ReplyState | None = None,
    ) -> None:
        root = await self._bus.get_event(root_event_id)
        terminal = (
            state["committed_reply"] if state else None
        ) or await self._terminal_user_reply(root_event_id)
        if terminal is None:
            raise ValueError(
                policy("expression", "facade.copy.archive_user_reply_text", str)
            )
        if root is None:
            if state is None or state["input_mode"] != "direct":
                raise ValueError(
                    policy("expression", "facade.copy.archive_user_reply_text_3", str)
                )
            users = [
                Message(
                    role="user",
                    content=state["message"],
                    timestamp=state["message_at"] or state["sampled_at"],
                    archive_id=f"{root_event_id}:user",
                )
            ]
            keys = [f"{root_event_id}:user"]
        else:
            inputs = await self._covered_reply_inputs(terminal)
            if terminal.content.get("deferred_reply") is True:
                # The original was archived before this reply could be admitted.
                inputs = []
            users = [
                Message(
                    role="user",
                    content=e.content["message"],
                    timestamp=e.timestamp,
                    event_id=e.id,
                )
                for e in inputs
            ]
            keys = [f"{e.id}:user" for e in inputs]
        body = await self._delivered_reply_text(terminal)
        if not body:
            raise ValueError(
                policy("expression", "facade.copy.archive_user_reply_text_2", str)
            )
        reply = Message(
            role="nyx",
            content=body,
            timestamp=terminal.timestamp,
            event_id=terminal.id,
            archive_id=f"{root_event_id}:nyx",
            fast=state is not None and state["mode"] is ContextMode.FAST,
        )
        messages = [*users, reply]
        if state is not None:
            activity = (
                state["activity_context"].current
                or state["activity_context"].interrupted
            )
            if activity is not None:
                for message in messages:
                    message.activity_id, message.activity_type = (
                        activity.id,
                        activity.type,
                    )
                    message.activity_summary = activity_summary(activity)
        append = getattr(self._memory, "append_conversation_turn", None)
        if callable(append):
            append_fn = cast(Callable[[str, str, float], Awaitable[None]], append)
            for key, message in zip([*keys, f"{root_event_id}:nyx"], messages):
                await append_fn(key, message.content, message.timestamp)
        await self._merge_reply_history(messages)
        try:
            await self._checkpointer.adelete_thread(root_event_id)
            await self._tools.clear_executions(root_event_id)
        except Exception:
            _LOGGER.exception(
                policy("expression", "facade.copy.archive_user_reply_text_4", str)
            )

    async def register_question(
        self,
        text: str,
        kind: InteractionKind,
        source_id: str,
        correlation_id: str,
        *,
        claimed_return: dict[str, float] | None = None,
        preceding_events: list[Event] | None = None,
        followup_events: list[Event] | None = None,
        answered_attempt: InteractionAttempt | None = None,
    ) -> str:
        """Persist a question attempt and its canonical ASK atomically."""
        attempt_id = str(uuid4())
        now = time.time()
        attempt = InteractionAttempt(
            id=attempt_id,
            kind=kind,
            source_id=source_id,
            correlation_id=correlation_id,
            text=text,
            created_at=now,
            expires_at=now + self._config.ask_timeout,
        )
        event = _ask_event(text, attempt_id, correlation_id, kind, attempt.expires_at)
        await self._commit_attempt_events(
            attempt,
            [*(preceding_events or []), event, *(followup_events or [])],
            claimed_return,
            answered_attempt,
        )
        return attempt_id

    async def _commit_attempt_event(
        self,
        attempt: InteractionAttempt,
        event: Event,
        claimed_return: dict[str, float] | None = None,
    ) -> None:
        """Commit an interaction row and its event as one local transaction."""
        await self._commit_attempt_events(attempt, [event], claimed_return)

    async def _commit_attempt_events(
        self,
        attempt: InteractionAttempt | None,
        events: list[Event],
        claimed_return: dict[str, float] | None = None,
        answered_attempt: InteractionAttempt | None = None,
        *,
        scheduled: ScheduledInteraction | None = None,
        topic: Topic | None = None,
        enhanced: bool = False,
        plan_nudge: PlanNudge | None = None,
        updated_research_question: tuple[str, str] | None = None,
    ) -> None:
        """Commit one interaction attempt and all durable events atomically."""
        requires_initiative = scheduled is None or scheduled.origin == "autonomous"
        if (
            requires_initiative
            and attempt is not None
            and attempt.kind
            in (
                InteractionKind.INITIATE_CHAT,
                InteractionKind.READING_QUESTION,
                InteractionKind.SCHEDULED,
            )
            and not self._llm.can_initiate()
        ):
            raise InitiationSkipped
        if self._interaction_store is None:
            try:
                await self._bus.publish_many(events)
            except BaseException as error:
                if claimed_return is not None:
                    try:
                        committed = await self._bus.is_durable(events[0].id)
                    except Exception:
                        raise error
                    if committed:
                        self._finish_return_claim(claimed_return)
                raise
            self._finish_return_claim(claimed_return)
            return
        appended_count = 0
        try:
            async with self._interaction_store.db.transaction():
                if (
                    requires_initiative
                    and attempt is not None
                    and attempt.kind
                    in (
                        InteractionKind.INITIATE_CHAT,
                        InteractionKind.READING_QUESTION,
                        InteractionKind.SCHEDULED,
                    )
                    and not self._llm.can_initiate()
                ):
                    raise InitiationSkipped
                service = self._initiative
                if service is not None and "initiative_origin" in events[0].content:
                    await self._check_initiative_commit(
                        service, attempt, scheduled, topic, enhanced
                    )
                if service is not None and plan_nudge is not None:
                    now = time.time()
                    latest = await service.latest_proactive_at()
                    if (
                        not self._llm.can_initiate()
                        or (
                            latest is not None
                            and now - latest < (await service.cooldown()) * 60
                        )
                        or not await service.plans.lock_nudge(plan_nudge, now)
                    ):
                        raise InitiationSkipped
                    events[0].timestamp = now
                if attempt is not None:
                    await self._interaction_store.create(attempt)
                if updated_research_question is not None and not (
                    await self._interaction_store.update_research_question_text(
                        *updated_research_question
                    )
                ):
                    return
                if answered_attempt is not None and not (
                    await self._interaction_store.finish_answer(
                        answered_attempt.id,
                        answered_attempt.answer_event_id or "",
                    )
                ):
                    raise RuntimeError(
                        policy(
                            "expression", "facade.copy.commit_attempt_events_text", str
                        )
                    )
                for event in events:
                    persisted_before = self._bus.persisted_count
                    try:
                        await self._bus.append_in_transaction(event)
                    finally:
                        appended_count += self._bus.persisted_count - persisted_before
                if service is not None:
                    if plan_nudge is not None:
                        await service.plans.record_nudge(plan_nudge, events[0].id)
                    if scheduled is not None and not await service.finish(
                        scheduled, "sent", time.time(), events[0].id
                    ):
                        raise InitiationSkipped
                    if topic is not None:
                        await service.record_topic(topic, events[0], enhanced)
        except BaseException as error:
            try:
                committed = await self._bus.is_durable(events[0].id)
            except Exception:
                raise error
            if not committed:
                self._bus.persisted_count -= appended_count
            elif claimed_return is not None:
                self._finish_return_claim(claimed_return)
            raise
        self._finish_return_claim(claimed_return)
        for event in events:
            await self._bus.announce_committed(event)

    async def _check_initiative_commit(
        self,
        service: Initiative,
        attempt: InteractionAttempt | None,
        scheduled: ScheduledInteraction | None,
        topic: Topic | None,
        enhanced: bool,
    ) -> None:
        now = time.time()
        if scheduled is None or scheduled.origin == "autonomous":
            if any(
                item.origin == "user" and now < item.deadline
                for item in await service.due(now)
            ):
                raise InitiationSkipped
        if enhanced and (
            topic is None
            or await service.was_sent(topic, reading_questions=True)
            or not await service.eligible(now)
        ):
            raise InitiationSkipped
        if scheduled is not None:
            source_topic = scheduled_topic(scheduled)
            if now >= scheduled.deadline or (
                source_topic is not None
                and await service.topic_evidence(source_topic) is None
            ):
                raise InitiationSkipped
            if (
                source_topic is not None
                and await service.already_read(scheduled, source_topic)
            ):
                raise InitiationSkipped
        if attempt is not None and (
            await service.busy() or await self.pending_questions(blocking_only=True)
        ):
            raise InitiationSkipped

    async def _commit_reply_events(
        self,
        events: list[Event],
        answered_attempt: InteractionAttempt | None,
        claimed_return: dict[str, float] | None,
    ) -> None:
        """Atomically finish an answered attempt and admit one reply batch."""
        if not events:
            raise ValueError(
                policy("expression", "facade.copy.commit_reply_events_text", str)
            )
        terminal = next(
            (
                event
                for event in reversed(events)
                if event.type in (EventType.SPEAK, EventType.ASK)
            ),
            events[-1],
        )
        if self._interaction_store is None:
            try:
                await self._bus.publish_many(events)
            except BaseException as error:
                if claimed_return is not None:
                    try:
                        committed = await self._bus.is_durable(terminal.id)
                    except Exception:
                        raise error
                    if committed:
                        self._finish_return_claim(claimed_return)
                raise
            self._finish_return_claim(claimed_return)
            return
        appended_count = 0
        try:
            async with self._interaction_store.db.transaction():
                if answered_attempt is not None and not (
                    await self._interaction_store.finish_answer(
                        answered_attempt.id,
                        answered_attempt.answer_event_id or "",
                    )
                ):
                    raise RuntimeError(
                        policy(
                            "expression", "facade.copy.commit_attempt_events_text", str
                        )
                    )
                for event in events:
                    persisted_before = self._bus.persisted_count
                    try:
                        await self._bus.append_in_transaction(event)
                    finally:
                        appended_count += self._bus.persisted_count - persisted_before
        except BaseException as error:
            try:
                committed = await self._bus.is_durable(terminal.id)
            except Exception:
                raise error
            if not committed:
                self._bus.persisted_count -= appended_count
            elif claimed_return is not None:
                self._finish_return_claim(claimed_return)
            raise
        self._finish_return_claim(claimed_return)
        for event in events:
            await self._bus.announce_committed(event)

    async def commit_reading_question(
        self,
        text: str,
        source_id: str,
        correlation_id: str,
        event_content: dict[str, object],
    ) -> str:
        """Atomically admit the reading question attempt, ASK, and reading event."""
        attempt_id = str(uuid4())
        now = time.time()
        attempt = InteractionAttempt(
            id=attempt_id,
            kind=InteractionKind.READING_QUESTION,
            source_id=source_id,
            correlation_id=correlation_id,
            text=text,
            created_at=now,
            expires_at=now + self._config.ask_timeout,
        )
        ask = _ask_event(
            text,
            attempt_id,
            correlation_id,
            InteractionKind.READING_QUESTION,
            attempt.expires_at,
        )
        reading = Event(
            id=str(uuid4()),
            timestamp=now,
            source=ask.source,
            type=EventType.READING_QUESTION,
            content={
                **event_content,
                "attempt_id": attempt_id,
                "expires_at": attempt.expires_at,
            },
            correlation_id=correlation_id,
        )
        await self._commit_attempt_events(attempt, [ask, reading])
        self.record_proactive_turn(text, event=reading)
        return attempt_id

    async def answer_waiting(
        self, reply_event_id: str, reply_to: str | None = None
    ) -> InteractionAttempt | None:
        """Claim at most one interaction for this user event."""
        store = self._interaction_store
        if store is None:
            return None
        async with store.db.transaction():
            event = await self._bus.get_event(reply_event_id)
            attempt = await store.claim_reply(
                reply_event_id, reply_to, reply_at=event.timestamp if event else None
            )
            if attempt is not None and attempt.kind is InteractionKind.INITIATE_CHAT:
                if event is None and attempt.status is InteractionStatus.CLAIMED:
                    # Initiative evidence must be recoverable from committed inputs.
                    await store.release_claim(attempt.id, reply_event_id)
                    return None
                if attempt.status is InteractionStatus.LATE_CLAIMED:
                    await self._desire.await_late_reply_in_transaction(
                        attempt.source_id
                    )
            if (
                attempt is None and reply_to is not None
                and event is not None and event.type is EventType.USER_MESSAGE
            ):
                attempt = await store.record_late_answer(
                    reply_to, reply_event_id, event.timestamp
                )
        return attempt

    async def sync_research_questions(self, research: ResearchService) -> None:
        store = self._interaction_store
        if store is None:
            return
        async with research.question_sync_lock:
            questions = await research.chat_questions()
            for attempt in await store.list_waiting():
                if (
                    attempt.kind is InteractionKind.RESEARCH_QUESTION
                    and attempt.id not in questions
                ):
                    await store.close_research_question(attempt.id)
            for attempt_id, (text, run_id) in questions.items():
                existing = await store.get(attempt_id)
                if existing is not None:
                    if (
                        existing.kind is InteractionKind.RESEARCH_QUESTION
                        and existing.status is InteractionStatus.WAITING
                        and existing.text != text
                    ):
                        event = _ask_event(
                            text,
                            attempt_id,
                            existing.correlation_id,
                            existing.kind,
                            None,
                        )
                        event.content["research_run_id"] = run_id
                        await self._commit_attempt_events(
                            None,
                            [event],
                            updated_research_question=(attempt_id, text),
                        )
                    continue
                now = time.time()
                attempt = InteractionAttempt(
                    id=attempt_id, kind=InteractionKind.RESEARCH_QUESTION,
                    source_id=run_id, correlation_id=attempt_id,
                    text=text, created_at=now, expires_at=now,
                )
                event = _ask_event(text, attempt_id, attempt_id, attempt.kind, None)
                event.content["research_run_id"] = run_id
                await self._commit_attempt_event(attempt, event)

    async def record_research_reply(
        self, event: Event, research: ResearchService,
    ) -> None:
        store = self._interaction_store
        target = event.content.get("reply_to")
        answer = event.content.get("message")
        if store is None or not isinstance(target, str) or not isinstance(answer, str):
            return
        if not answer.strip():
            return
        async with research.question_sync_lock, store.db.transaction(write=True):
            attempt = await store.get(target)
            if attempt is None or attempt.kind is not InteractionKind.RESEARCH_QUESTION:
                return
            claimed = await store.claim_reply(
                event.id, target, reply_at=event.timestamp
            )
            if claimed is None or claimed.status is InteractionStatus.ANSWERED:
                return
            if await research.accept_chat_answer(target, answer):
                await store.finish_answer(target, event.id)
            else:
                await store.release_claim(target, event.id)
                await store.close_research_question(target)

    async def answer_research_question(
        self,
        attempt_id: str,
        answer: str,
        request_id: str,
        research: ResearchService,
    ) -> bool:
        store = self._interaction_store
        if store is None:
            return False
        async with research.question_sync_lock, store.db.transaction(write=True):
            attempt = await store.get(attempt_id)
            if (
                attempt is None
                or attempt.kind is not InteractionKind.RESEARCH_QUESTION
            ):
                return False
            claimed = await store.claim_reply(
                request_id, attempt_id, reply_at=time.time(),
            )
            if claimed is None or claimed.id != attempt_id:
                return False
            if claimed.status is InteractionStatus.ANSWERED:
                return True
            if await research.accept_chat_answer(attempt_id, answer):
                return await store.finish_answer(attempt_id, request_id)
            await store.release_claim(attempt_id, request_id)
            await store.close_research_question(attempt_id)
            return False

    async def pending_questions(
        self, *, blocking_only: bool = False,
    ) -> list[InteractionAttempt]:
        """Return durable unanswered prompts for restoring the chat UI."""
        if self._interaction_store is None:
            return []
        waiting = await self._interaction_store.list_waiting()
        if blocking_only:
            return [item for item in waiting
                    if item.kind is not InteractionKind.RESEARCH_QUESTION]
        return waiting

    async def restore_history(self) -> None:
        """Restore the bounded expression history from the durable event log."""
        if self._history_restored:
            return
        self._history_restored = True
        try:
            events: list[Event] = []
            for event_type in _RESTORABLE_HISTORY_EVENTS:
                events.extend(await self._bus.list_events(
                    limit=self._config.max_context_len, event_type=event_type,
                ))
            restored: list[Message] = []
            seen_roots: set[str] = set()
            for event in events:
                if event.type in (EventType.SPEAK, EventType.ASK):
                    root = await self._bus.get_event(event.correlation_id)
                    if root is None or root.type is not EventType.USER_MESSAGE:
                        continue
                    if root.id in seen_roots:
                        continue
                    seen_roots.add(root.id)
                    terminal = await self._terminal_user_reply(root.id)
                    if terminal is None:
                        continue
                    inputs = await self._covered_reply_inputs(terminal)
                    restored.extend(
                        Message(
                            role="user",
                            content=e.content["message"],
                            timestamp=e.timestamp,
                            event_id=e.id,
                        )
                        for e in inputs
                    )
                    restored.append(
                        Message(
                            role="nyx",
                            content=await self._delivered_reply_text(terminal),
                            timestamp=terminal.timestamp,
                            event_id=terminal.id,
                            archive_id=f"{root.id}:nyx",
                        )
                    )
                elif event.type is EventType.REPLY_DISPOSITION:
                    user = await self._bus.get_event(event.correlation_id)
                    if user is not None and user.type is EventType.USER_MESSAGE:
                        restored.append(Message(
                            role="user", content=user.content["message"],
                            timestamp=user.timestamp, event_id=user.id,
                        ))
                elif event.type in (
                    EventType.INITIATE_CHAT,
                    EventType.READING_QUESTION,
                    EventType.READING_ASSOCIATION,
                ):
                    key = (
                        "snippet"
                        if event.type is EventType.READING_ASSOCIATION
                        else "content"
                    )
                    content = event.content.get(key)
                    if isinstance(content, str):
                        restored.append(
                            Message(
                                role="nyx",
                                content=content,
                                timestamp=event.timestamp,
                                event_id=event.id,
                            )
                        )
            restored.sort(key=lambda message: message.timestamp)
            await self._merge_reply_history(restored)
        except Exception:
            _LOGGER.exception(
                policy("expression", "facade.copy.restore_history_text", str)
            )

    async def pause_question(
        self, attempt_id: str, now: float | None = None
    ) -> InteractionAttempt | None:
        """Pause one waiting prompt while preserving its remaining duration."""
        if self._interaction_store is None:
            return None
        return await self._interaction_store.pause(
            attempt_id, time.time() if now is None else now
        )

    async def resume_question(
        self, attempt_id: str, now: float | None = None
    ) -> InteractionAttempt | None:
        """Resume one paused prompt and restore its remaining duration."""
        if self._interaction_store is None:
            return None
        return await self._interaction_store.resume(
            attempt_id, time.time() if now is None else now
        )

    async def latest_initiate_chat_at(self) -> float | None:
        """Return the latest durable proactive-chat commitment time."""
        if self._interaction_store is None:
            return None
        latest = await self._interaction_store.latest_created_at(
            InteractionKind.INITIATE_CHAT
        )
        if self._initiative is not None:
            nudge_at = await self._initiative.latest_proactive_at(plans_only=True)
            if nudge_at is not None and (latest is None or nudge_at > latest):
                latest = nudge_at
        return latest

    async def expression_history(
        self,
        limit: int = policy(
            "expression", "facade.parameters.expression_history_limit", int
        ),
    ) -> ExpressionHistory:
        """Return durable expression events grouped for the history panel."""
        all_types = (
            EventType.USER_MESSAGE,
            EventType.THINK,
            EventType.SPEAK,
            EventType.ASK,
            EventType.MUTTER,
            EventType.INITIATE_CHAT,
            EventType.READING_MUTTER,
            EventType.READING_QUESTION,
            EventType.READING_ASSOCIATION,
        )
        grouped = await asyncio.gather(
            *(
                self._bus.list_events(limit=limit, event_type=event_type)
                for event_type in all_types
            )
        )
        def valid(event: Event) -> bool:
            if event.type is EventType.USER_MESSAGE:
                key = "message"
            elif event.type is EventType.READING_ASSOCIATION:
                key = "snippet"
            else:
                key = "content"
            return isinstance(event.content.get(key), str) and bool(event.content[key])

        by_type = {
            event_type: sorted(
                [event for event in events if valid(event)],
                key=lambda event: (event.timestamp, event.id),
                reverse=True,
            )[:limit]
            for event_type, events in zip(all_types, grouped, strict=True)
        }
        all_events = sorted(
            (event for events in by_type.values() for event in events),
            key=lambda event: (event.timestamp, event.id),
            reverse=True,
        )[:limit]
        mutter = sorted(
            by_type[EventType.MUTTER] + by_type[EventType.READING_MUTTER],
            key=lambda event: (event.timestamp, event.id),
            reverse=True,
        )[:limit]
        initiate_chat = by_type[EventType.INITIATE_CHAT]
        return ExpressionHistory(
            all=all_events,
            mutter=mutter,
            initiate_chat=initiate_chat,
        )

    async def _last_dialogue_anchor(
        self, current_correlation_id: str | None
    ) -> tuple[Message, Message] | None:
        """Return the latest durable user turn with a terminal Nyx response."""
        terminals = [
            *await self._bus.list_events(
                limit=policy(
                    "expression", "facade.parameters.last_dialogue_anchor_limit", int
                ),
                event_type=EventType.SPEAK,
            ),
            *await self._bus.list_events(
                limit=policy(
                    "expression", "facade.parameters.last_dialogue_anchor_limit_2", int
                ),
                event_type=EventType.ASK,
            ),
        ]
        terminals.sort(key=lambda event: event.timestamp, reverse=True)
        for terminal in terminals:
            if terminal.correlation_id == current_correlation_id:
                continue
            root = await self._bus.get_event(terminal.correlation_id)
            if root is None or root.type is not EventType.USER_MESSAGE:
                continue
            inputs = await self._covered_reply_inputs(terminal)
            latest = inputs[-1]
            return (
                Message(
                    role="user",
                    content=latest.content["message"],
                    timestamp=latest.timestamp,
                    event_id=latest.id,
                ),
                Message(
                    role="nyx",
                    content=await self._delivered_reply_text(terminal),
                    timestamp=terminal.timestamp,
                    event_id=terminal.id,
                    archive_id=f"{terminal.correlation_id}:nyx",
                ),
            )
        return None

    async def _temporal_context(
        self,
        now: float,
        current_correlation_id: str | None,
        claimed_return: Mapping[str, float] | None,
    ) -> str:
        """Build one time snapshot for all LLM calls in an expression attempt."""
        anchor = await self._last_dialogue_anchor(current_correlation_id)
        observation: Mapping[str, object] = {}
        if self._observation_reader is not None:
            observation = await self._observation_reader()
        return build_temporal_block(now, anchor, observation, claimed_return)

    def _claim_pending_return(self) -> dict[str, float] | None:
        return self._claim_return() if self._claim_return is not None else None

    def _finish_return_claim(self, claim: dict[str, float] | None) -> None:
        if self._finish_return is not None:
            self._finish_return(claim)

    def _release_return_claim(self, claim: dict[str, float] | None) -> None:
        if self._release_return is not None:
            self._release_return(claim)

    async def _activity_context(
        self, context: ActivityContext | None = None
    ) -> ActivityContext:
        if context is not None:
            return context
        reader = getattr(self._activity, "get_current", None)
        if callable(reader):
            typed_reader = cast(Callable[[], Awaitable[Activity | None]], reader)
            current = await typed_reader()
        else:
            current = None
        return ActivityContext(
            current=current,
            interrupted=None,
            observed_at=time.time(),
        )

    async def reply(
        self,
        msg: str,
        correlation_id: str,
        reply_to: str | None = None,
        activity_context: ActivityContext | None = None,
        discussion: bool | None = None,
        annotation: ReplyAnnotation | None = None,
        *,
        deferred: bool = False,
    ) -> None:
        """完整回复流程：跑 LangGraph 图，内部发布 think/speak/ask。"""
        claimed_return = None if deferred else self._claim_pending_return()
        answered: InteractionAttempt | None = None
        initial: ReplyState | None = None
        now = time.time()
        try:
            user_event = await self._bus.get_event(correlation_id)
            if user_event is not None and user_event.type is not EventType.USER_MESSAGE:
                raise ValueError(policy("expression", "facade.copy.reply_text", str))
            if user_event is not None:
                msg = user_event.content["message"]
                discussion = user_event.content.get("discussion")
            message_at = (
                user_event.timestamp
                if user_event is not None and user_event.type is EventType.USER_MESSAGE
                else None
            )
            quoted_event = (
                await self._bus.get_event(annotation["reply_event_id"])
                if annotation is not None else None
            )
            # Claim the waiting reply target. Goal settlement uses the finalized turn.
            if not deferred and annotation is None and (
                reply_to is not None
                or user_event is None
                or "quote_message_id" not in user_event.content
            ):
                answered = await self.answer_waiting(correlation_id, reply_to)
            quoted_initiative = None
            if reply_to is not None and self._interaction_store is not None:
                quoted_initiative = answered or await self._interaction_store.get(
                    reply_to
                )
            reading_context = ""
            if quoted_initiative is None and answered is not None:
                quoted_initiative = answered
            if (
                answered is not None
                and answered.kind is InteractionKind.READING_QUESTION
                and self._reading_context_reader is not None
            ):
                reading_context = await self._reading_context_reader(
                    answered.source_id, f"{answered.text}\n{msg}"
                )
            if not deferred and self._interaction_store is None and annotation is None:
                self._waiting_user = False
                self._ask_cid = None
            if (
                answered is not None and answered.kind is InteractionKind.INITIATE_CHAT
                and answered.status in (
                    InteractionStatus.CLAIMED, InteractionStatus.LATE_CLAIMED
                )
            ):
                quoted_initiative, _ = await self._initiative_history(answered)
            if (
                self._initiative is not None
                and quoted_initiative is not None
                and (
                    quoted_initiative.kind
                    in (InteractionKind.INITIATE_CHAT, InteractionKind.SCHEDULED)
                )
            ):
                events = await self._bus.list_events(
                    correlation_id=quoted_initiative.correlation_id,
                    event_type=EventType.INITIATE_CHAT,
                )
                if events:
                    ref = events[0].content
                    book, paragraph, anchor = (
                        ref.get("book_id"),
                        ref.get("paragraph_index"),
                        ref.get("topic_event_id"),
                    )
                    topic = Topic(
                        book_id=book if isinstance(book, str) else None,
                        paragraph=paragraph if isinstance(paragraph, int) else None,
                        event_id=anchor if isinstance(anchor, str) else None,
                    )
                    reading_context = await self._initiative.topic_evidence(topic) or ""
            state = await self._inner_life.get_state()
            activity_context = await self._activity_context(activity_context)
            temporal_context = await self._temporal_context(
                now, correlation_id, claimed_return
            )
            if deferred:
                temporal_context += "\n\n" + policy(
                    "expression", "reply_disposition.reconsider_reply_context", str
                )
            if self._initiative is not None:
                temporal_context += "\n\n" + await self._initiative.plans.context(
                    msg, now
                )
            if quoted_initiative is not None and quoted_initiative.kind in (
                InteractionKind.INITIATE_CHAT,
                InteractionKind.SCHEDULED,
                InteractionKind.RESEARCH_QUESTION,
            ):
                # Supply the actual quoted prompt even if it fell out of local history.
                temporal_context += "\n\n" + build_initiative_record(
                    quoted_initiative.text, quoted_initiative.created_at,
                    quoted_initiative.status, quoted=True,
                )
                if quoted_initiative.kind is InteractionKind.INITIATE_CHAT:
                    desire = await self._desire.get_desire(quoted_initiative.source_id)
                    if desire is not None and (
                        desire.status is DesireStatus.ACTIVE
                        or answered is not None
                        and answered.status is InteractionStatus.LATE_CLAIMED
                    ):
                        temporal_context += "\n\n" + policy(
                            "desire", "interaction.reply", str
                        ).format(p0=_interaction_condition(desire))
            initial = {
                "input_mode": "durable" if user_event is not None else "direct",
                "input_events": [user_event] if user_event is not None else [],
                "input_revision": 0,
                "input_closed": deferred or user_event is None,
                "deferred_reply": deferred,
                "request_start_index": 0,
                "retrieval_query": "",
                "reasoning_steps": [],
                "reasoning_step_count": 0,
                "next_action": "answer",
                "draft_revision": -1,
                "draft_event_ids": [],
                "needs_refresh": False,
                "tool_exit_reason": "complete",
                "committed_reply": None,
                "message": msg,
                "message_at": message_at,
                "sampled_at": now,
                "annotation_at": (
                    quoted_event.timestamp if quoted_event is not None else None
                ),
                "round_times": [],
                "annotation": annotation,
                "skill": (
                    await self._execution_skill(correlation_id, msg, discussion)
                ),
                "mode": ContextMode.FAST,
                # 朴素回溯最近 max_context_len 条（快通道用，不含当前消息）；
                # 慢通道在 assemble 重截断。
                "context": [
                    item for item in self._history
                    if not deferred or item.event_id != correlation_id
                ],
                "conversation_segments": [],
                "memories": [],
                "facts": [],
                "state": state,
                "think": [],
                "speak": [],
                "needs_continuation": False,
                "ask": None,
                "round": 0,
                "correlation_id": correlation_id,
                "last_slow_at": self._last_slow_at,
                "tool_outputs": [],
                "tool_feedback": "",
                "tool_recall_candidates": [],
                "intent": classify_user_intent(msg),
                "temporal_context": temporal_context,
                "reading_context": reading_context,
                "activity_context": activity_context,
                "answered_attempt": answered,
                "claimed_return": claimed_return,
                "fallback": False,
            }
            selected = initial["skill"]
            execution = (
                await self._skill_store.execution_context(correlation_id)
                if self._skill_store is not None else None
            )
            token = behavior_context.set({
                **(execution or {}),
                "scenario": "reply", "correlation_id": correlation_id,
                "topic_raw": msg,
                "skill_snapshot_raw": skill_snapshot(selected) if selected else {},
            } if selected else None)
            try:
                result = await self._graph.ainvoke(
                    initial,
                    {
                        "recursion_limit": policy("expression", "input.max_events", int)
                        * (12 + 2 * self._config.slow_max_rounds)
                        + policy("expression", "pipeline.recursion_margin", int)
                    },
                )
            finally:
                behavior_context.reset(token)
            if result["mode"] is ContextMode.SLOW:
                self._last_slow_at = time.time()
            if result["ask"] is not None and self._interaction_store is None:
                self._waiting_user = True
                self._ask_text = result["ask"]
                self._ask_at = time.time()
                self._ask_cid = correlation_id
            if result["fallback"]:
                self._release_return_claim(claimed_return)
        except BaseException:
            committed = initial is not None and initial["committed_reply"] is not None
            if not committed:
                committed = await self._terminal_user_reply(correlation_id) is not None
            if (
                not committed
                and answered is not None
                and self._interaction_store is not None
            ):
                await self._interaction_store.release_claim(answered.id, correlation_id)
            if not committed:
                self._release_return_claim(claimed_return)
            raise

    async def has_committed_desire(self, desire_id: str) -> bool:
        return self._interaction_store is not None and (
            await self._interaction_store.has_desire_attempt(desire_id)
        )

    async def consider_reading_followup(
        self, source: Event, topic: Topic, evidence: str
    ) -> None:
        if self._initiative is None:
            return
        output = await self._llm.complete(
            [
                {
                    "role": "system",
                    "content": policy("initiative", "prompts.activity", str),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "now": local_time(time.time()),
                            "reading": evidence,
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            module="expression",
            output_type="reading_followup",
            correlation_id=source.correlation_id,
            json_mode=True,
        )
        proposed: object = json.loads(output.content)["local_time"]
        if isinstance(proposed, str) and self._llm.can_initiate():
            await self._initiative.create(
                "autonomous", "reading", proposed, "once", "", topic, source, True
            )

    async def _initiative_line(self, record: InitiativeRecord) -> str:
        answer = (
            await self._bus.get_event(record.answer_event_id)
            if record.status is InteractionStatus.ANSWERED and record.answer_event_id
            else None
        )
        return build_initiative_record(
            record.text, record.created_at, record.status, answer
        )

    async def _initiative_candidates(
        self, query: str, records: list[InitiativeRecord]
    ) -> list[InitiativeRecord]:
        normalized = "".join(char for char in query.casefold() if char.isalnum())
        if not normalized or not records:
            return []
        exact = [
            record for record in records
            if "".join(char for char in record.text.casefold() if char.isalnum())
            == normalized
        ]
        limit = policy("expression", "initiative_history.related_candidates", int)
        if self._initiative_embed is None or len(exact) >= limit:
            return exact[:limit]
        exact_ids = {record.id for record in exact}
        minimum = policy("expression", "initiative_history.similarity_threshold", float)
        cache_size = policy(
            "expression", "initiative_history.embedding_cache_size", int
        )
        candidates: list[tuple[float, InitiativeRecord]] = []
        try:
            query_vector = await self._initiative_embed(query)
            for record in records:
                vector = self._initiative_vectors.get(record.text)
                if vector is None:
                    vector = await self._initiative_embed(record.text)
                    self._initiative_vectors[record.text] = vector
                self._initiative_vectors.move_to_end(record.text)
                if len(self._initiative_vectors) > cache_size:
                    self._initiative_vectors.popitem(last=False)
                score = cosine(query_vector, vector)
                if score >= minimum and record.id not in exact_ids:
                    candidates.append((score, record))
        except Exception:
            _LOGGER.exception(
                policy("expression", "initiative_history.embedding_error", str)
            )
        candidates.sort(key=lambda hit: hit[0], reverse=True)
        return [*exact, *(record for _, record in candidates)][:limit]

    async def _initiative_prompt(
        self, records: list[InitiativeRecord], priority: list[InitiativeRecord]
    ) -> tuple[str, set[str]]:
        heading = policy("expression", "initiative_history.heading", str)
        budget = policy("expression", "initiative_history.character_budget", int)
        remaining = budget - len(heading)
        recent = policy("expression", "initiative_history.recent_priority", int)
        lines: dict[str, str] = {}
        for record in [*records[:recent], *priority, *records[recent:]]:
            if record.id in lines:
                continue
            line = await self._initiative_line(record)
            if len(line) + 1 > remaining:
                break
            lines[record.id] = line
            remaining -= len(line) + 1
        if not lines:
            return "", set()
        newest_first = [lines[row.id] for row in records if row.id in lines]
        return "\n".join([heading, *newest_first]), set(lines)

    async def _revisit_older_question(
        self,
        draft: LLMOutput,
        records: list[InitiativeRecord],
        included: set[str],
        system: str,
        user: str,
        correlation_id: str,
    ) -> LLMOutput:
        candidates = await self._initiative_candidates(draft.content, records)
        if not any(record.id not in included for record in candidates):
            return draft
        try:
            comparison = await self._llm.complete(
                [{"role": "system", "content": policy(
                    "expression", "initiative_history.match_system", str,
                )}, {"role": "user", "content": json.dumps({
                    "draft": draft.content,
                    "previous": [{"id": record.id, "text": record.text}
                                 for record in candidates],
                }, ensure_ascii=False)}],
                module="expression", output_type="initiate_chat_match",
                correlation_id=correlation_id, json_mode=True,
            )
            match = json.loads(comparison.content)["same_question_ids"]
            if not isinstance(match, list):
                raise TypeError
            matching_ids = {item for item in cast(list[object], match)
                            if isinstance(item, str)}
        except InitiationSkipped:
            raise
        except Exception:
            _LOGGER.exception(
                policy("expression", "initiative_history.match_error", str)
            )
            return draft
        matched = {record.id for record in candidates} & matching_ids
        latest = next((record for record in records if record.id in matched), None)
        if latest is None or latest.id in included:
            return draft
        guidance = policy("expression", "initiative_history.rewrite", str)
        previous = await self._initiative_line(latest)
        return await self._llm.complete(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
                {"role": "assistant", "content": draft.content},
                {"role": "user", "content": guidance + "\n" + previous},
            ],
            module="expression", output_type="initiate_chat",
            correlation_id=correlation_id,
        )

    async def initiate_chat(
        self,
        desire: ShortTermDesire | None,
        state: CurrentState,
        *,
        scheduled: ScheduledInteraction | None = None,
    ) -> bool:
        """搭话：快通道生成一句开场白。

        无话则发 False（组合根 据此不更新 last_chat_at）。
        """
        if desire is None and scheduled is None:
            raise ValueError(
                "An initiative requires a desire or a scheduled occurrence"
            )
        if desire is not None and self._interaction_store is None:
            return False
        service = self._initiative
        topic = (
            Topic.decode(desire.initiative_ref)
            if desire and desire.initiative_ref
            else None
        )
        enhanced = topic is not None
        if topic is None and scheduled is not None:
            topic = scheduled_topic(scheduled)
        evidence = await service.topic_evidence(topic) if service and topic else None
        if topic is not None and evidence is None:
            return False
        claimed_return = self._claim_pending_return() if scheduled is None else None
        started_at = time.time()
        correlation_id = (
            str(uuid4())
            if desire is None or self._interaction_store is not None
            else desire.id
        )
        description = (
            desire.description
            if desire is not None
            else (scheduled.note if scheduled else "")
        )
        try:
            skill = await self._execution_skill(
                correlation_id,
                description,
                False,
            )
            activity_context = await self._activity_context()
            temporal_context = await self._temporal_context(
                started_at, correlation_id, claimed_return
            )
            system = build_system_prompt(
                self._canon,
                state,
                ask_guidance=self._ask_guidance,
                knowledge_boundary=self._knowledge_boundary,
                temporal_context=temporal_context,
                activity_context=activity_context,
                discussion_fragment=skill.system_fragment if skill else None,
            )
            user = policy(
                "expression", "facade.templates.initiate_chat_text", str
            ).format(
                p0=format_prompt_time(desire.created_at if desire else started_at)
            ) + build_initiate_chat_prompt(description)
            if desire is not None:
                user += policy("desire", "interaction.opening", str).format(
                    p0=_interaction_condition(desire)
                )
            if evidence:
                user += (
                    "\n"
                    + policy("initiative", "prompts.grounding", str)
                    + "\n"
                    + evidence
                )
            if scheduled:
                user += "\n" + policy("initiative", "prompts.scheduled", str) + "\n"
                user += json.dumps(scheduled.result(), ensure_ascii=False)
            records = (
                await self._interaction_store.list_initiatives()
                if self._interaction_store is not None else []
            )
            history, included = await self._initiative_prompt(records, [])
            if scheduled is None and len(included) < len(records):
                related = await self._initiative_candidates(description, records)
                history, included = await self._initiative_prompt(records, related)
            if history:
                system += "\n\n" + history
            simple = bool(
                scheduled
                and scheduled.origin == "user"
                and service
                and (
                    await service.busy()
                    or await self.pending_questions(blocking_only=True)
                    or not self._llm.can_initiate()
                )
            )
            if simple and scheduled is not None:
                if scheduled.action == "reading":
                    body = policy("initiative", "copy.reading_notice", str)
                elif scheduled.action == "continue_chat":
                    body = policy("initiative", "copy.chat_notice", str)
                else:
                    body = policy("initiative", "copy.reminder", str)
                if scheduled.note:
                    body += " " + scheduled.note
            else:
                output = await self._llm.complete(
                    [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    module="expression",
                    output_type="scheduled_interaction"
                    if scheduled
                    else "initiate_chat",
                    correlation_id=correlation_id,
                )
                if (
                    scheduled is None
                    and output.content.strip()
                    and len(included) < len(records)
                ):
                    output = await self._revisit_older_question(
                        output, records, included, system, user, correlation_id
                    )
                await self._evaluator.evaluate(output)
                body = output.content.strip()
            if not body:
                self._release_return_claim(claimed_return)
                return False
            attempt_id = str(uuid4())
            now = time.time()
            if simple and desire is not None:
                return False
            attempt: InteractionAttempt | None = None
            if desire is not None or (
                scheduled is not None and scheduled.origin == "autonomous"
            ):
                attempt = InteractionAttempt(
                    id=attempt_id,
                    kind=InteractionKind.INITIATE_CHAT
                    if desire
                    else InteractionKind.SCHEDULED,
                    source_id=desire.id
                    if desire
                    else scheduled.id
                    if scheduled
                    else correlation_id,
                    correlation_id=correlation_id,
                    text=body,
                    created_at=now,
                    expires_at=now + self._config.chat_ignore_timeout,
                )
            event = internal_text_event(EventType.INITIATE_CHAT, body, correlation_id)
            if attempt is not None:
                event.content.update(
                    attempt_id=attempt.id, expires_at=attempt.expires_at
                )
            if desire is not None:
                event.content.update(desire_id=desire.id, is_question=is_question(body))
            if scheduled is not None:
                event.content.update(
                    schedule_id=scheduled.id, scheduled_due_at=scheduled.due_at
                )
            event.content["initiative_origin"] = (
                scheduled.origin if scheduled else "desire"
            )
            if topic is not None:
                event.content.update(
                    book_id=topic.book_id,
                    paragraph_index=topic.paragraph,
                    topic_event_id=topic.event_id,
                )
            await self._commit_attempt_events(
                attempt,
                [event],
                claimed_return,
                scheduled=scheduled,
                topic=topic,
                enhanced=enhanced,
            )
            self._history.append(
                Message(
                    role="nyx",
                    content=body,
                    timestamp=event.timestamp,
                    event_id=event.id,
                    activity_id=(
                        activity_context.current.id
                        if activity_context.current is not None
                        else None
                    ),
                    activity_type=(
                        activity_context.current.type
                        if activity_context.current is not None
                        else None
                    ),
                    activity_summary=(
                        activity_summary(activity_context.current)
                        if activity_context.current is not None
                        else None
                    ),
                )
            )
            return True
        except InitiationSkipped:
            self._release_return_claim(claimed_return)
            return False
        except BaseException:
            self._release_return_claim(claimed_return)
            raise

    async def send_plan_nudge(self, nudge: PlanNudge) -> bool:
        if self._initiative is None or self._interaction_store is None:
            raise RuntimeError("Plan nudges require durable expression storage")
        body = nudge.text()
        correlation_id = f"{PLAN_NUDGE_ORIGIN}:{uuid4()}"
        event = internal_text_event(EventType.INITIATE_CHAT, body, correlation_id)
        event.content.update(initiative_origin=PLAN_NUDGE_ORIGIN, plan_id=nudge.plan.id)
        try:
            await self._commit_attempt_events(None, [event], plan_nudge=nudge)
        except InitiationSkipped:
            return False
        self.record_proactive_turn(body, event=event)
        return True

    def record_proactive_turn(self, text: str, *, event: Event | None = None) -> None:
        """把 Nyx 主动产出（读书提问/联想）追加进会话历史，供后续 reply() 引用。"""
        self._history.append(
            Message(
                role="nyx",
                content=text,
                timestamp=event.timestamp if event else time.time(),
                event_id=event.id if event else None,
            )
        )

    async def mutter(self, state: CurrentState, correlation_id: str) -> None:
        """碎碎念：空闲 + 随机命中才发；低频走 LLM 即兴（走神），否则模板填空。
        无话可说 / 近期说过同一句则不发。"""
        if state.current_activity is not None:
            return  # 忙，不碎碎念
        if random.random() >= _MUTTER_RATE:
            return
        claimed_return: dict[str, float] | None = None
        try:
            activity_context = await self._activity_context()
            if random.random() < _LLM_MUTTER_RATE:
                claimed_return = self._claim_pending_return()
                temporal_context = await self._temporal_context(
                    time.time(), correlation_id, claimed_return
                )
                text = await self._mutter_wander(
                    state, correlation_id, temporal_context, activity_context
                )
                if text is None:
                    self._release_return_claim(claimed_return)
                    claimed_return = None
            else:
                text = None
            if text is None:  # 没走 LLM，或 LLM 即兴空 → 回退模板
                category = pick_mutter_category(random.random())
                if category is None:
                    return
                text = await self._mutter_text(category, state)
            if text is None or text in self._mutter_seen:
                self._release_return_claim(claimed_return)
                return
            if not self._llm.can_initiate():
                return
            event = internal_text_event(EventType.MUTTER, text, correlation_id)
            try:
                await self._bus.publish(event)
            except BaseException as error:
                try:
                    committed = await self._bus.is_durable(event.id)
                except Exception:
                    raise error
                if committed:
                    self._mutter_seen.append(text)
                    self._finish_return_claim(claimed_return)
                raise
            self._mutter_seen.append(text)
            self._finish_return_claim(claimed_return)
        except InitiationSkipped:
            self._release_return_claim(claimed_return)
        except BaseException:
            self._release_return_claim(claimed_return)
            raise

    async def _mutter_wander(
        self,
        state: CurrentState,
        correlation_id: str,
        temporal_context: str,
        activity_context: ActivityContext,
    ) -> str | None:
        """LLM 即兴碎碎念（低频走神）：一句自然口语，可停顿/离题；空则回退模板。"""
        system = build_system_prompt(
            self._canon,
            state,
            knowledge_boundary=self._knowledge_boundary,
            temporal_context=temporal_context,
            activity_context=activity_context,
            allow_wander=True,
        )
        user = MUTTER_WANDER_TASK
        output = await self._llm.complete(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            module="expression",
            output_type="mutter_wander",
            correlation_id=correlation_id,
        )
        await self._evaluator.evaluate(output)
        return output.content.strip() or None

    async def _mutter_text(
        self, category: MutterCategory, state: CurrentState
    ) -> str | None:
        """按类取最近「具体内容」填空；该类无数据返回 None。"""
        subject: str | None
        if category is MutterCategory.ACTIVITY:
            results = await self._activity.get_results(limit=1)
            if not results:
                return None
            subject = activity_subject(
                results[0].type, results[0].progress.get("result", {})
            )
        elif category is MutterCategory.MEMORY:
            mems = await self._memory.list_memories(limit=1)
            if not mems:
                return None
            subject = clean_fragment(mems[0].content or mems[0].summary or "")
        elif category is MutterCategory.DESIRE:
            if not state.active_desires:
                return None
            subject = state.active_desires[0].description.strip()
        else:  # USER
            profile = await self._memory.list_memories(
                kind=MemoryKind.USER_PROFILE, limit=1
            )
            if not profile:
                return None
            subject = clean_fragment(profile[0].content or profile[0].summary or "")
        if not subject:
            return None
        template = pick_mutter_template(category, random.random())
        if template is None:
            return None
        return template.format(subject=subject)

    async def check_timeouts(self, now: float) -> None:
        """Release deadlines without settling an unanswered proactive goal."""
        store = self._interaction_store
        if store is not None:
            while True:
                async with store.db.transaction():
                    attempt = await store.claim_expired(now)
                    if attempt is None or not await store.finish_expired(attempt.id):
                        return
                    if attempt.kind is InteractionKind.INITIATE_CHAT:
                        await self._desire.await_late_reply_in_transaction(
                            attempt.source_id
                        )
        if self._waiting_user and now - self._ask_at >= self._config.ask_timeout:
            self._waiting_user = False
            self._ask_cid = None


def _wait_ended(attempt: InteractionAttempt, reply_at: float) -> bool:
    return attempt.status is InteractionStatus.EXPIRED or (
        attempt.paused_at is None and attempt.expires_at <= reply_at
    )


def _interaction_condition(desire: ShortTermDesire) -> str:
    """Legacy goals use the desire's original description as the criterion."""
    if desire.goal is not None and desire.goal.completion_condition is not None:
        return desire.goal.completion_condition
    return desire.description


def _ask_event(
    text: str,
    attempt_id: str,
    correlation_id: str,
    kind: InteractionKind,
    expires_at: float | None,
):
    event = internal_text_event(EventType.ASK, text, correlation_id)
    event.content["attempt_id"] = attempt_id
    event.content["kind"] = kind.value
    if expires_at is not None:
        event.content["expires_at"] = expires_at
    return event
