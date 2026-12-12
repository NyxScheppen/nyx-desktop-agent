import asyncio
import logging
import time
from typing import Any

from nyx.activity.store import ActivityStore
from nyx.config import ActivityConfig
from nyx.desire.facade import DesireFacade
from nyx.enums import ActivityStatus, ActivityType, AssignedTaskStatus, EventType
from nyx.events.bus import EventBus
from nyx.events.event import internal_event
from nyx.policy import policy
from nyx.types import Activity, Event

_RESUMABLE_TYPES = policy(
    "activity", "lifecycle._RESUMABLE_TYPES", tuple[ActivityType, ...]
)
_RUNNER_CANCEL_TIMEOUT_SECONDS = policy(
    "activity", "lifecycle._RUNNER_CANCEL_TIMEOUT_SECONDS", float
)

_logger = logging.getLogger(__name__)


def goal_met(goal: dict[str, Any] | None, result: dict[str, Any]) -> bool:
    """判断一次活动是否完成欲望目标中的一个单位。"""
    if goal is None:
        return True
    if result.get("type") == "free_exploration":
        return result.get("outcome") in {"won", "resolved_by_user"}
    action = goal.get("action")
    if action == "read":
        return bool(result.get("completed"))
    if action == "write":
        return bool(result.get("title") and result.get("content"))
    if action == "observe":
        return bool(result.get("presence"))
    if action == "rest":
        return bool(result.get("rested"))
    return False


def activity_goal_signal(activity: Activity) -> bool | None:
    """活动结束事件的欲望结算信号，允许 runner 显式声明“不结算”。"""
    if "goal_signal" in activity.progress:
        signal = activity.progress["goal_signal"]
        if isinstance(signal, bool) or signal is None:
            return signal
    goal = activity.progress.get("goal")
    result = activity.progress.get("result", {})
    return goal_met(goal, result)


def correlation_id(activity: Activity) -> str:
    """活动事件优先沿用欲望 correlation_id，否则回退活动 id。"""
    return str(activity.progress.get("correlation_id") or activity.id)


async def cancel_activity_runner(task: asyncio.Task[None] | None) -> bool:
    """Cancel a runner without waiting forever for uncooperative cleanup."""
    if task is None or task.done():
        return True
    task.cancel()
    done, _ = await asyncio.wait(
        {task}, timeout=_RUNNER_CANCEL_TIMEOUT_SECONDS
    )
    if task not in done:
        _logger.error(
            policy("activity", "lifecycle.copy.cancel_activity_runner_text", str)
        )
        return False
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception:
        _logger.exception(
            policy("activity", "lifecycle.copy.cancel_activity_runner_text_2", str)
        )
    return True


