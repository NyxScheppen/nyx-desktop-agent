"""Two origins, one durable research execution and settlement path."""

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any, cast
from uuid import uuid4

from nyx.behavior.context import behavior_context, tool_execution_id
from nyx.behavior.service import BehaviorService
from nyx.behavior.store import BehaviorStore, SkillStore, skill_snapshot
from nyx.config import ExplorationConfig
from nyx.db import DATABASE_ERRORS
from nyx.enums import ActivityStatus, ActivityType, EventType
from nyx.eval.evaluator import Evaluator
from nyx.events.event import internal_event
from nyx.llm.client import LlmClient
from nyx.memory.facade import MemoryFacade
from nyx.policy import policy
from nyx.research.engine import (
    ResearchEngine,
    ResearchScopeTimeout,
    ResearchWaiting,
    question_key,
)
from nyx.tools.registry import ToolRegistry
from nyx.types import Activity

_LOGGER = logging.getLogger(__name__)


def _chat_question_text(runs: list[dict[str, Any]]) -> str:
    topics: dict[str, str] = {}
    seen: set[str] = set()
    for run in runs:
        checkpoint = run["activity"]["progress"]["exploration"]
        topic = (checkpoint.get("initial_question") or run["question"]).strip()
        question = checkpoint["waiting_question"].strip()
        key = question_key(topic if checkpoint.get("waiting_fallback") else question)
        if key not in seen:
            seen.add(key)
            topics.setdefault(topic, question)
    if len(topics) == 1:
        topic, question = next(iter(topics.items()))
        return policy("research", "service.copy.chat_question", str).format(
            p0=topic, p1=question
        )
    item = policy("research", "service.copy.chat_question_item", str)
    sections = "\n\n".join(
        item.format(p0=topic, p1=question) for topic, question in topics.items()
    )
    return policy("research", "service.copy.chat_question_multiple", str).format(
        p0=sections
    )


class _RunCheckpointStore:
    """The shared engine's progress sink, independent of activity/chat cleanup."""

    def __init__(self, service: "ResearchService", record: dict[str, Any]) -> None:
        self.service, self.record = service, record

    async def update(self, activity: Activity) -> None:
        if self.service.cancellation_requested(self.record["id"]):
            self.record["cancel_requested"] = True
        self.record["activity"] = asdict(activity)
        checkpoint = activity.progress["exploration"]
        self.record["status"] = checkpoint["state"]
        await self.service.store.save("research_run", self.record)


