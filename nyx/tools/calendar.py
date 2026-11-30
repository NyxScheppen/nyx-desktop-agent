"""Main-conversation tools for personal calendar events."""

import time
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from datetime import time as day_time
from typing import Any

from pydantic import ValidationError

from nyx.behavior.context import tool_execution_id
from nyx.enums import EventType
from nyx.initiative import Initiative
from nyx.planning import CalendarEventInput, PersonalPlan
from nyx.policy import policy
from nyx.timezone import USER_TIMEZONE
from nyx.tools.tool_call_store import ToolCallStore
from nyx.types import Tool


def _day_bounds(day: str) -> tuple[float, float]:
    try:
        value = date.fromisoformat(day)
        if value.isoformat() == day:
            start = datetime.combine(value, day_time.min, USER_TIMEZONE)
            return start.timestamp(), (start + timedelta(days=1)).timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    raise ValueError(policy("initiative", "calendar_tools.invalid_day", str))


def _overlaps(item: PersonalPlan, start: float, end: float) -> bool:
    return (
        item.start_at is not None and item.end_at is not None
        and item.start_at < end and item.end_at > start
    )


def build_calendar_tools(service: Initiative) -> list[Tool]:
    receipts = ToolCallStore(service.db)

    async def list_events(
        day: str | None = None, title: str | None = None,
    ) -> dict[str, object]:
        items = await service.plans.list(events_only=True)
        if day is not None:
            bounds = _day_bounds(day)
            items = [item for item in items if _overlaps(item, *bounds)]
        if title is not None:
            needle = title.strip().casefold()
            items = [item for item in items if needle in item.title.casefold()]
        limit = policy("initiative", "calendar_tools.lookup_limit", int)
        result: dict[str, object] = {
            "events": [item.result() for item in items[:limit]],
            "match_count": len(items),
        }
        if not items:
            result["detail"] = policy("initiative", "calendar_tools.empty", str)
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
    ) -> dict[str, object]:
        async def change(identity: str) -> PersonalPlan:
            fields: dict[str, object] = {
                "kind": "event", "title": title, "start": start, "end": end,
            }
            if remind is not None:
                fields["remind"] = remind
            data = CalendarEventInput.model_validate(fields)
            return await service.plans.save(identity, data, None, time.time())

        return await write("create", change)

    async def update(
        id: str, version: int, title: str | None = None,
        start: str | None = None, end: str | None = None,
        remind: bool | None = None, completed: bool | None = None,
    ) -> dict[str, object]:
        async def change(_identity: str) -> PersonalPlan:
            item = await service.plans.calendar_event(id, version)
            values = {
                "title": title, "start": start, "end": end,
                "remind": remind, "completed": completed,
            }
            updates: dict[str, object] = {
                field: value for field, value in values.items() if value is not None
            }
            if not updates:
                raise ValueError(policy("initiative", "calendar_tools.no_change", str))
            data = service.plans.calendar_edit(item, updates)
            return await service.plans.save(id, data, version, time.time())

        return await write("update", change)

    async def delete(id: str, version: int) -> dict[str, object]:
        async def change(_identity: str) -> PersonalPlan:
            item = await service.plans.calendar_event(id, version)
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
    event = {"title": text, "start": text, "end": text, "remind": boolean}
    return [
        schema("list", {"day": text, "title": text}, [], list_events),
        schema("create", event, ["title", "start", "end"], create),
        schema(
            "update", {**identity, **event, "completed": boolean},
            list(identity), update,
        ),
        schema("delete", identity, list(identity), delete),
    ]