class ActivityLifecycle:
    """管理活动状态转换及其对应的欲望和事件副作用。"""

    def __init__(
        self,
        store: ActivityStore,
        bus: EventBus,
        desire: DesireFacade,
        config: ActivityConfig,
    ) -> None:
        self._store = store
        self._bus = bus
        self._desire = desire
        self._config = config

    async def start(
        self, activity: Activity, is_new: bool, *, already_claimed: bool = False
    ) -> bool:
        """Atomically claim the source, persist RUNNING, and append start event."""
        previous_status = activity.status
        previous_ended_at = activity.ended_at
        activity.status = ActivityStatus.RUNNING
        activity.ended_at = None
        desire_id = activity.progress.get("desire_id")
        task_id = activity.progress.get("task_id")
        event = internal_event(
            EventType.ACTIVITY_START,
            {
                "activity_id": activity.id,
                "type": activity.type.value,
                "schedule_block_id": activity.schedule_block_id,
            },
            correlation_id(activity),
        )
        started = True
        try:
            async with self._store.db.transaction():
                if isinstance(task_id, str):
                    started = await self._store.claim_task_for_activity(
                        task_id, time.time()
                    )
                elif isinstance(desire_id, str):
                    if is_new:
                        started = await self._desire.claim_for_activity_in_transaction(
                            desire_id
                        )
                    elif already_claimed:
                        started = await self._desire.resume_for_activity_in_transaction(
                            desire_id, already_claimed=True
                        )
                    else:
                        started = await self._desire.resume_for_activity_in_transaction(
                            desire_id
                        )
                        if not started and activity.type is ActivityType.CREATION:
                            claim = self._desire.claim_for_activity_in_transaction
                            started = await claim(desire_id)
                if started:
                    if is_new:
                        await self._store.insert(activity)
                    else:
                        await self._store.update(activity)
                    await self._bus.append_in_transaction(event)
        except BaseException:
            activity.status = previous_status
            activity.ended_at = previous_ended_at
            raise
        if not started:
            activity.status = previous_status
            activity.ended_at = previous_ended_at
            return False
        await self._announce(event)
        return True

    async def complete(self, activity: Activity) -> str | None:
        """进入 COMPLETED，并发布携带目标结果的活动结束事件。"""
        previous_status = activity.status
        previous_ended_at = activity.ended_at
        activity.status = ActivityStatus.COMPLETED
        activity.ended_at = time.time()
        result = activity.progress.get("result", {})
        signal = activity_goal_signal(activity)
        stop_desire = (
            activity.type is ActivityType.FREE_EXPLORATION
            and result.get("outcome") in {"pruned", "exhausted"}
        )
        desire_id = activity.progress.get("desire_id")
        task_id = activity.progress.get("task_id")
        event = internal_event(
            EventType.ACTIVITY_END,
            {
                "activity_id": activity.id,
                "type": activity.type.value,
                "desire_id": desire_id,
                "goal_met": signal,
                "stop_desire": stop_desire,
                "energy_delta": (
                    0
                    if activity.type is ActivityType.BROWSER_SURVEY
                    else getattr(self._config.energy_delta, activity.type.value)
                ),
                "result": result,
            },
            correlation_id(activity),
        )
        events = [event]
        if activity.type is ActivityType.IDLE_REFLECTION:
            events.append(internal_event(
                EventType.REFLECTION,
                {
                    "reason": "idle_activity",
                    "activity_id": activity.id,
                    "evidence": (
                        policy("activity", "lifecycle.copy.complete_text", str)
                    ),
                },
                correlation_id(activity),
            ))
        try:
            async with self._store.db.transaction():
                if signal is None and isinstance(desire_id, str):
                    await self._desire.release_active(desire_id)
                await self._store.update(activity)
                if isinstance(task_id, str):
                    await self._store.set_task_status(
                        task_id, AssignedTaskStatus.COMPLETED, activity.ended_at
                    )
                for committed_event in events:
                    await self._bus.append_in_transaction(committed_event)
        except BaseException:
            activity.status = previous_status
            activity.ended_at = previous_ended_at
            raise
        for committed_event in events:
            await self._announce(committed_event)
        return task_id if isinstance(task_id, str) else None

    async def fail(self, activity: Activity, error: str) -> str | None:
        """Persist execution failure and settle the linked desire or task."""
        previous_status = activity.status
        previous_ended_at = activity.ended_at
        previous_progress = activity.progress
        activity.progress = {
            **activity.progress,
            "error": error[
                : policy(
                    "activity", "lifecycle.parameters.fail_error_chars_or_items", int
                )
            ],
        }
        activity.status = ActivityStatus.INCOMPLETE
        activity.ended_at = time.time()
        desire_id = activity.progress.get("desire_id")
        task_id = activity.progress.get("task_id")
        event = internal_event(
            EventType.ACTIVITY_PROGRESS, {"activity_id": activity.id},
            correlation_id(activity),
        )
        try:
            async with self._store.db.transaction():
                await self._store.update(activity)
                if isinstance(desire_id, str):
                    if activity.type in {
                        ActivityType.CREATION, ActivityType.FREE_EXPLORATION
                    }:
                        await self._desire.finish_attempt_in_transaction(desire_id)
                    else:
                        await self._desire.mark_suppressed(desire_id)
                if isinstance(task_id, str):
                    await self._store.set_task_status(
                        task_id,
                        AssignedTaskStatus.FAILED,
                        activity.ended_at,
                        error[
                            : policy(
                                "activity",
                                "lifecycle.parameters.fail_value_chars_or_items",
                                int,
                            )
                        ],
                    )
                await self._bus.append_in_transaction(event)
        except BaseException:
            activity.status = previous_status
            activity.ended_at = previous_ended_at
            activity.progress = previous_progress
            raise
        await self._announce(event)
        return task_id if isinstance(task_id, str) else None

    async def recover_stale_running(self) -> list[Activity]:
        """启动时清理没有内存 task 承接的 PENDING/RUNNING 活动。"""
        recovered: list[Activity] = []
        recovered_at = time.time()
        async with self._store.db.transaction():
            for activity in await self._store.list_unfinished():
                was_pending = activity.status is ActivityStatus.PENDING
                activity.status = (
                    ActivityStatus.ABANDONED
                    if was_pending or activity.type not in _RESUMABLE_TYPES
                    else ActivityStatus.PAUSED
                )
                activity.ended_at = recovered_at
                await self._store.update(activity)
                desire_id = activity.progress.get("desire_id")
                if isinstance(desire_id, str):
                    if was_pending:
                        await self._desire.release_active(desire_id)
                    else:
                        await self._desire.mark_suppressed(desire_id)
                task_id = activity.progress.get("task_id")
                if isinstance(task_id, str):
                    await self._store.set_task_status(
                        task_id,
                        (
                            AssignedTaskStatus.FAILED
                            if activity.type is ActivityType.BROWSER_SURVEY
                            else AssignedTaskStatus.PENDING
                        ),
                        recovered_at,
                        (
                            policy(
                                "activity",
                                "lifecycle.copy.recover_stale_running_text",
                                str,
                            )
                            if activity.type is ActivityType.BROWSER_SURVEY
                            else None
                        ),
                    )
                recovered.append(activity)
            for task in await self._store.list_running_tasks():
                linked = await self._store.get_latest_activity_for_task(task.id)
                if linked is not None and linked.status is ActivityStatus.COMPLETED:
                    status = AssignedTaskStatus.COMPLETED
                elif task.type.value == "browser_survey":
                    status = AssignedTaskStatus.FAILED
                elif linked is not None and linked.status is ActivityStatus.INCOMPLETE:
                    status = AssignedTaskStatus.FAILED
                else:
                    status = AssignedTaskStatus.PENDING
                await self._store.set_task_status(
                    task.id, status, recovered_at,
                    policy("activity", "lifecycle.copy.recover_stale_running_text", str)
                    if (
                        task.type.value == "browser_survey"
                        and status is AssignedTaskStatus.FAILED
                    )
                    else None,
                )
        return recovered

    async def interrupt(
        self,
        activity_id: str,
        by_event: EventType,
        task: asyncio.Task[None] | None,
    ) -> str | None:
        """取消运行任务，并按活动类型进入 PAUSED 或 ABANDONED。"""
        activity = await self._store.get(activity_id)
        if activity is None or activity.status is not ActivityStatus.RUNNING:
            return None
        if not await cancel_activity_runner(task):
            return None
        activity = await self._store.get(activity_id)
        if activity is None or activity.status is not ActivityStatus.RUNNING:
            return None
        activity.status = (
            ActivityStatus.PAUSED
            if activity.type in _RESUMABLE_TYPES
            else ActivityStatus.ABANDONED
        )
        activity.ended_at = time.time()
        desire_id = activity.progress.get("desire_id")
        task_id = activity.progress.get("task_id")
        event = internal_event(
            EventType.ACTIVITY_INTERRUPTED,
            {"activity_id": activity_id, "by": by_event.value},
            correlation_id(activity),
        )
        async with self._store.db.transaction():
            await self._store.update(activity)
            if isinstance(desire_id, str):
                await self._desire.mark_suppressed(desire_id)
            if isinstance(task_id, str):
                await self._store.set_task_status(
                    task_id,
                    (
                        AssignedTaskStatus.FAILED
                        if activity.type is ActivityType.BROWSER_SURVEY
                        else AssignedTaskStatus.PENDING
                    ),
                    activity.ended_at,
                    (
                        policy(
                            "activity", "lifecycle.copy.recover_stale_running_text", str
                        )
                        if activity.type is ActivityType.BROWSER_SURVEY
                        else None
                    ),
                )
            await self._bus.append_in_transaction(event)
        await self._announce(event)
        return task_id if isinstance(task_id, str) else None

    async def _announce(self, event: Event) -> None:
        try:
            await self._bus.announce_committed(event)
        except Exception:
            _logger.exception(
                policy("activity", "lifecycle.copy.announce_text", str),
                event.id,
                event.type.value,
            )