class ResearchService:
    def __init__(
        self,
        store: BehaviorStore,
        skills: SkillStore,
        behavior: BehaviorService,
        memory: MemoryFacade,
        tools: ToolRegistry,
        llm: LlmClient,
        evaluator: Evaluator,
        config: ExplorationConfig,
        canon: str,
        fetch_source: Callable[..., Awaitable[dict[str, Any]]] | None,
    ) -> None:
        self.store, self.skills, self.behavior = store, skills, behavior
        self.memory, self.tools, self.llm = memory, tools, llm
        self.evaluator, self.config, self.canon = evaluator, config, canon
        self.fetch_source = fetch_source
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancel_requested: set[str] = set()
        self.question_sync_lock = asyncio.Lock()
        self.publish_chat_questions: Callable[[], Awaitable[None]] | None = None
        self.resume_activity: (
            Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None
        ) = None

    def cancellation_requested(self, run_id: str) -> bool:
        return run_id in self._cancel_requested

    async def _previous_clarifications(
        self,
        activity: Activity,
        run_id: str,
    ) -> list[dict[str, str]]:
        records = await self.store.list_records(
            "research_run", policy("research", "service.history_limit", int)
        )
        scope: dict[str, Any] = activity.progress.get("research_scope") or {}
        question = activity.progress["exploration"].get(
            "initial_question"
        ) or scope.get("topic", activity.progress.get("intent", ""))
        topic = scope.get("topic")
        topic_key = question_key(topic) if isinstance(topic, str) else ""
        parent_long_term_id = activity.progress.get("parent_long_term_id")
        title_pattern = policy(
            "research", "service.question_source_pattern", re.Pattern[str],
        )
        sources = {
            question_key(title) for title in title_pattern.findall(question)
        }
        limit = policy(
            "research", "service.parameters.run_previous_research_chars_or_items", int
        )
        chars = policy("research", "engine.context.history_chars", int)
        history: list[dict[str, str]] = []
        for record in records:
            if record["id"] == run_id or record["origin"] != "desire":
                continue
            previous = record.get("activity", {}).get("progress", {})
            previous_question = str(record.get("question", ""))
            same_question = question_key(previous_question) == question_key(question)
            checkpoint = previous.get("exploration", {})
            actions = checkpoint.get("actions", [])
            for item in reversed(actions):
                if item.get("name") != "user_answer":
                    continue
                answered_question = str(item.get("question", ""))
                answer = item["text"]
                previous_sources = {
                    question_key(title)
                    for title in title_pattern.findall(
                        previous_question + answered_question
                    )
                }
                same_source = bool(sources & previous_sources) if (
                    sources or previous_sources
                ) else (
                    parent_long_term_id is not None
                    and previous.get("parent_long_term_id") == parent_long_term_id
                )
                related_entity = bool(topic_key) and same_source and topic_key in (
                    question_key(previous_question + answered_question + answer)
                )
                if not same_question and not related_entity:
                    continue
                history.append(
                    {
                        "run_id": record["id"],
                        "topic_key": question_key(previous_question),
                        "topic": previous_question[:chars],
                        "question": answered_question[:chars],
                        "answer": answer[:chars],
                        "relevance": (
                            "same_question" if same_question else "same_entity"
                        ),
                    }
                )
            if (
                same_question
                and record["status"] == "waiting_user"
                and not record.get("cancel_requested")
            ):
                history.append(
                    {
                        "run_id": record["id"],
                        "topic_key": question_key(record["question"]),
                        "topic": record["question"][:chars],
                        "question": checkpoint["waiting_question"][:chars],
                        "source": checkpoint.get("waiting_source", "")[:chars],
                        "relevance": "same_question",
                    }
                )
        return history[:limit]

    async def chat_questions(self) -> dict[str, tuple[str, str]]:
        """Share a chat prompt only for the same source and evidence request."""
        groups: dict[str, list[dict[str, Any]]] = {}
        by_gap: dict[tuple[str, str], str] = {}
        used_attempt_ids: set[str] = set()
        title_pattern = policy(
            "research", "service.question_source_pattern", re.Pattern[str],
        )
        async with self.store.db.transaction(write=True):
            for record in await self.store.autonomous_research("waiting_user"):
                if record.get("cancel_requested") or record["id"] in self._tasks:
                    continue
                checkpoint = record["activity"]["progress"]["exploration"]
                question = checkpoint["waiting_question"]
                titles = (
                    title_pattern.findall(question)
                    or title_pattern.findall(record["question"])
                )
                source = checkpoint.get("waiting_source") or (
                    record["question"]
                    if checkpoint.get("waiting_fallback")
                    else question
                )
                if titles:
                    source = titles[0]
                key = (
                    question_key(source) or question_key(record["question"]),
                    question_key(question),
                )
                attempt_id = by_gap.get(key)
                if attempt_id is None:
                    existing_attempt_id = record.get("chat_attempt_id")
                    attempt_id = (
                        existing_attempt_id
                        if (
                            isinstance(existing_attempt_id, str)
                            and existing_attempt_id not in used_attempt_ids
                        )
                        else str(uuid4())
                    )
                    by_gap[key] = attempt_id
                    used_attempt_ids.add(attempt_id)
                groups.setdefault(attempt_id, []).append(record)
                if record.get("chat_attempt_id") != attempt_id:
                    record["chat_attempt_id"] = attempt_id
                    await self.store.save("research_run", record)
        return {
            attempt_id: (_chat_question_text(runs), runs[0]["id"])
            for attempt_id, runs in groups.items()
        }

    async def chat_question_texts(self) -> dict[str, str]:
        """Render open questions from their bound runs, including legacy chat events."""
        groups: dict[str, list[dict[str, Any]]] = {}
        for run in await self.store.autonomous_research("waiting_user"):
            attempt_id = run.get("chat_attempt_id")
            if isinstance(attempt_id, str) and not run.get("cancel_requested"):
                groups.setdefault(attempt_id, []).append(run)
        return {
            attempt_id: _chat_question_text(runs) for attempt_id, runs in groups.items()
        }

    async def accept_chat_answer(self, attempt_id: str, answer: str) -> bool:
        """Save the reply to every still-waiting run linked to this question."""
        accepted = False
        for record in await self.store.autonomous_research("waiting_user"):
            if (
                record.get("chat_attempt_id") == attempt_id
                and not record.get("cancel_requested")
            ):
                await self._record_answer(record, answer, from_chat=True)
                accepted = True
        return accepted

    async def _record_answer(
        self, record: dict[str, Any], answer: str, *, from_chat: bool = False,
    ) -> None:
        checkpoint = record["activity"]["progress"]["exploration"]
        checkpoint["actions"].append(
            {
                "name": "user_answer",
                "text": answer,
                "question": checkpoint.pop("waiting_question"),
                "status": "success",
                "ok": True,
                "completed_at": time.time(),
            }
        )
        checkpoint.pop("waiting_source", None)
        if checkpoint.pop("waiting_fallback", False):
            # The reply opens one new search phase with the existing evidence intact.
            checkpoint.update(steps=0, searches=0, elapsed_seconds=0, tokens=0)
            checkpoint.update(summary_done=False, judged=None, stop_reason="")
        checkpoint["state"] = "deciding"
        checkpoint["question"] += (
            policy("research", "service.copy.resume_text_3", str) + answer
        )
        record.pop("chat_attempt_id", None)
        record["status"] = "paused" if from_chat else "deciding"
        if from_chat:
            record["resume_requested_at"] = time.time()
        await self.store.save("research_run", record)

    async def recover(self) -> None:
        """Expose abandoned workers as resumable; never silently restart research."""
        async with self.store.db.transaction():
            cursor = await self.store.db.conn.execute(
                "SELECT id FROM research_run WHERE status NOT IN "
                "('failed','cancelled','waiting_user','paused','uncertain')"
            )
            for row in await cursor.fetchall():
                record = await self.store.get("research_run", row["id"])
                if record is not None and not record.get("settled"):
                    record.update(status="paused", interrupted_at=time.time())
                    await self.store.save("research_run", record)

    async def deep_research(
        self,
        query: str,
        run_id: str | None = None,
        answer: str | None = None,
    ) -> dict[str, Any]:
        context = behavior_context.get() or {}
        correlation_id = str(
            context.get("correlation_id")
            or tool_execution_id.get()
            or hashlib.sha256(query.encode()).hexdigest()
        )
        key = tool_execution_id.get() or f"{correlation_id}:{query}"
        if run_id is None:
            run_id = "research:" + hashlib.sha256(key.encode()).hexdigest()
            result = await self.run(run_id, query, "dialogue", correlation_id)
        else:
            result = await self.resume(run_id, answer)
        compact: dict[str, Any] = {
            "run_id": run_id,
            "status": result.get("status", result.get("outcome")),
            "summary": str(result.get("summary", ""))[
                : policy(
                    "research",
                    "service.parameters.deep_research_summary_chars_or_items",
                    int,
                )
            ],
        }
        if result.get("error"):
            compact["error"] = str(result["error"])[
                : policy(
                    "research",
                    "service.parameters.deep_research_compact_error_chars_or_items",
                    int,
                )
            ]
        if result.get("question"):
            compact["question"] = result["question"]
        compact["report"] = result.get("report", [])
        return compact

    async def run_activity(
        self,
        activity: Activity,
        notify: Callable[[Activity], Awaitable[None]],
    ) -> dict[str, Any]:
        question = str(
            activity.progress.get("intent")
            or activity.progress.get("description")
            or activity.id
        )
        cid = str(activity.progress.get("correlation_id") or activity.id)
        return await self.run(
            f"research:activity:{activity.id}",
            question,
            "desire",
            cid,
            activity=activity,
            notify=notify,
        )

    async def run(
        self,
        run_id: str,
        question: str,
        origin: str,
        correlation_id: str,
        *,
        activity: Activity | None = None,
        notify: Callable[[Activity], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        lock = self._locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            task = asyncio.current_task()
            if task is not None:
                self._tasks[run_id] = task
            try:
                return await self._run(
                    run_id, question, origin, correlation_id, activity, notify
                )
            except DATABASE_ERRORS as error:
                durable = await self.store.get("research_run", run_id)
                if durable is None:
                    raise
                if durable.get("settled"):
                    return cast(dict[str, Any], durable["result"])
                durable.update(
                    status="uncertain", last_error=f"{type(error).__name__}: {error}"
                )
                await self.store.save("research_run", durable)
                return {
                    "run_id": run_id,
                    "status": "uncertain",
                    "error": str(error),
                    "summary": policy("research", "service.copy.run_text_6", str),
                }
            finally:
                self._tasks.pop(run_id, None)

    async def _run(
        self,
        run_id: str,
        question: str,
        origin: str,
        correlation_id: str,
        activity: Activity | None,
        notify: Callable[[Activity], Awaitable[None]] | None,
    ) -> dict[str, Any]:
        record = await self.store.get("research_run", run_id)
        if record is None:
            inherited = (behavior_context.get() or {}).get("skill_snapshot_raw")
            snapshot = (
                inherited
                if inherited and inherited["name"] == "discussion"
                else skill_snapshot(await self.skills.load("discussion"))
            )
            lessons = await self.memory.search_behavior_experiences(
                question,
                "discussion",
            )
            strategies = [
                item.content.split(
                    policy("research", "service.copy.run_text_9", str), 1
                )[0][
                    : policy(
                        "research",
                        "service.parameters.run_strategies_chars_or_items",
                        int,
                    )
                ]
                for item in lessons[
                    : policy(
                        "research",
                        "service.parameters.run_strategies_chars_or_items_2",
                        int,
                    )
                ]
            ]
            history = await self.store.list_records(
                "research_run", policy("research", "service.history_limit", int)
            )
            scope = activity.progress.get("research_scope") if activity else None
            seen_questions = {question}
            previous_research: list[dict[str, str]] = []
            history_chars = policy("research", "engine.context.history_chars", int)
            history_limit = policy(
                "research", "service.parameters.run_previous_research_chars_or_items",
                int,
            )
            for item in history:
                prior_result = cast(dict[str, Any], item.get("result") or {})
                prior_question = item["question"]
                prior_scope = item["activity"]["progress"].get("research_scope")
                if (
                    prior_question in seen_questions
                    or prior_scope != scope
                    or not prior_result.get("core_discovery")
                ):
                    continue
                seen_questions.add(prior_question)
                previous_research.append({
                    "question": prior_question[:history_chars],
                    "conclusion": prior_result["core_discovery"][:history_chars],
                })
                if len(previous_research) >= history_limit:
                    break
            initial_progress: dict[str, Any] = (
                dict(activity.progress) if activity else {"intent": question}
            )
            checkpoint: dict[str, Any] = dict(initial_progress.get("exploration") or {})
            checkpoint.update(
                skill_fragment=snapshot["system_fragment"],
                require_citations=True,
                strategy_lessons=list(dict.fromkeys(strategies))[
                    : policy(
                        "research",
                        "service.parameters.run_strategy_lessons_chars_or_items",
                        int,
                    )
                ],
                previous_research=previous_research,
            )
            initial_progress.update(
                exploration=checkpoint, correlation_id=correlation_id
            )
            if activity is None:
                activity = Activity(
                    run_id,
                    ActivityType.FREE_EXPLORATION,
                    "research",
                    ActivityStatus.RUNNING,
                    initial_progress,
                    time.time(),
                )
            else:
                activity.progress = initial_progress
            record = {
                "id": run_id,
                "origin": origin,
                "correlation_id": correlation_id,
                "status": "deciding",
                "created_at": time.time(),
                "question": question,
                "skill_snapshot_raw": snapshot,
                "activity": asdict(activity),
            }
            await self.store.save("research_run", record, insert_only=True)
            _LOGGER.info(
                policy("research", "service.copy.run_text", str), run_id, origin
            )
        saved_activity = cast(dict[str, Any], record["activity"])
        if activity is None:
            activity = Activity(
                saved_activity["id"],
                ActivityType(saved_activity["type"]),
                saved_activity["schedule_block_id"],
                ActivityStatus(saved_activity["status"]),
                saved_activity["progress"],
                saved_activity["started_at"],
                saved_activity.get("ended_at"),
            )
        else:
            activity.progress = saved_activity["progress"]
        if record.get("settled"):
            if notify:
                await notify(activity)
            return cast(dict[str, Any], record["result"])

        async def progress(current: Activity) -> None:
            # Persistence precedes notification. SSE failures cannot rewrite results.
            try:
                await self.behavior.bus.publish(
                    internal_event(
                        EventType.RESEARCH_PROGRESS,
                        {
                            "run_id": run_id,
                            "status": record["status"],
                            "correlation_id": correlation_id,
                        },
                        correlation_id,
                    )
                )
                if notify:
                    await notify(current)
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception(
                    policy("research", "service.copy.progress_text", str), run_id
                )

        if record.get("cancel_requested"):
            record["status"] = "cancelled"
            return await self._settle(
                record,
                activity,
                {
                    "error": policy("research", "service.copy.run_text_3", str),
                    "outcome": "cancelled",
                    "summary": policy("research", "service.copy.run_text_4", str),
                },
            )

        if origin == "dialogue" and not self.config.web_enabled:
            record["status"] = "failed"
            return await self._settle(
                record,
                activity,
                {
                    "outcome": "failed",
                    "error": policy("research", "service.copy.run_text_7", str),
                    "summary": policy("research", "service.copy.run_text_8", str),
                    "report": [],
                },
            )

        checkpoint = activity.progress["exploration"]
        checkpoint["autonomous"] = origin == "desire"
        if checkpoint["autonomous"]:
            checkpoint["previous_clarifications"] = await self._previous_clarifications(
                activity,
                run_id,
            )
        engine = ResearchEngine(
            self.llm,
            self.evaluator,
            self.tools,
            _RunCheckpointStore(self, record),
            self.memory,
            self.config,
            self.canon,
            fetch_source=self.fetch_source,
            notify_progress=progress,
        )
        paused_checkpoint = activity.progress.get("exploration", {})
        if paused_checkpoint.pop("pause_reason", None) in ("provider", "scope_timeout"):
            record.pop("last_error", None)
        try:
            result = await engine.run(activity)
            record["status"] = "completed"
        except ResearchWaiting as waiting:
            record["status"] = "waiting_user"
            record.pop("resume_requested_at", None)
            await self.store.save("research_run", record)
            await progress(activity)
            return {
                "run_id": run_id,
                "status": "waiting_user",
                "question": str(waiting),
                "notice": policy("research", "service.copy.run_text_2", str),
            }
        except ResearchScopeTimeout as error:
            activity.progress["exploration"]["pause_reason"] = "scope_timeout"
            record.update(
                status="paused", last_error=str(error), activity=asdict(activity)
            )
            if origin == "desire":
                record["resume_requested_at"] = time.time() + policy(
                    "research", "engine.scope_retry_delay_seconds", float
                )
            await self.store.save("research_run", record)
            await progress(activity)
            return {"run_id": run_id, "status": "paused"}
        except asyncio.CancelledError:
            if run_id not in self._cancel_requested:
                record["status"] = "paused"
                await self.store.save("research_run", record)
                raise
            record["status"] = "cancelled"
            result = {
                "error": policy("research", "service.copy.run_text_3", str),
                "outcome": "cancelled",
                "summary": policy("research", "service.copy.run_text_4", str),
            }
        except DATABASE_ERRORS:
            raise
        except Exception as error:
            checkpoint = activity.progress["exploration"]
            if checkpoint.get("pause_reason") == "provider":
                record.pop("resume_requested_at", None)
                record.update(
                    status="paused",
                    last_error=policy("research", "engine.copy.provider_paused", str),
                )
                await self.store.save("research_run", record)
                await progress(activity)
                return {"run_id": run_id, "status": "paused"}
            record["status"] = "failed"
            result = {
                "error": str(error) or type(error).__name__,
                "outcome": "failed",
                "summary": policy("research", "service.copy.run_text_5", str),
                "actions": activity.progress.get("exploration", {}).get("actions", []),
            }
        record.pop("resume_requested_at", None)
        result = await self._settle(record, activity, result)
        await progress(activity)
        return result

    async def _settle(
        self,
        record: dict[str, Any],
        activity: Activity,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        checkpoint = activity.progress.get("exploration", {})
        record.update(
            result={**result, "run_id": record["id"], "status": record["status"]},
            finished_at=time.time(),
        )
        originals = {
            "run_id": record["id"],
            "occurred_at": record["created_at"],
            "signal_ids": [record["id"]],
            "trigger_type": "research_outcome",
            "topic_raw": record["question"],
            "execution_status": record["status"],
            "actions_raw": checkpoint.get("actions", []),
            "result_raw": result,
            "source_excerpts_raw": checkpoint.get("source_receipts", []),
            "node_trace_raw": checkpoint.get("node_trace", []),
            "unresolved_questions": checkpoint.get("unresolved_questions", []),
            "skill_snapshot_raw": record["skill_snapshot_raw"],
            "evidence_ids": ["run", "actions", "result", "skill"],
        }
        async with self.store.db.transaction():
            event = await self.behavior.submit(
                record["id"],
                "discussion",
                originals,
                record["correlation_id"],
                in_transaction=True,
            )
            record["settled"] = True
            await self.store.save("research_run", record)
        await self.behavior.bus.announce_committed(event)
        _LOGGER.info(
            policy("research", "service.copy.settle_text", str),
            record["id"],
            record["status"],
        )
        return cast(dict[str, Any], record["result"])

    async def resume(self, run_id: str, answer: str | None = None) -> dict[str, Any]:
        if run_id in self._tasks:
            raise ValueError(policy("research", "service.copy.resume_text", str))
        lock = self._locks.setdefault(run_id, asyncio.Lock())
        async with lock, self.store.db.transaction(write=True):
            record = await self.store.get("research_run", run_id)
            if record is None:
                raise ValueError(policy("research", "service.copy.resume_text_2", str))
            if record.get("settled"):
                return cast(dict[str, Any], record["result"])
            if record["status"] == "waiting_user":
                if not answer or not answer.strip():
                    raise ValueError(
                        policy("research", "service.copy.resume_text_4", str)
                    )
                await self._record_answer(record, answer)
        if record["origin"] == "desire" and self.resume_activity is not None:
            return await self.resume_activity(record)
        return await self.run(
            run_id, record["question"], record["origin"], record["correlation_id"]
        )

    async def cancel(self, run_id: str) -> dict[str, Any]:
        async with self.store.db.transaction():
            record = await self.store.get("research_run", run_id)
            if record is None:
                raise ValueError(policy("research", "service.copy.resume_text_2", str))
            if record.get("settled"):
                return cast(dict[str, Any], record["result"])
            self._cancel_requested.add(run_id)
            record["cancel_requested"] = True
            await self.store.save("research_run", record)
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
            done, _ = await asyncio.wait(
                {task},
                timeout=policy("research", "service.parameters.cancel_timeout", int),
            )
            if not done:
                return {"run_id": run_id, "status": "cancel_requested"}
            # Retrieve exceptions; the owning caller still receives its own result.
            if not task.cancelled():
                task.exception()
        latest = await self.store.get("research_run", run_id)
        if latest is not None and latest.get("settled"):
            return cast(dict[str, Any], latest["result"])
        return await self.run(
            run_id, record["question"], record["origin"], record["correlation_id"]
        )
