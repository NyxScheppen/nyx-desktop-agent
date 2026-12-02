"""Main-conversation tools for personal calendar events."""

import math
import time
from bisect import bisect_right
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

from pydantic import ValidationError

from nyx.behavior.context import tool_execution_id
from nyx.enums import EventType
from nyx.initiative import Initiative
from nyx.planning import CalendarEventInput, PersonalPlan, calendar_day_bounds
from nyx.policy import PolicyError, policy
from nyx.tools.tool_call_store import ToolCallStore
from nyx.types import Tool


def _day(day: str) -> date:
    try:
        value = date.fromisoformat(day)
        if value.isoformat() == day:
            return value
    except (ValueError, OverflowError, OSError):
        pass
    raise ValueError(policy("initiative", "calendar_tools.invalid_day", str))


def build_calendar_tools(service: Initiative) -> list[Tool]:
    receipts = ToolCallStore(service.db)
    page_size = policy("initiative", "calendar_tools.page_size", int)
    if page_size <= 0:
        raise PolicyError("initiative:calendar_tools.page_size must be positive")

    async def list_events(
        day: str | None = None, title: str | None = None, *,
        after_start: float | None = None, after_id: str | None = None,
    ) -> dict[str, object]:
        if (after_start is None) != (after_id is None) or (
            after_start is not None and not math.isfinite(after_start)
        ):
            raise ValueError(policy("initiative", "calendar_tools.invalid_cursor", str))
        items = (
            await service.plans.list(events_only=True) if day is None else
            await service.plans.calendar_between(*calendar_day_bounds(_day(day)))
        )
        if title is not None:
            needle = title.strip().casefold()
            items = [item for item in items if needle in item.title.casefold()]
        offset = 0
        if after_start is not None and after_id is not None:
            # Earlier rows can be added or removed while the user reads a page.
            offset = bisect_right(
                items, (after_start, after_id),
                key=lambda item: (
                    item.start_at if item.start_at is not None else math.inf, item.id,
                ),
            )
        page = items[offset:offset + page_size]
        cursor = (
            {"after_start": page[-1].start_at, "after_id": page[-1].id}
            if page else None
        )
        result: dict[str, object] = {
            "match_count": len(items),
            "offset": offset,
            "cursor": cursor,
            "events": [item.result() for item in page],
        }
        if not page:
            result["detail"] = (
                policy("initiative", "calendar_tools.empty_page", str)
                if after_id is not None
                else policy("initiative", "calendar_tools.empty", str)
            )
        return result

    async def write(
        operation: str, change: Callable[[str], Awaitable[PersonalPlan]],
    ) -> dict[str, object]:
        log_id = tool_execution_id.get()
        if log_id is None:
            raise ValueError(policy("initiative", "copy.missing_source", str))
        try:
            async with service.db.transaction() as conn:
                cursor = await conn.execute(
                    "SELECT 1 FROM tool_execution AS e JOIN event_log AS m "
                    "ON m.id=e.correlation_id WHERE e.id=? AND e.status='running' "
                    "AND m.type=?", (log_id, EventType.USER_MESSAGE.value),
                )
                if await cursor.fetchone() is None:
                    raise ValueError(
                        policy("initiative", "copy.missing_source", str)
                    )
                item = await change(log_id)
                result: dict[str, object] = {
                    "applied": True, "operation": operation, "event": item.result(),
                }
                await receipts.finish_execution(log_id, result, None)
                return result
        except ValidationError as error:
            return {"applied": False, "detail": str(error.errors()[0]["msg"])}
        except ValueError as error:
            return {"applied": False, "detail": str(error)}

    async def create(
        title: str, start: str, end: str, remind: bool | None = None,
        repeat_daily: bool | None = None, repeat_until: str | None = None,
    ) -> dict[str, object]:
        async def change(identity: str) -> PersonalPlan:
            fields: dict[str, object] = {
                "kind": "event", "title": title, "start": start, "end": end,
            }
            if remind is not None:
                fields["remind"] = remind
            if repeat_daily is not None:
                fields["repeat_daily"] = repeat_daily
            if repeat_until is not None:
                fields["repeat_until"] = _day(repeat_until)
            data = CalendarEventInput.model_validate(fields)
            return await service.plans.save(identity, data, None, time.time())

        return await write("create", change)

    async def update(
        id: str, version: int, title: str | None = None,
        start: str | None = None, end: str | None = None,
        remind: bool | None = None, completed: bool | None = None,
        repeat_daily: bool | None = None, repeat_until: str | None = None,
        occurrence_day: str | None = None, whole_series: bool = False,
    ) -> dict[str, object]:
        async def change(_identity: str) -> PersonalPlan:
            item = await service.plans.calendar_event(id, version)
            values = {
                "title": title, "start": start, "end": end,
                "remind": remind, "completed": completed,
                "repeat_daily": repeat_daily, "repeat_until": repeat_until,
            }
            updates: dict[str, object] = {
                field: value for field, value in values.items() if value is not None
            }
            if occurrence_day is not None:
                if not whole_series and completed is not None and len(updates) == 1:
                    return await service.plans.complete_occurrence(
                        id, version, _day(occurrence_day), completed,
                    )
                raise ValueError(policy(
                    "initiative", "calendar_tools.occurrence_completion_only", str,
                ))
            if item.repeat_daily and (not whole_series or completed is not None):
                raise ValueError(policy(
                    "initiative", "calendar_tools.series_scope_required", str,
                ))
            if not updates:
                raise ValueError(policy("initiative", "calendar_tools.no_change", str))
            if repeat_until is not None:
                updates["repeat_until"] = _day(repeat_until) if repeat_until else None
            elif repeat_daily is False:
                updates["repeat_until"] = None
            data = service.plans.calendar_edit(item, updates)
            return await service.plans.save(id, data, version, time.time())

        return await write("update", change)

    async def delete(
        id: str, version: int, whole_series: bool = False,
    ) -> dict[str, object]:
        async def change(_identity: str) -> PersonalPlan:
            item = await service.plans.calendar_event(id, version)
            if item.repeat_daily and not whole_series:
                raise ValueError(policy(
                    "initiative", "calendar_tools.series_scope_required", str,
                ))
            await service.plans.remove(id, version)
            return item

        return await write("delete", change)

    def schema(
        name: str,
        properties: dict[str, Any],
        required: list[str],
        handler: Callable[..., Awaitable[Any]],
    ) -> Tool:
        return Tool(
            name=f"{name}_calendar_{'events' if name == 'list' else 'event'}",
            description=policy("initiative", "calendar_tools.descriptions",
                               dict[str, str])[name],
            schema={
                "type": "object", "properties": properties, "required": required,
                "additionalProperties": False,
            },
            handler=handler,
        )

    text = {"type": "string"}
    boolean = {"type": "boolean"}
    identity = {"id": text, "version": {"type": "integer", "minimum": 1}}
    event = {"title": text, "start": text, "end": text, "remind": boolean,
             "repeat_daily": boolean, "repeat_until": text}
    return [
        schema("list", {"day": text, "title": text}, [], list_events),
        schema("create", event, ["title", "start", "end"], create),
        schema(
            "update", {**identity, **event, "completed": boolean,
                       "occurrence_day": text, "whole_series": boolean},
            list(identity), update,
        ),
        schema("delete", {**identity, "whole_series": boolean}, list(identity), delete),
    ]
