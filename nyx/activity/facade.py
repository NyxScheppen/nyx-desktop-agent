import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from typing import Any, cast
from urllib.parse import urlsplit

from nyx.activity import creation as _creation
from nyx.activity import lifecycle as _activity_lifecycle
from nyx.activity import paths as _activity_paths
from nyx.activity.browser_survey import run_browser_survey
from nyx.activity.llm_result import parse_activity_result as _parse_activity_result
from nyx.activity.observe import build_observation_summary
from nyx.activity.starter import ActivityStarter, best_book_match, schedule_block_id
from nyx.activity.store import ActivityStore
from nyx.behavior.store import SkillStore, skill_snapshot
from nyx.config import ActivityConfig, ExplorationConfig
from nyx.desire.facade import DesireFacade
from nyx.enums import (
    ActivityStatus,
    ActivityType,
    AssignedTaskStatus,
    AssignedTaskType,
    EventType,
    MemoryKind,
    TickType,
)
from nyx.eval.evaluator import Evaluator
from nyx.events.bus import EventBus
from nyx.events.event import internal_event
from nyx.llm.client import LlmClient
from nyx.memory.facade import MemoryFacade, build_source_topic
from nyx.policy import policy
from nyx.research.service import ResearchService
from nyx.timezone import USER_TIMEZONE
from nyx.tools.registry import ToolRegistry
from nyx.types import (
    Activity,
    AssignedTask,
    Book,
    CreationAnnotation,
    CurrentState,
    Event,
    ReadingProgress,
    ShortTermDesire,
)

_creation_form = _creation.creation_form
_build_creation_plan_context = _creation.build_creation_plan_context
_build_creation_plan_system = _creation.build_creation_plan_system
_build_creation_context = _creation.build_creation_context
_build_creation_system = _creation.build_creation_system
_parse_creation_plan = _creation.parse_creation_plan
_creation_output_path = _activity_paths.creation_output_path
_correlation_id = _activity_lifecycle.correlation_id
_goal_met = _activity_lifecycle.goal_met
_path_hash_suffix = _activity_paths.path_hash_suffix
_sanitize_filename = _activity_paths.sanitize_filename

_logger = logging.getLogger(__name__)


class WebTasksDisabledError(ValueError):
    """Explicit web tasks are unavailable while networking is disabled."""


def _day_start(now: float) -> float:
    """Return the Unix timestamp for midnight in the system local timezone."""
    local_now = datetime.fromtimestamp(now, USER_TIMEZONE)
    return local_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _creation_checkpoint(activity: Activity) -> dict[str, Any]:
    raw = activity.progress.get("creation")
    if isinstance(raw, dict):
        checkpoint = cast(dict[str, Any], raw)
    else:
        checkpoint = {}
    return {
        "style": checkpoint.get("style"),
        "outline": checkpoint.get("outline"),
        "development": checkpoint.get("development"),
        "mode": checkpoint.get("mode"),
        "parent_id": checkpoint.get("parent_id"),
        "parent_title": checkpoint.get("parent_title"),
        "reading_source": checkpoint.get("reading_source"),
        "synopsis": checkpoint.get("synopsis"),
        "theme": checkpoint.get("theme"),
        "form": checkpoint.get("form"),
        "form_label": checkpoint.get("form_label"),
        "skill_name": checkpoint.get("skill_name"),
        "skill_version": checkpoint.get("skill_version"),
        "skill_snapshot_raw": checkpoint.get("skill_snapshot_raw"),
        "llm_done": bool(checkpoint.get("llm_done")),
        "title": checkpoint.get("title"),
        "content": checkpoint.get("content"),
        "file_written": bool(checkpoint.get("file_written")),
        "path": checkpoint.get("path"),
    }


_schedule_block_id = schedule_block_id


