import json
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import uuid4

import aiosqlite

from nyx.db import Database
from nyx.enums import (
    ActivityStatus,
    ActivityType,
    AssignedTaskStatus,
    AssignedTaskType,
)
from nyx.policy import policy
from nyx.types import Activity, AssignedTask, CreationAnnotation

_COLS = "id, type, schedule_block_id, status, progress, started_at, ended_at"
_TASK_COLS = (
    "id, type, status, url, book_id, target_paragraph, checkpoint, error, "
    "created_at, updated_at"
)


class ActivityStore:
    """活动、委派任务及任务正文快照 CRUD。

    所有读写都 `async with self._db.lock:` 串行化（同 05/07/11）。
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def db(self) -> Database:
        """Return the shared database for local transaction orchestration."""
        return self._db

    @asynccontextmanager
    async def _operation(self) -> AsyncGenerator[bool, None]:
        """Reuse the caller's transaction instead of acquiring the lock twice."""
        if self._db.in_transaction:
            yield False
            return
        async with self._db.lock:
            yield True

    async def insert(self, activity: Activity) -> None:
        if self._db.in_transaction:
            await self._db.conn.execute(
                "INSERT INTO activity (id, type, schedule_block_id, progress, "
                "status, started_at, ended_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    activity.id,
                    activity.type.value,
                    activity.schedule_block_id,
                    json.dumps(activity.progress),
                    activity.status.value,
                    activity.started_at,
                    activity.ended_at,
                ),
            )
            return
        async with self._db.lock:
            await self._db.conn.execute(
                "INSERT INTO activity (id, type, schedule_block_id, status, progress, "
                "started_at, ended_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    activity.id,
                    activity.type.value,
                    activity.schedule_block_id,
                    activity.status.value,
                    json.dumps(activity.progress),
                    activity.started_at,
                    activity.ended_at,
                ),
            )
            await self._db.conn.commit()

    async def get(self, activity_id: str) -> Activity | None:
        async with self._db.lock:
            cursor = await self._db.conn.execute(
                f"SELECT {_COLS} FROM activity WHERE id = ?",
                (activity_id,),
            )
            row = await cursor.fetchone()
        return _row_to_activity(row) if row is not None else None

    async def get_current(self) -> Activity | None:
        """当前活动（running），取最新一条。"""
        async with self._operation():
            cursor = await self._db.conn.execute(
                f"SELECT {_COLS} FROM activity WHERE status = 'running' "
                "ORDER BY started_at DESC LIMIT 1",
            )
            row = await cursor.fetchone()
        return _row_to_activity(row) if row is not None else None

    async def list_unfinished(self) -> list[Activity]:
        """Return stale startup candidates in creation order."""
        async with self._operation():
            cursor = await self._db.conn.execute(
                f"SELECT {_COLS} FROM activity "
                "WHERE status IN ('pending', 'running') "
                "ORDER BY started_at ASC"
            )
            rows = await cursor.fetchall()
        return [_row_to_activity(row) for row in rows]

    async def get_paused_in_block(
        self, schedule_block_id: str, day_start: float, day_end: float
    ) -> Activity | None:
        """Find resumable work, including a creation paused in an earlier block."""
        async with self._db.lock:
            cursor = await self._db.conn.execute(
                f"SELECT {_COLS} FROM activity WHERE status = 'paused' "
                "AND ((schedule_block_id = ? AND started_at >= ? AND started_at < ?) "
                "OR type = 'creation') ORDER BY started_at DESC",
                (schedule_block_id, day_start, day_end),
            )
            rows = await cursor.fetchall()
        for row in rows:
            activity = _row_to_activity(row)
            same_block = (
                activity.schedule_block_id == schedule_block_id
                and day_start <= activity.started_at < day_end
            )
            desire_id = activity.progress.get("desire_id")
            if not same_block and not isinstance(desire_id, str):
                continue
            checkpoint = cast(
                dict[str, Any], activity.progress.get("exploration") or {}
            )
            if (
                checkpoint.get("state") != "waiting_user"
                and checkpoint.get("pause_reason") not in ("provider", "scope_timeout")
            ):
                return activity
        return None

    async def get_last_exploration(self) -> float:
        """最近一次自由探索活动的 started_at；从未探索返回 0.0（供频率上限判定）。"""
        async with self._db.lock:
            cursor = await self._db.conn.execute(
                "SELECT MAX(started_at) AS t FROM activity "
                "WHERE type = 'free_exploration'"
            )
            row = await cursor.fetchone()
        return row["t"] if row is not None and row["t"] is not None else 0.0

    async def list_exploration_history(self) -> list[dict[str, Any]]:
        """Project actual outcomes, including failed runs absent from activity memory.

        Keep every completed question for dedup; callers bound prompt samples.
        Raw pages and tool payloads never enter the generation context.
        """
        async with self._operation():
            cursor = await self._db.conn.execute(
                f"SELECT {_COLS} FROM activity WHERE type = 'free_exploration' "
                "AND status IN ('completed', 'incomplete', 'paused') "
                "ORDER BY started_at DESC"
            )
            rows = await cursor.fetchall()
        history: list[dict[str, Any]] = []
        for row in rows:
            activity = _row_to_activity(row)
            progress = activity.progress
            raw = progress.get("exploration", {})
            exploration = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
            raw_result = progress.get("result", exploration.get("judged", {}))
            result = (
                cast(dict[str, Any], raw_result) if isinstance(raw_result, dict) else {}
            )
            raw_goal = progress.get("goal", {})
            goal = cast(dict[str, Any], raw_goal) if isinstance(raw_goal, dict) else {}
            clarification = next(
                (
                    item
                    for item in reversed(exploration.get("actions", []))
                    if item.get("name") == "user_answer"
                ),
                None,
            )
            waiting_question = exploration.get("waiting_question")
            if activity.status is ActivityStatus.PAUSED and not (
                waiting_question or clarification
            ):
                continue
            summary_limit = policy(
                "activity", "store.parameters.result_summary_max_chars", int
            )
            history.append(
                {
                    "activity_id": activity.id,
                    "desire_id": progress.get("desire_id"),
                    "status": activity.status.value,
                    "outcome": result.get("outcome"),
                    "started_at": activity.started_at,
                    "seed_topic": goal.get("topic", exploration.get("topic", "")),
                    "question": exploration.get("initial_question")
                    or progress.get("intent")
                    or progress.get("description")
                    or exploration.get("topic", ""),
                    "summary": str(result.get("summary", ""))[
                        : policy(
                            "activity", "store.parameters.result_summary_max_chars", int
                        )
                    ],
                    "core_discovery": str(result.get("core_discovery", ""))[
                        : policy(
                            "activity", "store.parameters.result_summary_max_chars", int
                        )
                    ],
                    "waiting_question": str(waiting_question or "")[:summary_limit],
                    "answered_question": str(clarification.get("question", ""))[
                        :summary_limit
                    ]
                    if clarification
                    else "",
                    "user_answer": str(clarification["text"])[:summary_limit]
                    if clarification
                    else "",
                    "failure_reason": exploration.get("failure_reason")
                    or result.get("failure_reason")
                    or progress.get("error")
                    or policy(
                        "activity",
                        "store.copy.list_exploration_history_extra_text",
                        str,
                    ),
                    "unresolved_questions": result.get("unresolved_questions")
                    or exploration.get("unresolved_questions", []),
                }
            )
        return history

    async def list_schedule(self, start: float) -> list[Activity]:
        """今日已产生记录（started_at >= start），按 started_at ASC。"""
        async with self._db.lock:
            cursor = await self._db.conn.execute(
                f"SELECT {_COLS} FROM activity WHERE started_at >= ? "
                "ORDER BY started_at ASC",
                (start,),
            )
            rows = await cursor.fetchall()
        return [_row_to_activity(r) for r in rows]

    async def list_recent(self, limit: int) -> list[Activity]:
        """Activities of all types and statuses, newest first."""
        async with self._db.lock:
            cursor = await self._db.conn.execute(
                f"SELECT {_COLS} FROM activity "
                "ORDER BY started_at DESC, id DESC LIMIT ?",
                (limit,),
            )
            return [_row_to_activity(row) for row in await cursor.fetchall()]

    async def list_results(
        self,
        limit: int,
        offset: int = 0,
        activity_type: ActivityType | None = None,
    ) -> list[Activity]:
        """List completed output activities newest first, with optional filtering."""
        async with self._operation():
            if activity_type is None:
                cursor = await self._db.conn.execute(
                    f"SELECT {_COLS} FROM activity "
                    "WHERE status = 'completed' AND type IN "
                    "('reading', 'free_exploration', 'creation') "
                    "ORDER BY ended_at DESC, id DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                )
            else:
                cursor = await self._db.conn.execute(
                    f"SELECT {_COLS} FROM activity "
                    "WHERE status = 'completed' AND type = ? "
                    "ORDER BY ended_at DESC, id DESC LIMIT ? OFFSET ?",
                    (activity_type.value, limit, offset),
                )
            rows = await cursor.fetchall()
        return [_row_to_activity(r) for r in rows]

    async def list_creation_annotations(
        self, activity_id: str
    ) -> list[CreationAnnotation]:
        async with self._operation():
            cursor = await self._db.conn.execute(
                "SELECT id, activity_id, selected_text, selection_start, "
                "selection_end, comment, created_at FROM creation_annotation "
                "WHERE activity_id = ? ORDER BY created_at, id",
                (activity_id,),
            )
            rows = await cursor.fetchall()
        return [_row_to_creation_annotation(row) for row in rows]

    async def recent_creation_annotations(
        self, limit: int
    ) -> list[tuple[str, str, str]]:
        """Return the latest feedback with its original work title."""
        async with self._operation():
            cursor = await self._db.conn.execute(
                "SELECT a.progress, n.selected_text, n.comment "
                "FROM creation_annotation n JOIN activity a ON a.id = n.activity_id "
                "WHERE a.type = 'creation' AND a.status = 'completed' "
                "ORDER BY n.created_at DESC, n.id DESC LIMIT ?",
                (limit,),
            )
            rows = await cursor.fetchall()
        references: list[tuple[str, str, str]] = []
        for row in rows:
            result = json.loads(row["progress"]).get("result")
            if not isinstance(result, dict):
                continue
            title = cast(dict[str, object], result).get("title")
            if isinstance(title, str):
                references.append((title, row["selected_text"], row["comment"]))
        return references

    async def insert_creation_annotation(
        self,
        activity_id: str,
        selected_text: str,
        selection_start: int,
        selection_end: int,
        comment: str,
    ) -> CreationAnnotation:
        annotation = CreationAnnotation(
            id=str(uuid4()),
            activity_id=activity_id,
            selected_text=selected_text,
            selection_start=selection_start,
            selection_end=selection_end,
            comment=comment,
            created_at=time.time(),
        )
        async with self._operation() as should_commit:
            await self._db.conn.execute(
                "INSERT INTO creation_annotation (id, activity_id, selected_text, "
                "selection_start, selection_end, comment, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    annotation.id,
                    annotation.activity_id,
                    annotation.selected_text,
                    annotation.selection_start,
                    annotation.selection_end,
                    annotation.comment,
                    annotation.created_at,
                ),
            )
            if should_commit:
                await self._db.conn.commit()
        return annotation

    async def update(self, activity: Activity) -> None:
        if self._db.in_transaction:
            await self._db.conn.execute(
                "UPDATE activity SET type = ?, schedule_block_id = ?, status = ?, "
                "progress = ?, started_at = ?, ended_at = ? WHERE id = ?",
                (
                    activity.type.value,
                    activity.schedule_block_id,
                    activity.status.value,
                    json.dumps(activity.progress),
                    activity.started_at,
                    activity.ended_at,
                    activity.id,
                ),
            )
            return
        async with self._db.lock:
            await self._db.conn.execute(
                "UPDATE activity SET type = ?, schedule_block_id = ?, status = ?, "
                "progress = ?, started_at = ?, ended_at = ? WHERE id = ?",
                (
                    activity.type.value,
                    activity.schedule_block_id,
                    activity.status.value,
                    json.dumps(activity.progress),
                    activity.started_at,
                    activity.ended_at,
                    activity.id,
                ),
            )
            await self._db.conn.commit()

    async def create_task(self, task: AssignedTask) -> AssignedTask:
        """Insert a task, returning an equivalent active task when one exists."""
        async with self._db.lock:
            if task.type in (AssignedTaskType.WEB, AssignedTaskType.BROWSER_SURVEY):
                cursor = await self._db.conn.execute(
                    f"SELECT {_TASK_COLS} FROM assigned_task "
                    "WHERE type = ? AND url = ? "
                    "AND status IN ('pending', 'running') "
                    "ORDER BY created_at ASC LIMIT 1",
                    (task.type.value, task.url),
                )
            elif task.type is AssignedTaskType.BOOK:
                cursor = await self._db.conn.execute(
                    f"SELECT {_TASK_COLS} FROM assigned_task "
                    "WHERE type = 'book' AND book_id = ? AND target_paragraph = ? "
                    "AND status IN ('pending', 'running') "
                    "ORDER BY created_at ASC LIMIT 1",
                    (task.book_id, task.target_paragraph),
                )
            else:
                cursor = await self._db.conn.execute(
                    f"SELECT {_TASK_COLS} FROM assigned_task "
                    "WHERE type = ? AND status IN ('pending', 'running') "
                    "ORDER BY created_at ASC",
                    (task.type.value,),
                )
                for row in await cursor.fetchall():
                    existing_task = _row_to_task(row)
                    if existing_task.checkpoint.get(
                        "description"
                    ) == task.checkpoint.get("description"):
                        return existing_task
                cursor = None
            existing = await cursor.fetchone() if cursor is not None else None
            if existing is not None:
                return _row_to_task(existing)
            await self._db.conn.execute(
                "INSERT INTO assigned_task "
                "(id, type, status, url, book_id, target_paragraph, checkpoint, "
                "error, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task.id,
                    task.type.value,
                    task.status.value,
                    task.url,
                    task.book_id,
                    task.target_paragraph,
                    json.dumps(task.checkpoint, ensure_ascii=False),
                    task.error,
                    task.created_at,
                    task.updated_at,
                ),
            )
            await self._db.conn.commit()
        return task

    async def get_task(self, task_id: str) -> AssignedTask | None:
        async with self._db.lock:
            cursor = await self._db.conn.execute(
                f"SELECT {_TASK_COLS} FROM assigned_task WHERE id = ?", (task_id,)
            )
            row = await cursor.fetchone()
        return _row_to_task(row) if row is not None else None

    async def list_tasks(
        self, limit: int = policy("activity", "store.defaults.list_tasks_limit", int)
    ) -> list[AssignedTask]:
        async with self._db.lock:
            cursor = await self._db.conn.execute(
                f"SELECT {_TASK_COLS} FROM assigned_task "
                "ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
            rows = await cursor.fetchall()
        return [_row_to_task(row) for row in rows]

    async def get_next_task(self) -> AssignedTask | None:
        async with self._db.lock:
            cursor = await self._db.conn.execute(
                f"SELECT {_TASK_COLS} FROM assigned_task WHERE status = 'pending' "
                "ORDER BY created_at ASC LIMIT 1"
            )
            row = await cursor.fetchone()
        return _row_to_task(row) if row is not None else None

    async def claim_task_for_activity(self, task_id: str, now: float) -> bool:
        """Claim a pending task inside the caller's activity-start transaction."""
        cursor = await self._db.conn.execute(
            "UPDATE assigned_task SET status = 'running', error = NULL, "
            "updated_at = ? WHERE id = ? AND status = 'pending'",
            (now, task_id),
        )
        return cursor.rowcount == 1

    async def get_task_source(self, task_id: str) -> str | None:
        """Read only this task's immutable source, without loading task lists."""
        async with self._operation():
            cursor = await self._db.conn.execute(
                "SELECT content FROM assigned_task_source WHERE task_id = ?",
                (task_id,),
            )
            row = await cursor.fetchone()
        return row["content"] if row is not None else None

    async def save_task_source(self, task_id: str, content: str) -> str:
        """Keep the first committed source so replay cannot change its evidence."""
        if len(content) > policy(
            "activity", "facade.parameters.run_web_task_text_chars_or_items", int
        ):
            raise ValueError(
                policy("activity", "store.copy.save_task_source_extra_text", str)
            )
        async with self._operation() as should_commit:
            try:
                await self._db.conn.execute(
                    "INSERT INTO assigned_task_source(task_id, content) VALUES (?, ?) "
                    "ON CONFLICT(task_id) DO NOTHING",
                    (task_id, content),
                )
                cursor = await self._db.conn.execute(
                    "SELECT content FROM assigned_task_source WHERE task_id = ?",
                    (task_id,),
                )
                row = await cursor.fetchone()
                assert row is not None
                if should_commit:
                    await self._db.conn.commit()
            except BaseException:
                if should_commit:
                    await self._db.conn.rollback()
                raise
        return row["content"]

    async def save_task(self, task: AssignedTask) -> None:
        async with self._operation() as should_commit:
            await self._db.conn.execute(
                "UPDATE assigned_task SET status = ?, checkpoint = ?, error = ?, "
                "updated_at = ? WHERE id = ?",
                (
                    task.status.value,
                    json.dumps(task.checkpoint, ensure_ascii=False),
                    task.error,
                    task.updated_at,
                    task.id,
                ),
            )
            if should_commit:
                await self._db.conn.commit()

    async def set_task_status(
        self,
        task_id: str,
        status: AssignedTaskStatus,
        now: float,
        error: str | None = None,
    ) -> AssignedTask | None:
        async with self._operation() as should_commit:
            await self._db.conn.execute(
                "UPDATE assigned_task SET status = ?, error = ?, updated_at = ? "
                "WHERE id = ?",
                (status.value, error, now, task_id),
            )
            if should_commit:
                await self._db.conn.commit()
            cursor = await self._db.conn.execute(
                f"SELECT {_TASK_COLS} FROM assigned_task WHERE id = ?", (task_id,)
            )
            row = await cursor.fetchone()
        return _row_to_task(row) if row is not None else None

    async def list_running_tasks(self) -> list[AssignedTask]:
        """List tasks left RUNNING for startup or shutdown recovery."""
        async with self._operation():
            cursor = await self._db.conn.execute(
                f"SELECT {_TASK_COLS} FROM assigned_task WHERE status = 'running' "
                "ORDER BY created_at ASC"
            )
            rows = await cursor.fetchall()
        return [_row_to_task(row) for row in rows]

    async def get_latest_activity_for_task(self, task_id: str) -> Activity | None:
        """Return the newest activity durably linked to an assigned task."""
        async with self._operation():
            cursor = await self._db.conn.execute(
                f"SELECT {_COLS} FROM activity "
                "WHERE json_extract(progress, '$.task_id') = ? "
                "ORDER BY started_at DESC LIMIT 1",
                (task_id,),
            )
            row = await cursor.fetchone()
        return _row_to_activity(row) if row is not None else None


def _row_to_activity(row: aiosqlite.Row) -> Activity:
    return Activity(
        id=row["id"],
        type=ActivityType(row["type"]),
        schedule_block_id=row["schedule_block_id"],
        status=ActivityStatus(row["status"]),
        progress=json.loads(row["progress"]),
        started_at=row["started_at"],
        ended_at=row["ended_at"],
    )


def _row_to_creation_annotation(row: aiosqlite.Row) -> CreationAnnotation:
    return CreationAnnotation(
        id=row["id"],
        activity_id=row["activity_id"],
        selected_text=row["selected_text"],
        selection_start=row["selection_start"],
        selection_end=row["selection_end"],
        comment=row["comment"],
        created_at=row["created_at"],
    )


def _row_to_task(row: aiosqlite.Row) -> AssignedTask:
    return AssignedTask(
        id=row["id"],
        type=AssignedTaskType(row["type"]),
        status=AssignedTaskStatus(row["status"]),
        url=row["url"],
        book_id=row["book_id"],
        target_paragraph=row["target_paragraph"],
        checkpoint=json.loads(row["checkpoint"]),
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
