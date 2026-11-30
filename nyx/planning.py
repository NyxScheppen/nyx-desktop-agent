"""Personal calendar, goal progress, and durable proactive follow-ups."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as day_time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from nyx.db import Connection, Database
from nyx.events.event import SECONDS_PER_DAY
from nyx.memory.conversation_chunks import text_tokens
from nyx.policy import PolicyError, policy
from nyx.timezone import USER_TIMEZONE

PLAN_NUDGE_ORIGIN = "plan"


class PlanConflict(ValueError):
    def __init__(self) -> None:
        super().__init__(policy("initiative", "plans.copy.conflict", str))


def _parse_time(value: str) -> float:
    try:
        local = datetime.fromisoformat(value)
        if local.tzinfo is None and local.isoformat(timespec="minutes") == value:
            return local.replace(tzinfo=USER_TIMEZONE).timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    raise ValueError(policy("initiative", "plans.copy.invalid_time", str))


def _local_time(value: float | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value, USER_TIMEZONE).isoformat(timespec="minutes")


def _local_input(value: float) -> str:
    return datetime.fromtimestamp(value, USER_TIMEZONE).replace(
        tzinfo=None
    ).isoformat(timespec="minutes")


def calendar_day_bounds(day: date) -> tuple[float, float]:
    start = datetime.combine(day, day_time.min, USER_TIMEZONE)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


class _PlanInput(BaseModel):
    title: str = Field(max_length=policy("initiative", "plans.title_max_chars", int))
    completed: bool = policy("initiative", "plans.completed_default", bool)

    @field_validator("title")
    @classmethod
    def clean_title(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError(policy("initiative", "plans.copy.blank_title", str))
        return value


class CalendarEventInput(_PlanInput):
    kind: Literal["event"]
    start: str
    end: str
    remind: bool = policy("initiative", "plans.event_nudge_default", bool)

    @model_validator(mode="after")
    def check_interval(self) -> CalendarEventInput:
        if _parse_time(self.end) <= _parse_time(self.start):
            raise ValueError(policy("initiative", "plans.copy.invalid_interval", str))
        return self


class GoalInput(_PlanInput):
    kind: Literal["short_goal", "long_goal"]
    start: str | None = None
    end: str | None = None
    checkpoint: str | None = None
    progress: str = Field(
        default="", max_length=policy("initiative", "plans.progress_max_chars", int)
    )

    @field_validator("start", "end", "checkpoint")
    @classmethod
    def check_time(cls, value: str | None) -> str | None:
        if value is not None:
            _parse_time(value)
        return value

    @model_validator(mode="after")
    def check_interval(self) -> GoalInput:
        if self.end is not None:
            if self.start is None:
                raise ValueError(
                    policy("initiative", "plans.copy.goal_start_required", str)
                )
            if self.end <= self.start:
                raise ValueError(
                    policy("initiative", "plans.copy.invalid_goal_interval", str)
                )
        return self


PlanInput = Annotated[CalendarEventInput | GoalInput, Field(discriminator="kind")]


@dataclass(frozen=True)
class PersonalPlan:
    id: str
    kind: str
    title: str
    start_at: float | None
    end_at: float | None
    checkpoint_at: float | None
    progress: str
    progress_at: float
    remind: bool
    completed: bool
    version: int

    def overlaps(self, start: float, end: float) -> bool:
        return (
            self.kind == "event" and self.start_at is not None
            and self.end_at is not None and self.start_at < end and self.end_at > start
        )

    def facts(self) -> dict[str, object]:
        facts: dict[str, object] = {
            "kind": self.kind, "title": self.title, "completed": self.completed,
        }
        if self.kind == "event":
            return {
                **facts,
                "start": _local_time(self.start_at),
                "end": _local_time(self.end_at),
                "remind": self.remind,
            }
        return {
            **facts,
            "start": _local_time(self.start_at),
            "end": _local_time(self.end_at),
            "checkpoint": _local_time(self.checkpoint_at),
            "progress": self.progress,
            "progress_updated_at": self.progress_at,
        }

    def result(self) -> dict[str, object]:
        return {"id": self.id, "version": self.version, **self.facts()}


@dataclass(frozen=True)
class PlanNudge:
    plan: PersonalPlan
    reasons: tuple[tuple[str, float], ...]

    def text(self) -> str:
        reason = self.reasons[0][0] if len(self.reasons) == 1 else "combined"
        return policy("initiative", "plans.nudges", dict[str, str])[reason].format(
            title=self.plan.title
        )


def _plan(row: Any) -> PersonalPlan:
    return PersonalPlan(
        id=row["id"], kind=row["kind"], title=row["title"],
        start_at=row["start_at"], end_at=row["end_at"],
        checkpoint_at=row["checkpoint_at"], progress=row["progress"],
        progress_at=float(row["progress_at"]), remind=bool(row["remind"]),
        completed=bool(row["completed"]), version=int(row["version"]),
    )


class PersonalPlans:
    def __init__(self, db: Database) -> None:
        self._db = db
        event_minutes = policy("initiative", "plans.event_grace_minutes", int)
        checkpoint_minutes = policy("initiative", "plans.checkpoint_grace_minutes", int)
        short_days = policy("initiative", "plans.stale_days.short_goal", int)
        long_days = policy("initiative", "plans.stale_days.long_goal", int)
        self._context_chars = policy("initiative", "plans.context_chars", int)
        if min(event_minutes, checkpoint_minutes) < 0 or min(
            short_days, long_days, self._context_chars,
        ) <= 0:
            raise PolicyError("initiative:plans has invalid durations or context size")
        self._event_grace = timedelta(minutes=event_minutes).total_seconds()
        self._checkpoint_grace = timedelta(minutes=checkpoint_minutes).total_seconds()
        self._short_stale = short_days * SECONDS_PER_DAY
        self._long_stale = long_days * SECONDS_PER_DAY

    @asynccontextmanager
    async def _read(self) -> AsyncGenerator[None]:
        if self._db.in_transaction:
            yield
        else:
            async with self._db.lock:
                yield

    @asynccontextmanager
    async def _write(self) -> AsyncGenerator[Connection, None]:
        if self._db.in_transaction:
            yield self._db.conn
        else:
            async with self._db.transaction() as conn:
                yield conn

    async def list(self, *, events_only: bool = False) -> list[PersonalPlan]:
        query = (
            "SELECT * FROM personal_plan WHERE kind='event' "
            "ORDER BY start_at NULLS LAST, id"
            if events_only else
            "SELECT * FROM personal_plan "
            "ORDER BY completed, start_at NULLS LAST, kind, progress_at DESC, id"
        )
        async with self._read():
            cursor = await self._db.conn.execute(query)
            return [_plan(row) for row in await cursor.fetchall()]

    async def _get(self, identity: str) -> PersonalPlan | None:
        cursor = await self._db.conn.execute(
            "SELECT * FROM personal_plan WHERE id=?", (identity,)
        )
        row = await cursor.fetchone()
        return _plan(row) if row is not None else None

    async def calendar_event(self, identity: str, version: int) -> PersonalPlan:
        async with self._read():
            item = await self._get(identity)
        if (
            item is None or item.kind != "event"
            or type(version) is not int or item.version != version
        ):
            raise PlanConflict()
        return item

    def calendar_edit(
        self, item: PersonalPlan, updates: dict[str, object],
    ) -> CalendarEventInput:
        assert item.start_at is not None and item.end_at is not None
        data = {
            **item.facts(),
            "start": _local_input(item.start_at),
            "end": _local_input(item.end_at),
            **updates,
        }
        if isinstance(start := updates.get("start"), str) and "end" not in updates:
            data["end"] = _local_input(_parse_time(start) + item.end_at - item.start_at)
        return CalendarEventInput.model_validate(data)

    async def save(
        self, identity: str, data: PlanInput, version: int | None, now: float,
    ) -> PersonalPlan:
        start_at = end_at = checkpoint_at = None
        progress = ""
        remind = False
        if isinstance(data, CalendarEventInput):
            start_at, end_at = _parse_time(data.start), _parse_time(data.end)
            remind = data.remind
        else:
            start_at = _parse_time(data.start) if data.start is not None else None
            end_at = _parse_time(data.end) if data.end is not None else None
            checkpoint_at = (
                _parse_time(data.checkpoint) if data.checkpoint is not None else None
            )
            progress = data.progress.strip()
        async with self._write() as conn:
            # Older clients update goals without sending the date fields.
            if (
                version is not None and isinstance(data, GoalInput)
                and not data.model_fields_set.intersection({"start", "end"})
            ):
                existing = await self._get(identity)
                if existing is not None and existing.kind != "event":
                    start_at, end_at = existing.start_at, existing.end_at
            values = (data.kind, data.title, start_at, end_at, checkpoint_at, progress,
                      int(remind), int(data.completed))
            if version is None:
                await conn.execute(
                    "INSERT INTO personal_plan "
                    "(id, kind, title, start_at, end_at, checkpoint_at, progress, "
                    "remind, completed, progress_at, version) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1) "
                    "ON CONFLICT (id) DO NOTHING", (identity, *values, now),
                )
                item = await self._get(identity)
                if item is None or values != (
                    item.kind, item.title, item.start_at, item.end_at,
                    item.checkpoint_at, item.progress, int(item.remind),
                    int(item.completed),
                ):
                    raise PlanConflict()
                return item
            cursor = await conn.execute(
                "UPDATE personal_plan SET progress_at=CASE "
                "WHEN progress<>? OR (completed=1 AND ?=0) "
                "THEN ? ELSE progress_at END, "
                "kind=?, title=?, start_at=?, end_at=?, checkpoint_at=?, progress=?, "
                "remind=?, completed=?, version=version+1 WHERE id=? AND version=? "
                "AND ((kind='event') = (?='event'))",
                (progress, int(data.completed), now, *values, identity, version,
                 data.kind),
            )
            if cursor.rowcount != 1:
                raise PlanConflict()
            updated = await self._get(identity)
            assert updated is not None
            return updated

    async def remove(self, identity: str, version: int) -> None:
        async with self._write() as conn:
            cursor = await conn.execute(
                "DELETE FROM personal_plan WHERE id=? AND version=?",
                (identity, version),
            )
            if cursor.rowcount != 1:
                raise PlanConflict()

    async def next_nudge(self, now: float) -> PlanNudge | None:
        async with self._read():
            cursor = await self._db.conn.execute(
                """WITH potential AS (
                    SELECT id, 'event' AS reason, start_at AS anchor_at,
                           start_at+? AS due_at
                    FROM personal_plan
                    WHERE kind='event' AND completed=0 AND remind=1 AND end_at>?
                    UNION ALL
                    SELECT id, 'checkpoint', checkpoint_at, checkpoint_at+?
                    FROM personal_plan
                    WHERE kind<>'event' AND completed=0 AND checkpoint_at IS NOT NULL
                    UNION ALL
                    SELECT id, 'stale', progress_at,
                           progress_at + CASE kind WHEN 'short_goal'
                               THEN CAST(? AS DOUBLE PRECISION)
                               ELSE CAST(? AS DOUBLE PRECISION) END
                    FROM personal_plan WHERE kind<>'event' AND completed=0
                ), pending AS (
                    SELECT * FROM potential AS p WHERE due_at<? AND NOT EXISTS (
                        SELECT 1 FROM personal_plan_nudge AS n
                        WHERE n.plan_id=p.id AND n.reason=p.reason
                        AND n.anchor_at=p.anchor_at
                    )
                )
                SELECT plan.*, p.reason, p.anchor_at
                FROM pending AS p JOIN personal_plan AS plan ON plan.id=p.id
                WHERE p.id=(SELECT id FROM pending
                            ORDER BY CASE WHEN reason='event' THEN 0 ELSE 1 END,
                                     due_at, id LIMIT 1)
                ORDER BY p.reason""",
                (self._event_grace, now, self._checkpoint_grace,
                 self._short_stale, self._long_stale, now),
            )
            rows = list(await cursor.fetchall())
        if not rows:
            return None
        return PlanNudge(_plan(rows[0]), tuple(
            (str(row["reason"]), float(row["anchor_at"])) for row in rows
        ))

    async def lock_nudge(self, nudge: PlanNudge, now: float) -> bool:
        """Check the live due reasons under the same row lock as plan edits."""
        assert self._db.in_transaction
        cursor = await self._db.conn.execute(
            "UPDATE personal_plan SET version=version WHERE id=? AND version=?",
            (nudge.plan.id, nudge.plan.version),
        )
        return cursor.rowcount == 1 and await self.next_nudge(now) == nudge

    async def record_nudge(self, nudge: PlanNudge, event_id: str) -> None:
        assert self._db.in_transaction
        await self._db.conn.executemany(
            "INSERT INTO personal_plan_nudge VALUES (?, ?, ?, ?)",
            [(nudge.plan.id, reason, anchor, event_id)
             for reason, anchor in nudge.reasons],
        )

    async def context(self, message: str, now: float) -> str:
        today = datetime.fromtimestamp(now, USER_TIMEZONE).date()
        offsets = policy("initiative", "plans.context_dates", dict[str, int])
        dates = {today + timedelta(days=offset) for key, offset in offsets.items()
                 if key in message} or {today}
        today_bounds = calendar_day_bounds(today)
        requested_bounds = [calendar_day_bounds(day) for day in dates]
        terms = set(text_tokens(message))

        def rank(plan: PersonalPlan) -> tuple[bool, bool, bool, bool, bool, int, float]:
            anchor = plan.start_at if plan.start_at is not None else plan.checkpoint_at
            hits = terms.intersection(text_tokens(plan.title))
            active_event = (
                plan.kind == "event" and not plan.completed
                and plan.start_at is not None and plan.end_at is not None
                and plan.start_at <= now < plan.end_at
            )
            matches_day = False
            if anchor is not None:
                start = datetime.fromtimestamp(anchor, USER_TIMEZONE).date()
                matches_day = (
                    start in dates
                    or any(plan.overlaps(*bounds) for bounds in requested_bounds)
                    or start.isoformat() in message
                    or f"{start.month}月{start.day}日" in message
                )
            return (
                not active_event, plan.title not in message, not matches_day,
                not plan.overlaps(*today_bounds), plan.completed,
                -len(hits), abs((anchor if anchor is not None else now) - now),
            )

        budget = self._context_chars
        included: list[str] = []
        plans = sorted(await self.list(), key=rank)
        for plan in plans:
            facts = plan.facts()
            if plan.kind != "event":
                facts["progress_updated_at"] = _local_time(plan.progress_at)
            line = json.dumps(facts, ensure_ascii=False)
            if len(line) + len(",\n") > budget:
                continue
            included.append(line)
            budget -= len(line) + len(",\n")
        heading = policy("initiative", "plans.copy.context", str)
        if len(included) < len(plans):
            heading += "\n" + policy("initiative", "plans.copy.context_truncated", str)
        return heading + "\n[" + ",\n".join(included) + "]"