class ActivityFacade:
    """活动模块门面：消费欲望 → 选活动 → 后台执行 → 完成/打断 → 发布事件。

    依赖注入解环：不持有 InnerLifeFacade，注入 get_state 回调
    （组合根绑 inner_life.get_state）。
    """

    def __init__(
        self,
        store: ActivityStore,
        bus: EventBus,
        llm: LlmClient,
        evaluator: Evaluator,
        tools: ToolRegistry,
        desire: DesireFacade,
        memory: MemoryFacade,
        get_state: Callable[[], Awaitable[CurrentState]],
        get_observation: Callable[[], Awaitable[dict[str, str]]],
        config: ActivityConfig,
        exploration_config: ExplorationConfig,
        canon: str,
        list_reader_books: Callable[[], Awaitable[list[Book]]] | None = None,
        read_reader_book: (
            Callable[[str, int | None, str], Awaitable[dict[str, Any]]] | None
        ) = None,
        get_reader_book: Callable[[str], Awaitable[Book]] | None = None,
        get_reader_progress: (
            Callable[[str], Awaitable[ReadingProgress]] | None
        ) = None,
        *,
        fetch_source: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        can_observe: Callable[[], bool] | None = None,
        skill_store: SkillStore,
        recent_reading: Callable[[], Awaitable[list[dict[str, str]]]] | None = None,
    ) -> None:
        self._store = store
        self._bus = bus
        self._llm = llm
        self._evaluator = evaluator
        self._tools = tools
        self._desire = desire
        self._memory = memory
        self._get_state = get_state
        self._get_observation = get_observation
        self._can_observe = can_observe
        self._skill_store = skill_store
        self._recent_reading = recent_reading
        self._config = config
        self._canon = canon
        self._read_reader_book = read_reader_book
        self._list_reader_books = list_reader_books
        self._get_reader_book = get_reader_book
        self._get_reader_progress = get_reader_progress
        self._web_enabled = exploration_config.web_enabled
        self._fetch_source = fetch_source
        self.research: ResearchService | None = None
        self._lifecycle = _activity_lifecycle.ActivityLifecycle(
            store, bus, desire, config
        )
        self._starter = ActivityStarter(
            store,
            desire,
            get_state,
            self._execute,
            config,
            exploration_config,
            time.time,
            self._lifecycle.start,
            list_reader_books,
            can_observe=can_observe,
        )
        self._task: asyncio.Task[None] | None = None
        self._start_lock = asyncio.Lock()
        self._quiescing = False

    async def _save_research_progress(self, activity: Activity) -> None:
        await self._store.update(activity)
        await self._publish_progress(activity)

    async def finish_cancelled_research(self, run_id: str) -> None:
        if self.research is None:
            return
        record = await self.research.store.get("research_run", run_id)
        if record is None or record["origin"] != "desire":
            return
        activity = await self._store.get(record["activity"]["id"])
        if activity is None or activity.status in {
            ActivityStatus.COMPLETED,
            ActivityStatus.ABANDONED,
        }:
            return
        async with self._store.db.transaction():
            activity.status = ActivityStatus.ABANDONED
            activity.ended_at = time.time()
            activity.progress["result"] = record["result"]
            await self._store.update(activity)
            desire_id = activity.progress.get("desire_id")
            if isinstance(desire_id, str):
                await self._desire.mark_suppressed(desire_id)
        await self._publish_progress(activity)

    async def resume_research_activity(
        self,
        record: dict[str, Any],
        *,
        wait: bool = True,
    ) -> dict[str, Any]:
        async with self._start_lock:
            if (
                self._quiescing
                or (self._task is not None and not self._task.done())
                or await self.get_current() is not None
            ):
                if not wait:
                    return {"run_id": record["id"], "status": "paused"}
                raise ValueError(
                    policy("activity", "facade.copy.resume_research_activity_text", str)
                )
            activity = await self._store.get(record["activity"]["id"])
            if activity is None or activity.status is not ActivityStatus.PAUSED:
                raise ValueError(
                    policy(
                        "activity", "facade.copy.resume_research_activity_text_2", str
                    )
                )
            activity.progress = record["activity"]["progress"]
            if not await self._lifecycle.start(activity, False, already_claimed=True):
                raise ValueError(
                    policy(
                        "activity", "facade.copy.resume_research_activity_text_3", str
                    )
                )
            task = asyncio.create_task(self._execute(activity))
            self._task = task
        if not wait:
            return {"run_id": record["id"], "status": "deciding"}
        await task
        if self.research is None:
            raise RuntimeError(
                policy("activity", "facade.copy.resume_research_activity_text_4", str)
            )
        current = await self.research.store.get("research_run", record["id"])
        assert current is not None
        return current.get("result") or {
            "run_id": record["id"],
            "status": current["status"],
        }

    async def resume_pending_research(self, now: float) -> None:
        if (
            self.research is None
            or self._quiescing
            or (self._task is not None and not self._task.done())
            or await self.get_current() is not None
        ):
            return
        for record in await self.research.store.autonomous_research("paused"):
            due = record.get("resume_requested_at")
            if (
                isinstance(due, (int, float))
                and due <= now
                and not record.get("cancel_requested")
            ):
                await self.resume_research_activity(record, wait=False)
                return

    # ---- 事件入口 ----

    async def _publish_progress(self, activity: Activity) -> None:
        """Notify snapshots after the checkpoint commit, without completion effects."""
        try:
            await self._bus.publish(
                internal_event(
                    EventType.ACTIVITY_PROGRESS,
                    {"activity_id": activity.id},
                    _correlation_id(activity),
                )
            )
        except Exception:
            _logger.exception(
                policy("activity", "facade.copy.publish_progress_text", str),
                activity.id,
            )

    async def on_tick(self, tick_type: TickType) -> None:
        """SCHEDULE_BLOCK_START：日程块开始，有空闲就消费欲望。"""
        if tick_type is TickType.SCHEDULE_BLOCK_START:
            await self._maybe_start_activity()

    async def on_desire_generated(self, event: Event) -> None:
        """DESIRE_GENERATED：欲望刚生成，有空闲就立即消费。"""
        await self._maybe_start_activity()

    # ---- 决策 ----

    def select_activity(
        self, desires: list[ShortTermDesire], state: CurrentState
    ) -> Activity | None:
        return self._starter.select_activity(desires, state)

    # ---- 生命周期 ----

    async def complete_activity(self, activity: Activity) -> None:
        """完成：goal 判定 + 收尾 + 发布 activity_end（desire/inner_life 消费）。"""
        try:
            task_id = await self._lifecycle.complete(activity)
        except BaseException:
            await self._recover_after_lifecycle_error(activity.id)
            raise
        if task_id is not None:
            await self._publish_current_task(task_id)

    async def interrupt(self, activity_id: str, by_event: EventType) -> None:
        """抢占即暂停：校验目标 RUNNING → cancel 执行 task 并 await 其彻底结束
        → 重读守卫（窗口内已自行完成/失败则不覆盖）→ 置终态落库
        （可续活动 PAUSED，其余 ABANDONED）+ 发布 activity_interrupted。

        执行中的 result 尚未写入，故仅落终态（不持久化部分进度）；
        可续 runner 的 checkpoint 已经持久化，恢复时从对应领域存储继续。
        """
        try:
            task_id = await self._lifecycle.interrupt(activity_id, by_event, self._task)
        except BaseException:
            await self._recover_after_lifecycle_error(activity_id)
            raise
        if task_id is not None:
            await self._publish_current_task(task_id)

    async def recover_stale_running(self) -> list[Activity]:
        """启动恢复：清理 DB 中没有后台 task 承接的 RUNNING 活动。"""
        return await self._lifecycle.recover_stale_running()

    async def quiesce(self) -> None:
        """Stop admitting work, cancel the runner, and durably settle leftovers."""
        self._quiescing = True
        task = self._task
        if not await _activity_lifecycle.cancel_activity_runner(task):
            return
        await self.recover_stale_running()

    # ---- 读 ----

    async def get_current(self) -> Activity | None:
        return await self._store.get_current()

    async def get_schedule(self) -> list[Activity]:
        return await self._store.list_schedule(_day_start(time.time()))

    async def get_recent(self, limit: int) -> list[Activity]:
        return await self._store.list_recent(limit)

    async def get_results(
        self,
        limit: int = policy("activity", "facade.parameters.get_results_limit", int),
        offset: int = 0,
        activity_type: ActivityType | None = None,
    ) -> list[Activity]:
        """跨天历史产出（读书笔记/探索发现/创作内容），按结束时间倒序。"""
        return await self._store.list_results(limit, offset, activity_type)

    async def get_creation_annotations(
        self, activity_id: str
    ) -> list[CreationAnnotation]:
        activity = await self._store.get(activity_id)
        if (
            activity is None
            or activity.type is not ActivityType.CREATION
            or activity.status is not ActivityStatus.COMPLETED
        ):
            raise KeyError(activity_id)
        return await self._store.list_creation_annotations(activity_id)

    async def add_creation_annotation(
        self,
        activity_id: str,
        selected_text: str,
        selection_start: int,
        selection_end: int,
        comment: str,
    ) -> CreationAnnotation:
        activity = await self._store.get(activity_id)
        if (
            activity is None
            or activity.type is not ActivityType.CREATION
            or activity.status is not ActivityStatus.COMPLETED
        ):
            raise KeyError(activity_id)
        result = activity.progress.get("result")
        content = cast(dict[str, object], result).get("content") if isinstance(
            result, dict
        ) else None
        if not isinstance(content, str) or not _creation.creation_selection_matches(
            content, selection_start, selection_end, selected_text
        ):
            raise ValueError(
                policy("activity", "facade.copy.add_creation_annotation_text", str)
            )
        return await self._store.insert_creation_annotation(
            activity_id, selected_text, selection_start, selection_end, comment.strip()
        )

    async def list_tasks(self) -> list[AssignedTask]:
        return await self._store.list_tasks()

    async def assign_web_task(self, url: str) -> AssignedTask:
        if not self._web_enabled:
            raise WebTasksDisabledError(
                policy("activity", "facade.copy.assign_web_task_text", str)
            )
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(
                policy("activity", "facade.copy.assign_web_task_text_2", str)
            )
        now = time.time()
        task = await self._store.create_task(
            AssignedTask(
                id=str(uuid.uuid4()),
                type=AssignedTaskType.WEB,
                status=AssignedTaskStatus.PENDING,
                url=url,
                book_id=None,
                target_paragraph=None,
                checkpoint={},
                error=None,
                created_at=now,
                updated_at=now,
            )
        )
        return await self._finish_assignment(task)

    async def assign_browser_survey_task(self, url: str) -> AssignedTask:
        """Queue a public questionnaire for a visible browser session."""
        if not self._web_enabled:
            raise WebTasksDisabledError(
                policy("activity", "facade.copy.assign_web_task_text", str)
            )
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(
                policy("activity", "facade.copy.assign_web_task_text_2", str)
            )
        now = time.time()
        task = await self._store.create_task(
            AssignedTask(
                id=str(uuid.uuid4()),
                type=AssignedTaskType.BROWSER_SURVEY,
                status=AssignedTaskStatus.PENDING,
                url=url,
                book_id=None,
                target_paragraph=None,
                checkpoint={},
                error=None,
                created_at=now,
                updated_at=now,
            )
        )
        return await self._finish_assignment(task)

    async def assign_book_task(
        self, book_id: str, target_paragraph: int
    ) -> AssignedTask:
        if self._get_reader_book is None or self._get_reader_progress is None:
            raise RuntimeError(
                policy("activity", "facade.copy.assign_book_task_text", str)
            )
        book = await self._get_reader_book(book_id)
        if target_paragraph < 1 or target_paragraph > book.total_paragraphs:
            raise ValueError(
                policy("activity", "facade.copy.assign_book_task_text_2", str)
            )
        progress = await self._get_reader_progress(book_id)
        now = time.time()
        already_read = (
            progress.revision > 0 and target_paragraph <= progress.nyx_position
        )
        task = await self._store.create_task(
            AssignedTask(
                id=str(uuid.uuid4()),
                type=AssignedTaskType.BOOK,
                status=(
                    AssignedTaskStatus.COMPLETED
                    if already_read
                    else AssignedTaskStatus.PENDING
                ),
                url=None,
                book_id=book_id,
                target_paragraph=target_paragraph,
                checkpoint={},
                error=None,
                created_at=now,
                updated_at=now,
            )
        )
        return await self._finish_assignment(task)

    async def assign_creation_task(self, description: str) -> AssignedTask:
        """Queue a user-requested creation activity."""
        description = description.strip()
        if not description:
            raise ValueError(
                policy("activity", "facade.copy.assign_creation_task_text", str)
            )
        now = time.time()
        task = await self._store.create_task(
            AssignedTask(
                id=str(uuid.uuid4()),
                type=AssignedTaskType.CREATION,
                status=AssignedTaskStatus.PENDING,
                url=None,
                book_id=None,
                target_paragraph=None,
                checkpoint={
                    "description": description[
                        : policy(
                            "activity",
                            "facade.parameters.assign_creation_task_description_chars_or_items",
                            int,
                        )
                    ]
                },
                error=None,
                created_at=now,
                updated_at=now,
            )
        )
        return await self._finish_assignment(task)

    async def assign_book_task_by_title(
        self, title: str, target_paragraph: int
    ) -> AssignedTask:
        """Resolve a user-facing book title before using the task pipeline."""
        if self._list_reader_books is None:
            raise RuntimeError(
                policy("activity", "facade.copy.assign_book_task_text", str)
            )
        book = best_book_match(title, await self._list_reader_books())
        if book is None:
            raise ValueError(
                policy(
                    "activity", "facade.templates.assign_book_task_by_title_text", str
                ).format(p0=title)
            )
        return await self.assign_book_task(book.id, target_paragraph)

    # ---- 内部 ----

    async def _maybe_start_activity(self) -> None:
        async with self._start_lock:
            if self._quiescing:
                return
            if self._task is not None and self._task.done():
                await self.recover_stale_running()
            self._task = await self._starter.start_next_if_idle(self._task)

    async def _execute(self, activity: Activity) -> None:
        task_id = activity.progress.get("task_id")
        if isinstance(task_id, str):
            await self._publish_current_task(task_id)
        try:
            if activity.type is ActivityType.FREE_EXPLORATION:
                if self.research is None:
                    raise RuntimeError(
                        policy("activity", "facade.copy.execute_text_2", str)
                    )
                result = await self.research.run_activity(
                    activity, self._save_research_progress
                )
                if result.get("status") == "cancelled":
                    await self.finish_cancelled_research(result["run_id"])
                    return
                if result.get("status") in {"waiting_user", "uncertain", "paused"}:
                    await self._store.update(
                        replace(activity, status=ActivityStatus.PAUSED)
                    )
                    if (
                        result["status"] == "waiting_user"
                        and self.research.publish_chat_questions is not None
                    ):
                        try:
                            await self.research.publish_chat_questions()
                        except Exception:
                            _logger.exception(
                                policy(
                                    "research",
                                    "engine.copy.chat_question_publish_failed",
                                    str,
                                ),
                                result["run_id"],
                            )
                    return
                if result.get("error"):
                    raise ValueError(result["error"])
                parent = activity.progress.get("parent_long_term_id")
                strong = result.get("strong_new_topics")
                if isinstance(parent, str) and strong:
                    await self._desire.add_long_term_subtopics(parent, strong)
            else:
                result = await self._run_activity(activity)
        except Exception as error:
            # fail-fast：失败态落库后仍上抛（不吞异常），但活动不卡 RUNNING
            try:
                failed_task_id = await self._lifecycle.fail(activity, str(error))
            except BaseException:
                await self._recover_after_lifecycle_error(activity.id)
                raise
            if failed_task_id is not None:
                await self._publish_current_task(failed_task_id)
            _logger.exception(
                policy("activity", "facade.copy.execute_text", str),
                activity.id,
                activity.type.value,
            )
            raise
        activity.progress["result"] = result
        await self.complete_activity(activity)

    async def _run_activity(self, activity: Activity) -> dict[str, Any]:
        t = activity.type
        if t is ActivityType.BROWSER_SURVEY:
            task_id = activity.progress.get("task_id")
            if not isinstance(task_id, str):
                raise ValueError(
                    policy("activity", "facade.copy.run_activity_text_3", str)
                )
            task = await self._require_task(task_id)
            if task.type is not AssignedTaskType.BROWSER_SURVEY or task.url is None:
                raise ValueError(
                    policy("activity", "facade.copy.run_activity_text_4", str)
                )

            async def save_progress(steps: int) -> None:
                task.checkpoint["steps"] = steps
                task.updated_at = time.time()
                await self._store.save_task(task)

            result = await run_browser_survey(
                task.url, self._canon, self._llm, task.id, save_progress
            )
            task.checkpoint["result"] = result
            task.updated_at = time.time()
            await self._store.save_task(task)
            return result
        if t is ActivityType.READING:
            task_id = activity.progress.get("task_id")
            if isinstance(task_id, str):
                task = await self._require_task(task_id)
                if task.type is AssignedTaskType.WEB:
                    return await self._run_web_task(task)
            book_id = activity.progress.get("book_id")
            if isinstance(book_id, str):
                if self._read_reader_book is None:
                    raise RuntimeError(
                        policy("activity", "facade.copy.run_activity_text_5", str)
                    )
                target_raw = activity.progress.get("target_paragraph")
                target = target_raw if isinstance(target_raw, int) else None
                result = await self._read_reader_book(
                    book_id, target, _correlation_id(activity)
                )
                if target is None and result.get("completed") is False:
                    activity.progress["goal_signal"] = None
                return result
            raise ValueError(policy("activity", "facade.copy.run_activity_text", str))
        if t is ActivityType.CREATION:
            return await self._run_creation(activity)
        if t is ActivityType.IDLE_REFLECTION:
            return {}
        if t is ActivityType.FREE_EXPLORATION:
            raise ValueError(policy("activity", "facade.copy.run_activity_text_2", str))
        if t is ActivityType.OBSERVE_USER:
            if self._can_observe is not None and not self._can_observe():
                return {}
            obs = await self._get_observation()
            presence = obs.get("presence", "")
            window_title = obs.get("window_title", "")
            screen_summary = obs.get("screen_summary", "")
            return {
                "presence": presence,
                "window_title": window_title,
                "screen_summary": screen_summary,
                "summary": build_observation_summary(
                    presence, window_title, screen_summary
                ),
            }
        if t is ActivityType.REST:
            return {"rested": True}
        raise ValueError(
            policy("activity", "facade.templates.run_activity_text", str).format(p0=t)
        )

    async def _run_web_task(self, task: AssignedTask) -> dict[str, Any]:
        if task.url is None:
            raise ValueError(policy("activity", "facade.copy.run_web_task_text", str))
        checkpoint = deepcopy(task.checkpoint)

        async def save() -> None:
            candidate = replace(
                task, checkpoint=deepcopy(checkpoint), updated_at=time.time()
            )
            async with self._store.db.transaction():
                await self._store.save_task(candidate)
            task.checkpoint = deepcopy(checkpoint)
            task.updated_at = candidate.updated_at

        text = await self._store.get_task_source(task.id)
        # Legacy pending is replayed before fetching any new source.
        cursor_raw = checkpoint.get("cursor", 0)
        cursor = cursor_raw if isinstance(cursor_raw, int) else 0
        while True:
            pending_raw = checkpoint.get("pending")
            if isinstance(pending_raw, dict):
                pending = cast(dict[str, Any], pending_raw)
            else:
                if not isinstance(text, str):
                    fetched = (
                        await self._fetch_source(url=task.url)
                        if self._fetch_source is not None
                        else await self._tools.call("web_fetch", {"url": task.url})
                    )
                    if not isinstance(fetched, dict):
                        raise ValueError(
                            policy("activity", "facade.copy.run_web_task_text_3", str)
                        )
                    text = cast(dict[str, Any], fetched).get("text")
                    if not isinstance(text, str) or not text.strip():
                        raise ValueError(
                            policy("activity", "facade.copy.run_web_task_text_4", str)
                        )
                    text = text[
                        : policy(
                            "activity",
                            "facade.parameters.run_web_task_text_chars_or_items",
                            int,
                        )
                    ]
                    async with self._store.db.transaction():
                        text = await self._store.save_task_source(task.id, text)
                if cursor >= len(text):
                    break
                block = text[
                    cursor : cursor + policy("activity", "source_chunk_chars", int)
                ]
                pending: dict[str, Any] = {
                    "cursor": cursor + len(block),
                    "source_text": block,
                    "source_name": task.url,
                    "block_key": f"{cursor}:{len(block)}",
                }
                checkpoint["pending"] = pending
                await save()
            source_text = pending.get("source_text")
            chunk_id: str | None = None
            if isinstance(source_text, str) and source_text.strip():
                chunk_id = await self._memory.record_reading_evidence(
                    build_source_topic("web", task.url),
                    task.url,
                    source_text,
                    str(pending.get("block_key", "")),
                    location=task.url,
                )
                if "knowledge" not in pending:
                    profile_raw = checkpoint.get("profile")
                    profile = (
                        cast(dict[str, object], profile_raw)
                        if isinstance(profile_raw, dict)
                        else None
                    )
                    next_profile, items = await self._memory.digest_source_block(
                        source_text,
                        task.url,
                        task.id,
                        profile=profile,
                        source_chunk_id=chunk_id,
                    )
                    for item in items:
                        item["source_topic"] = build_source_topic("web", task.url)
                        item["source_name"] = task.url
                    pending.update(
                        profile=next_profile, knowledge=items, source_chunk_id=chunk_id
                    )
                    await save()
                else:
                    saved_chunk = pending.get("source_chunk_id")
                    chunk_id = saved_chunk if isinstance(saved_chunk, str) else None
            raw_items = pending.get("knowledge", [])
            items = (
                [
                    cast(dict[str, str], item)
                    for item in cast(list[object], raw_items)
                    if isinstance(item, dict)
                ]
                if isinstance(raw_items, list)
                else []
            )
            if items:
                await self._memory.remember_knowledge(
                    items, task.id, source_chunk_id=chunk_id
                )
            next_cursor = pending.get("cursor")
            if not isinstance(next_cursor, int) or next_cursor <= cursor:
                raise ValueError(
                    policy("activity", "facade.copy.run_web_task_text_2", str)
                )
            checkpoint.update(
                cursor=next_cursor, profile=pending.get("profile"), pending=None
            )
            await save()
            cursor = next_cursor
        profile_raw = task.checkpoint.get("profile")
        profile = (
            cast(dict[str, object], profile_raw)
            if isinstance(profile_raw, dict)
            else {}
        )
        summary = profile.get("summary")
        return {
            "book": task.url,
            "note": summary if isinstance(summary, str) else "",
            "url": task.url,
            "completed": True,
        }

    async def _require_task(self, task_id: str) -> AssignedTask:
        task = await self._store.get_task(task_id)
        if task is None:
            raise ValueError(
                policy("activity", "facade.templates.require_task_text", str).format(
                    p0=task_id
                )
            )
        return task

    async def _finish_assignment(self, task: AssignedTask) -> AssignedTask:
        """Return a durable assignment even when post-commit admission fails."""
        await self._publish_task_update(task)
        if task.status is not AssignedTaskStatus.PENDING:
            return task
        try:
            await self._maybe_start_activity()
            current = await self._store.get_task(task.id)
            return current if current is not None else task
        except Exception:
            _logger.exception(
                policy("activity", "facade.copy.finish_assignment_text", str), task.id
            )
            return task

    async def _recover_after_lifecycle_error(self, activity_id: str) -> None:
        """Best-effort reconciliation after an atomic lifecycle rollback."""
        try:
            await self.recover_stale_running()
        except Exception:
            _logger.exception(
                policy(
                    "activity", "facade.copy.recover_after_lifecycle_error_text", str
                ),
                activity_id,
            )

    async def _publish_current_task(self, task_id: str) -> None:
        task = await self._store.get_task(task_id)
        if task is not None:
            await self._publish_task_update(task)

    async def _publish_task_update(self, task: AssignedTask) -> None:
        try:
            await self._bus.publish(
                internal_event(
                    EventType.TASK_UPDATED,
                    {"task_id": task.id, "status": task.status.value},
                    task.id,
                )
            )
        except Exception:
            _logger.exception(
                policy("activity", "facade.copy.publish_task_update_text", str), task.id
            )

    async def _run_creation(self, activity: Activity) -> dict[str, Any]:
        checkpoint = _creation_checkpoint(activity)
        if not checkpoint["llm_done"]:
            works = await _creation.recent_works(self._store)
            if not checkpoint["outline"]:
                fixed_theme = checkpoint["theme"]
                fixed_form = checkpoint["form"]
                candidates = _creation.describe_works(works)
                readings = await self._recent_reading() if self._recent_reading else []
                state = await self._get_state()
                proposed = await self._run_llm_activity(
                    activity,
                    "creation_plan",
                    extra_context=_build_creation_plan_context(
                        activity,
                        candidates,
                        readings,
                        fixed_theme=fixed_theme,
                        fixed_form=fixed_form,
                    ),
                    context_label=policy(
                        "activity", "creation.copy.run_creation_plan_text", str
                    ),
                    system=_build_creation_plan_system(self._canon, state),
                )
                checkpoint.update(
                    _parse_creation_plan(
                        proposed,
                        candidates,
                        readings,
                        fixed_theme=fixed_theme,
                        fixed_form=fixed_form,
                    )
                )
                await self._save_creation_checkpoint(activity, checkpoint)
            await self._write_creation_draft(activity, checkpoint, works)
        title = str(checkpoint["title"])
        content = str(checkpoint["content"])
        write_path = _creation_output_path(title, activity.id)
        if not bool(checkpoint.get("file_written")):
            written_raw = await self._tools.call(
                "file_io",
                {"action": "write", "path": write_path, "content": content},
            )
            if not isinstance(written_raw, dict):
                raise ValueError(
                    policy("activity", "facade.copy.run_creation_text", str)
                )
            written = cast(dict[str, Any], written_raw)
            path_value = written.get("path")
            if not isinstance(path_value, str) or not path_value:
                raise ValueError(
                    policy("activity", "facade.copy.run_creation_text_2", str)
                )
            checkpoint["path"] = path_value
            checkpoint["file_written"] = True
            await self._save_creation_checkpoint(activity, checkpoint)
        path_value = str(checkpoint["path"])
        source = checkpoint["reading_source"]
        return {
            "title": title,
            "content": content,
            "path": path_value,
            "theme": checkpoint.get("theme"),
            "form": checkpoint.get("form"),
            "form_label": checkpoint.get("form_label"),
            "skill_name": checkpoint.get("skill_name"),
            "skill_version": checkpoint.get("skill_version"),
            "mode": checkpoint["mode"],
            "outline": checkpoint["outline"],
            "development": checkpoint["development"],
            "synopsis": checkpoint["synopsis"],
            "parent_id": checkpoint["parent_id"],
            "parent_title": checkpoint["parent_title"],
            "reading_source": (
                {
                    key: source[key]
                    for key in ("id", "book_id", "title", "author", "origin")
                }
                if source is not None
                else None
            ),
            "tools": [
                {
                    "name": "file_io",
                    "args": {
                        "action": "write",
                        "path": write_path,
                    },
                    "ok": True,
                }
            ],
        }

    async def _write_creation_draft(
        self, activity: Activity, checkpoint: dict[str, Any], works: list[Activity]
    ) -> None:
        theme = str(checkpoint["theme"])
        form = _creation_form(str(checkpoint["form"]))
        skill = await self._skill_store.for_execution(
            activity.id,
            form["skill"],
            theme,
            {"canon": self._canon},
        )
        checkpoint.update(
            skill_name=skill.name,
            skill_version=skill.version,
            skill_snapshot_raw=skill_snapshot(skill),
        )
        await self._save_creation_checkpoint(activity, checkpoint)

        parent_id = checkpoint["parent_id"]
        parent = None
        annotation_limit = policy(
            "activity", "creation.parameters.annotation_reference_limit", int
        )
        if parent_id is not None:
            parent_activity = await self._store.get(parent_id)
            parent = _creation.completed_work(parent_activity)
            if parent is None:
                raise ValueError(
                    policy("activity", "creation.copy.missing_parent_text", str)
                )
            notes = await self._store.list_creation_annotations(parent_id)
            annotations = [
                (str(parent["title"]), note.selected_text, note.comment)
                for note in reversed(notes[-annotation_limit:])
            ]
        else:
            annotations = await self._store.recent_creation_annotations(
                annotation_limit
            )
        references = [
            memory
            for memory in await self._memory.search(theme)
            if memory.kind is MemoryKind.KNOWLEDGE
        ][
            : policy(
                "activity",
                "creation.parameters.build_creation_context_refs_chars_or_items",
                int,
            )
        ]
        plan = {
            field: checkpoint[field]
            for field in (
                "mode",
                "theme",
                "outline",
                "development",
                "parent_id",
                "parent_title",
                "reading_source",
            )
        }
        context = _build_creation_context(
            activity,
            str(checkpoint["form_label"]),
            references,
            await self._get_observation(),
            plan=plan,
            parent=parent,
            annotations=annotations,
        )
        system = _build_creation_system(
            self._canon, await self._get_state(), skill.system_fragment
        )
        comparison = _creation.describe_works(works, include_excerpts=True)
        known_bodies = {
            _creation.normalized_body(str(work["content"]))
            for item in works
            if (work := _creation.completed_work(item)) is not None
        }
        if parent is not None:
            known_bodies.add(_creation.normalized_body(str(parent["content"])))

        feedback = ""
        attempts = policy("activity", "creation.parameters.draft_attempts", int)
        for _ in range(attempts):
            prompt = context
            if feedback:
                prompt += "\n\n" + policy(
                    "activity", "creation.templates.creation_review_feedback_text", str
                ).format(p0=feedback)
            draft = await self._run_llm_activity(
                activity,
                "creation",
                extra_context=prompt,
                system=system,
                context_label=policy(
                    "activity", "facade.copy.run_creation_text_3", str
                ),
            )
            if _creation.normalized_body(draft["content"]) in known_bodies:
                feedback = policy("activity", "creation.copy.duplicate_draft_text", str)
                continue
            review = await self._run_llm_activity(
                activity,
                "creation_review",
                extra_context=json.dumps(
                    {
                        "plan": plan,
                        "draft": draft,
                        "parent_content": parent["content"]
                        if parent is not None
                        else None,
                        "recent_nyx_works": comparison,
                    },
                    ensure_ascii=False,
                ),
                context_label=policy(
                    "activity", "creation.copy.run_creation_review_text", str
                ),
                system=policy(
                    "activity", "creation.parameters.review_system_text", str
                ),
            )
            accepted, feedback, synopsis = _creation.parse_creation_review(review)
            if accepted:
                checkpoint.update(
                    title=draft["title"],
                    content=draft["content"],
                    synopsis=synopsis,
                    llm_done=True,
                )
                await self._save_creation_checkpoint(activity, checkpoint)
                return
        raise ValueError(
            policy("activity", "creation.copy.draft_rejected_text", str).format(
                p0=feedback,
            )
        )

    async def _save_creation_checkpoint(
        self, activity: Activity, checkpoint: dict[str, Any]
    ) -> None:
        activity.progress["creation"] = checkpoint
        await self._store.update(activity)

    async def _run_llm_activity(
        self,
        activity: Activity,
        output_type: str,
        extra_context: str | None = None,
        context_label: str = policy(
            "activity", "facade.copy._run_llm_activity_extra_text", str
        ),
        system: str | None = None,
    ) -> dict[str, Any]:
        user_msg = policy(
            "activity", "facade.templates.run_llm_activity_text", str
        ).format(p0=activity.type.value)
        if extra_context:
            user_msg += f"\n{context_label}：\n{extra_context}"
        output = await self._llm.complete(
            [
                {
                    "role": "system",
                    "content": system or self._canon + "\n\n" + _ACTIVITY_SYSTEM,
                },
                {"role": "user", "content": user_msg},
            ],
            module="activity",
            output_type=output_type,
            correlation_id=_correlation_id(activity),
            json_mode=True,
        )
        await self._evaluator.evaluate(output)
        return _parse_activity_result(output.content, output_type)


_ACTIVITY_SYSTEM = policy("activity", "facade._ACTIVITY_SYSTEM", str)
