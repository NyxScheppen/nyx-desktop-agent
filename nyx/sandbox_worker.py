"""Business clock and Nyx runtime inside the sandbox process."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import asdict
from importlib import import_module
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi.encoders import jsonable_encoder

from nyx.app_context import _App, build_app_context
from nyx.config import Config, _build
from nyx.enums import EventType
from nyx.events.event import SECONDS_PER_HOUR
from nyx.policy import policy
from nyx.runtime import TickSchedule, root_event
from nyx.subscriptions import subscribe

_LIMIT = policy("eval", "sandbox.recent_limit", int)
_POLL = policy("runtime", "main._TICK_INTERVAL", float)
_MEMORY_INTERVAL = policy("runtime", "runtime.parameters.memory_loop_interval", float)
_CHAT_EVENTS = (
    EventType.USER_MESSAGE,
    EventType.SPEAK,
    EventType.THINK,
    EventType.ASK,
    EventType.INITIATE_CHAT,
    EventType.MUTTER,
)
# OS timers, delivery leases, database coordination and transport stay on real time.
_SANDBOX_CLOCK_MODULES = (
    "activity.facade", "activity.lifecycle", "app_context", "behavior.service",
    "behavior.store", "bootstrap", "desire.lifecycle", "eval.evaluator",
    "events.event", "expression.facade", "expression.pipeline", "expression.prompt",
    "expression.store", "expression.tool_pipeline", "initiative", "inner_life.facade",
    "inner_life.reflection", "memory.conversation_indexing",
    "memory.conversation_retrieval", "memory.facade", "memory.facts",
    "memory.segments", "memory.store", "reading.facade", "reading.store",
    "research.engine", "research.service", "runtime", "tools.calendar",
)


class Clock:
    def __init__(self) -> None:
        self.value = time.time()

    def time(self) -> float:
        return self.value

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


class Worker:
    def __init__(self) -> None:
        self.clock = Clock()
        self.start_time = self.clock.value
        self.app: _App | None = None
        self.bus_task: asyncio.Task[None] | None = None
        self.schedule: TickSchedule | None = None
        self.steps: dict[str, tuple[str, str | None, float | None]] = {}
        self.advanced_target: float | None = None
        self.next_memory = self.start_time + _MEMORY_INTERVAL

    async def execute(self, request: dict[str, Any]) -> dict[str, Any]:
        operation = request["operation"]
        if operation == "start":
            await self.start(request["config"], request["api_key"])
        app = self.app
        if not app or not self.bus_task or self.bus_task.done():
            raise RuntimeError
        if operation == "chat" or operation == "tick":
            identity = str(UUID(request["request_id"]))
            message = request.get("message")
            if operation == "chat" and not isinstance(message, str):
                raise ValueError
            current = self.steps.get(identity)
            if current is None:
                if self.advanced_target is not None:
                    raise RuntimeError
                target = (
                    self.clock.value + SECONDS_PER_HOUR if operation == "tick" else None
                )
                self.steps[identity] = (operation, message, target)
                if isinstance(message, str):
                    await self.chat(app, identity, message)
                else:
                    self.advanced_target = target
            else:
                if current[:2] != (operation, message):
                    raise ValueError
                target = current[2]
                if isinstance(message, str):
                    await self.chat(app, identity, message)
            if target is not None and self.advanced_target == target:
                await self.advance(app, target)
                self.advanced_target = None
            await app.bus.wait_for_deliveries()
        if operation == "prompt":
            found, prompt = await app.eval_store.get_prompt(request["record_id"])
            return {"found": found, "prompt": prompt}
        return await self.snapshot(app)

    async def start(self, raw_config: object, api_key: str) -> None:
        if self.app is not None:
            raise RuntimeError
        config: Config = _build(Config, raw_config)
        config.onebot.enabled = False
        config.vision.enabled = False
        config.exploration.web_enabled = False
        config.llm.api_key_env = policy("eval", "sandbox.model_key_env", str)
        os.environ[config.llm.api_key_env] = api_key
        # This module runs only in a fresh worker. Global time remains untouched.
        for module in _SANDBOX_CLOCK_MODULES:
            setattr(import_module(f"nyx.{module}"), "time", self.clock)
        folder = Path.cwd()
        (folder / "nyx.db").touch(exist_ok=False)
        (folder / "workspace").mkdir()
        app = await build_app_context(
            config,
            canon_files=policy("runtime", "main._CANON_FILES", tuple[str, str]),
            ask_files=policy("runtime", "main._ASK_FILES", tuple[str, ...]),
            sandbox_dir=folder,
        )
        self.app = app
        subscribe(app)
        self.bus_task = asyncio.create_task(app.bus.run())
        self.schedule = TickSchedule(
            app, now=self.clock.value,
            mutter_check_interval=policy(
                "runtime", "main._MUTTER_CHECK_INTERVAL", float,
            ),
            initiate_chat_interval=policy(
                "runtime", "main._INITIATE_CHAT_INTERVAL", float
            ),
            reflect_check_interval=policy(
                "runtime", "main._REFLECT_CHECK_INTERVAL", float
            ),
        )
        await self.schedule.step(self.clock.value)
        await app.bus.wait_for_deliveries()

    async def chat(self, app: _App, identity: str, message: str) -> None:
        existing = await app.bus.get_event(identity)
        if existing is not None:
            if (
                existing.type is not EventType.USER_MESSAGE
                or existing.content.get("message") != message
            ):
                raise ValueError
            return
        event = root_event(
            EventType.USER_MESSAGE, {"message": message, "discussion": None},
        )
        event.id = event.correlation_id = identity
        await app.bus.publish(event)

    async def advance(self, app: _App, target: float) -> None:
        assert self.schedule is not None
        if _POLL <= 0.0 or _MEMORY_INTERVAL <= 0.0:
            raise ValueError
        while self.clock.value < target:
            await app.bus.wait_for_deliveries()
            self.clock.value = min(target, self.clock.value + _POLL)
            await self.schedule.step(self.clock.value)
            if self.clock.value >= self.next_memory:
                await app.memory.maintain_conversation_segments(self.clock.value)
                self.next_memory = self.clock.value + _MEMORY_INTERVAL
        await app.bus.wait_for_deliveries()

    async def snapshot(self, app: _App) -> dict[str, Any]:
        memories = await app.memory.list_memories(include_embedding=False)
        reflections = await app.memory.inner_reflection_memories()
        behavior = (
            await app.behavior.store.list_records("behavior_reflection", _LIMIT)
            if app.behavior else []
        )
        return {
            "started_at": self.start_time,
            "now": self.clock.value,
            "messages": jsonable_encoder(
                await app.bus.recent_in_order(_CHAT_EVENTS, _LIMIT)
            ),
            "activities": jsonable_encoder(await app.activity.get_recent(_LIMIT)),
            "memories": jsonable_encoder([asdict(item) for item in memories[:_LIMIT]]),
            "reflections": jsonable_encoder([
                {"id": item.id, "created_at": item.created_at, "summary": item.summary}
                for item in reflections[:_LIMIT]
            ]),
            "behavior_reflections": [
                {
                    "id": item["id"], "created_at": item["created_at"],
                    "summary": item["experience_content_raw"],
                }
                for item in behavior if item.get("experience_content_raw")
            ],
            "desires": jsonable_encoder(await app.desire.get_all()),
            "eval": jsonable_encoder(await app.eval_store.list_recent(_LIMIT)),
            "tokens": jsonable_encoder(await app.eval_store.total_tokens()),
        }

    async def close(self) -> None:
        if self.app is None:
            return
        try:
            await self.app.activity.quiesce()
            await self.app.bus.close()
        finally:
            if self.bus_task is not None:
                self.bus_task.cancel()
                await asyncio.gather(self.bus_task, return_exceptions=True)