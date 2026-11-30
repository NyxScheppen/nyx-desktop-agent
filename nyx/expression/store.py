import json
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import aiosqlite

from nyx.db import Database
from nyx.enums import EventType, InteractionKind, InteractionStatus
from nyx.types import InteractionAttempt


@dataclass(frozen=True)
class InitiativeRecord:
    id: str
    text: str
    created_at: float
    status: InteractionStatus | None
    answer_event_id: str | None


class ExpressionInteractionStore:
    """Durable waiting/attempt state for chat, reading questions, and initiative."""

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def db(self) -> Database:
        return self._db

    @asynccontextmanager
    async def _operation(self) -> AsyncGenerator[bool, None]:
        if self._db.in_transaction:
            yield False
            return
        async with self._db.lock:
            yield True

    async def create(self, attempt: InteractionAttempt) -> None:
        async with self._operation() as should_commit:
            await self._db.conn.execute(
                "INSERT INTO expression_interaction_attempt "
                "(id, kind, source_id, correlation_id, text, created_at, "
                "expires_at, status, answered_at, answer_event_id, "
                "failure_reason, paused_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    attempt.id,
                    attempt.kind.value,
                    attempt.source_id,
                    attempt.correlation_id,
                    attempt.text,
                    attempt.created_at,
                    attempt.expires_at,
                    attempt.status.value,
                    attempt.answered_at,
                    attempt.answer_event_id,
                    attempt.failure_reason,
                    attempt.paused_at,
                ),
            )
            if should_commit:
                await self._db.conn.commit()

    async def has_desire_attempt(self, desire_id: str) -> bool:
        async with self._operation():
            row = await (
                await self._db.conn.execute(
                    "SELECT 1 FROM expression_interaction_attempt WHERE kind=? "
                    "AND source_id=? AND status<>? LIMIT 1",
                    (
                        InteractionKind.INITIATE_CHAT.value,
                        desire_id,
                        InteractionStatus.FAILED.value,
                    ),
                )
            ).fetchone()
        return row is not None

    async def get(self, attempt_id: str) -> InteractionAttempt | None:
        async with self._operation():
            cursor = await self._db.conn.execute(
                "SELECT * FROM expression_interaction_attempt WHERE id = ?",
                (attempt_id,),
            )
            row = await cursor.fetchone()
        return _row_to_attempt(row) if row is not None else None

    async def claim_reply(
        self, reply_event_id: str, reply_to: str | None = None
    ) -> InteractionAttempt | None:
        async with self._operation() as should_commit:
            if reply_to is None:
                cursor = await self._db.conn.execute(
                    "SELECT * FROM expression_interaction_attempt "
                    "WHERE answer_event_id = ? AND status IN (?, ?) "
                    "ORDER BY created_at DESC, id DESC LIMIT 1",
                    (
                        reply_event_id,
                        InteractionStatus.CLAIMED.value,
                        InteractionStatus.ANSWERED.value,
                    ),
                )
                owned = await cursor.fetchone()
                if owned is not None:
                    return _row_to_attempt(owned)
            if reply_to is not None:
                target = reply_to
                cursor = await self._db.conn.execute(
                    "SELECT * FROM expression_interaction_attempt WHERE id = ?",
                    (target,),
                )
                selected = await cursor.fetchone()
                if selected is None:
                    return None
                if (
                    selected["answer_event_id"] == reply_event_id
                    and selected["status"]
                    in (
                        InteractionStatus.CLAIMED.value,
                        InteractionStatus.ANSWERED.value,
                    )
                ):
                    return _row_to_attempt(selected)
                if (
                    selected["kind"] == InteractionKind.INITIATE_CHAT.value
                    and selected["status"] == InteractionStatus.ANSWERED.value
                ):
                    cursor = await self._db.conn.execute(
                        "SELECT id FROM expression_interaction_attempt "
                        "WHERE kind=? AND source_id=? AND status=? "
                        "ORDER BY created_at DESC, id DESC LIMIT 1",
                        (selected["kind"], selected["source_id"],
                         InteractionStatus.WAITING.value),
                    )
                    continuation = await cursor.fetchone()
                    if continuation is not None:
                        target = continuation["id"]
            else:
                cursor = await self._db.conn.execute(
                    "SELECT id FROM expression_interaction_attempt "
                    "WHERE status = ? ORDER BY created_at DESC, id DESC LIMIT 2",
                    (InteractionStatus.WAITING.value,),
                )
                rows = list(await cursor.fetchall())
                target = rows[0]["id"] if len(rows) == 1 else None
            if target is None:
                return None
            cursor = await self._db.conn.execute(
                "UPDATE expression_interaction_attempt "
                "SET status = ?, answer_event_id = ? "
                "WHERE id = ? AND status = ?",
                (
                    InteractionStatus.CLAIMED.value,
                    reply_event_id,
                    target,
                    InteractionStatus.WAITING.value,
                ),
            )
            if cursor.rowcount != 1:
                return None
            if should_commit:
                await self._db.conn.commit()
            cursor = await self._db.conn.execute(
                "SELECT * FROM expression_interaction_attempt WHERE id = ?",
                (target,),
            )
            row = await cursor.fetchone()
        return _row_to_attempt(row) if row is not None else None

    async def claim_expired(self, now: float) -> InteractionAttempt | None:
        async with self._operation() as should_commit:
            cursor = await self._db.conn.execute(
                "SELECT id FROM expression_interaction_attempt "
                "WHERE (status = ? OR (status = ? AND answer_event_id IS NULL)) "
                "AND expires_at <= ? "
                "AND paused_at IS NULL "
                "ORDER BY expires_at ASC, id ASC LIMIT 1",
                (InteractionStatus.WAITING.value, InteractionStatus.CLAIMED.value, now),
            )
            row = await cursor.fetchone()
            target = row["id"] if row is not None else None
            if target is None:
                return None
            cursor = await self._db.conn.execute(
                "UPDATE expression_interaction_attempt SET status = ? "
                "WHERE id = ? AND (status = ? OR "
                "(status = ? AND answer_event_id IS NULL))",
                (
                    InteractionStatus.CLAIMED.value,
                    target,
                    InteractionStatus.WAITING.value,
                    InteractionStatus.CLAIMED.value,
                ),
            )
            if cursor.rowcount != 1:
                return None
            cursor = await self._db.conn.execute(
                "SELECT * FROM expression_interaction_attempt WHERE id = ?",
                (target,),
            )
            row = await cursor.fetchone()
            if should_commit:
                await self._db.conn.commit()
        return _row_to_attempt(row) if row is not None else None

    async def finish_answer(self, attempt_id: str, reply_event_id: str) -> bool:
        async with self._operation() as should_commit:
            cursor = await self._db.conn.execute(
                "UPDATE expression_interaction_attempt SET status = ?, "
                "answered_at = ?, answer_event_id = ? "
                "WHERE id = ? AND status = ? AND answer_event_id = ?",
                (
                    InteractionStatus.ANSWERED.value,
                    time.time(),
                    reply_event_id,
                    attempt_id,
                    InteractionStatus.CLAIMED.value,
                    reply_event_id,
                ),
            )
            if should_commit:
                await self._db.conn.commit()
            if cursor.rowcount == 1:
                return True
            cursor = await self._db.conn.execute(
                "SELECT 1 FROM expression_interaction_attempt "
                "WHERE id = ? AND status = ? AND answer_event_id = ?",
                (
                    attempt_id,
                    InteractionStatus.ANSWERED.value,
                    reply_event_id,
                ),
            )
            return await cursor.fetchone() is not None

    async def finish_expired(
        self, attempt_id: str, reply_event_id: str | None = None
    ) -> bool:
        async with self._operation() as should_commit:
            owner = "answer_event_id IS NULL" if reply_event_id is None else (
                "answer_event_id = ?"
            )
            params: tuple[str, ...] = (
                InteractionStatus.EXPIRED.value, attempt_id,
                InteractionStatus.CLAIMED.value,
            )
            if reply_event_id is not None:
                params += (reply_event_id,)
            cursor = await self._db.conn.execute(
                "UPDATE expression_interaction_attempt SET status = ?, "
                "answer_event_id = NULL "
                f"WHERE id = ? AND status = ? AND {owner}",
                params,
            )
            if should_commit:
                await self._db.conn.commit()
        return cursor.rowcount == 1

    async def record_late_answer(
        self, attempt_id: str, reply_event_id: str, reply_at: float
    ) -> InteractionAttempt | None:
        """Attach an admitted explicit reply without reopening the wait."""
        async with self._operation() as should_commit:
            cursor = await self._db.conn.execute(
                "UPDATE expression_interaction_attempt SET status=?, "
                "answered_at=?, answer_event_id=? WHERE id=? AND kind IN (?, ?) "
                "AND (status=? OR (status=? AND answer_event_id IS NULL))",
                (
                    InteractionStatus.ANSWERED.value,
                    reply_at,
                    reply_event_id,
                    attempt_id,
                    InteractionKind.INITIATE_CHAT.value,
                    InteractionKind.SCHEDULED.value,
                    InteractionStatus.EXPIRED.value,
                    InteractionStatus.CLAIMED.value,
                ),
            )
            changed = cursor.rowcount == 1
            if changed and should_commit:
                await self._db.conn.commit()
        return await self.get(attempt_id) if changed else None

    async def list_initiatives(self) -> list[InitiativeRecord]:
        """Read all openings, including legacy events without an attempt row."""
        async with self._operation():
            cursor = await self._db.conn.execute(
                "SELECT id, text, created_at, status, answer_event_id, "
                "NULL AS legacy_content FROM expression_interaction_attempt a "
                "WHERE kind=? AND status!=? AND NOT EXISTS ("
                "SELECT 1 FROM event_log r WHERE r.correlation_id=a.correlation_id "
                "AND r.type IN ('speak', 'ask')) "
                "UNION ALL SELECT e.id, NULL, e.timestamp, NULL, NULL, e.content "
                "FROM event_log e WHERE e.type=? AND NOT EXISTS ("
                "SELECT 1 FROM expression_interaction_attempt a "
                "WHERE a.kind=? AND a.correlation_id=e.correlation_id) "
                "ORDER BY created_at DESC, id DESC",
                (InteractionKind.INITIATE_CHAT.value, InteractionStatus.FAILED.value,
                 EventType.INITIATE_CHAT.value, InteractionKind.INITIATE_CHAT.value),
            )
            rows = await cursor.fetchall()
        records: list[InitiativeRecord] = []
        for row in rows:
            text = row["text"]
            if row["legacy_content"] is not None:
                text = json.loads(row["legacy_content"]).get("content")
            if isinstance(text, str) and text.strip():
                records.append(InitiativeRecord(
                    id=row["id"], text=text, created_at=row["created_at"],
                    status=InteractionStatus(row["status"]) if row["status"] else None,
                    answer_event_id=row["answer_event_id"],
                ))
        return records

    async def list_waiting(self) -> list[InteractionAttempt]:
        async with self._operation():
            cursor = await self._db.conn.execute(
                "SELECT * FROM expression_interaction_attempt "
                "WHERE status = ? ORDER BY created_at ASC, id ASC",
                (InteractionStatus.WAITING.value,),
            )
            rows = await cursor.fetchall()
        return [_row_to_attempt(row) for row in rows]

    async def has_open_initiative(self) -> bool:
        async with self._operation():
            cursor = await self._db.conn.execute(
                "SELECT 1 FROM expression_interaction_attempt WHERE kind=? "
                "AND status IN (?, ?) LIMIT 1",
                (
                    InteractionKind.INITIATE_CHAT.value,
                    InteractionStatus.WAITING.value,
                    InteractionStatus.CLAIMED.value,
                ),
            )
            return await cursor.fetchone() is not None

    async def pause(self, attempt_id: str, now: float) -> InteractionAttempt | None:
        async with self._operation() as should_commit:
            cursor = await self._db.conn.execute(
                "UPDATE expression_interaction_attempt SET paused_at = ? "
                "WHERE id = ? AND status = ? AND paused_at IS NULL "
                "AND expires_at > ?",
                (now, attempt_id, InteractionStatus.WAITING.value, now),
            )
            if cursor.rowcount == 1 and should_commit:
                await self._db.conn.commit()
            cursor = await self._db.conn.execute(
                "SELECT * FROM expression_interaction_attempt WHERE id = ?",
                (attempt_id,),
            )
            row = await cursor.fetchone()
        return _row_to_attempt(row) if row is not None else None

    async def resume(self, attempt_id: str, now: float) -> InteractionAttempt | None:
        async with self._operation() as should_commit:
            cursor = await self._db.conn.execute(
                "SELECT * FROM expression_interaction_attempt WHERE id = ?",
                (attempt_id,),
            )
            row = await cursor.fetchone()
            if row is None or row["status"] != InteractionStatus.WAITING.value:
                return _row_to_attempt(row) if row is not None else None
            paused_at = row["paused_at"]
            if paused_at is None:
                return _row_to_attempt(row)
            remaining = max(0.0, float(row["expires_at"]) - float(paused_at))
            cursor = await self._db.conn.execute(
                "UPDATE expression_interaction_attempt "
                "SET expires_at = ?, paused_at = NULL "
                "WHERE id = ? AND status = ? AND paused_at = ?",
                (
                    now + remaining,
                    attempt_id,
                    InteractionStatus.WAITING.value,
                    paused_at,
                ),
            )
            if cursor.rowcount == 1 and should_commit:
                await self._db.conn.commit()
            cursor = await self._db.conn.execute(
                "SELECT * FROM expression_interaction_attempt WHERE id = ?",
                (attempt_id,),
            )
            row = await cursor.fetchone()
        return _row_to_attempt(row) if row is not None else None

    async def release_claim(
        self, attempt_id: str, reply_event_id: str | None = None
    ) -> bool:
        async with self._operation() as should_commit:
            owner_clause = (
                "answer_event_id IS NULL"
                if reply_event_id is None
                else "answer_event_id = ?"
            )
            params: tuple[object, ...] = (
                InteractionStatus.WAITING.value,
                attempt_id,
                InteractionStatus.CLAIMED.value,
            )
            if reply_event_id is not None:
                params += (reply_event_id,)
            cursor = await self._db.conn.execute(
                "UPDATE expression_interaction_attempt "
                "SET status = ?, answer_event_id = NULL "
                f"WHERE id = ? AND status = ? AND {owner_clause}",
                params,
            )
            if should_commit:
                await self._db.conn.commit()
        return cursor.rowcount == 1

    async def latest_created_at(self, kind: InteractionKind) -> float | None:
        async with self._operation():
            cursor = await self._db.conn.execute(
                "SELECT created_at FROM expression_interaction_attempt a "
                "WHERE kind = ? AND status != ? AND NOT EXISTS ("
                "SELECT 1 FROM event_log r WHERE r.correlation_id=a.correlation_id "
                "AND r.type IN ('speak', 'ask')) "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (kind.value, InteractionStatus.FAILED.value),
            )
            row = await cursor.fetchone()
        return float(row["created_at"]) if row is not None else None


def _row_to_attempt(row: aiosqlite.Row) -> InteractionAttempt:
    return InteractionAttempt(
        id=row["id"],
        kind=InteractionKind(row["kind"]),
        source_id=row["source_id"],
        correlation_id=row["correlation_id"],
        text=row["text"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        status=InteractionStatus(row["status"]),
        answered_at=row["answered_at"],
        answer_event_id=row["answer_event_id"],
        failure_reason=row["failure_reason"],
        paused_at=row["paused_at"],
    )
