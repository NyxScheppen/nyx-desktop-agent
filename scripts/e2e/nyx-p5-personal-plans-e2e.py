"""Verify personal plans through the role API, chat, clock ticks and restart."""

import argparse
import asyncio
import json
import runpy
import sys
import tempfile
import time
from contextlib import ExitStack
from copy import copy
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from nyx.config import load_config  # noqa: E402
from nyx.enums import EventType, TickType  # noqa: E402
from nyx.events.event import SECONDS_PER_DAY  # noqa: E402
from nyx.llm.client import LlmClient  # noqa: E402
from nyx.policy import policy  # noqa: E402
from nyx.timezone import USER_TIMEZONE  # noqa: E402

CONTINUITY = runpy.run_path(
    str(Path(__file__).with_name("nyx-p5-companion-continuity-e2e.py"))
)
SUPPORT = CONTINUITY["support"]
PREFIX = "/api/characters/nyx/plans"


class Clock:
    now = datetime(2033, 1, 7, 16, 35, tzinfo=USER_TIMEZONE).timestamp()

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)

    def local(self, offset=0):
        return datetime.fromtimestamp(self.now + offset, USER_TIMEZONE).isoformat(
            timespec="minutes"
        )[:16]


class Model(SUPPORT["Model"]):
    def __init__(self, real):
        super().__init__()
        self.real = real
        self.calendar_case = {}

    def fork(self):
        return copy(self)

    async def complete(self, messages, **kwargs):
        kind = kwargs["output_type"]
        if self.calendar_case and self.real is not None and kind in {
            "reason", "plan", "tool", "reply", "review_plan",
        }:
            self.calls.append((kind, kwargs["correlation_id"], messages))
            return await self.real.complete(messages, **kwargs)
        if self.real is not None and kwargs["output_type"] == "reply":
            self.calls.append((kwargs["output_type"], kwargs["correlation_id"], messages))
            return await self.real.complete(messages, **kwargs)
        output = await super().complete(messages, **kwargs)
        if self.calendar_case and kind == "reason":
            output.content = json.dumps({"summary": "处理日程请求", "next_action": "tools"})
        if self.calendar_case and kind == "tool":
            rounds = sum(
                name == "tool" and key == kwargs["correlation_id"]
                for name, key, _ in self.calls
            )
            call = self.calendar_call(rounds)
            output.tool_calls = [call] if call else []
        if kind == "reflection":
            output.content = json.dumps({"summary": "Fixture reflection", "patches": []})
        return output

    def calendar_call(self, rounds):
        phase = self.calendar_case["phase"]
        title = "蓝桉答辩彩排"
        if phase == "repeat_create":
            return {"name": "create_calendar_event", "args": {
                "title": "背单词", "start": "2033-01-31T16:00",
                "end": "2033-01-31T17:00", "remind": True,
                "repeat_daily": True, "repeat_until": "2033-02-02",
            }} if rounds == 1 else None
        if phase == "repeat_lookup":
            return {"name": "list_calendar_events", "args": {
                "day": "2033-02-02",
            }} if rounds == 1 else None
        if phase == "create" and rounds == 1:
            return {"name": "create_calendar_event", "args": {
                "title": title, "start": "2033-01-08T14:00",
                "end": "2033-01-08T15:00", "remind": True,
            }}
        if phase != "create" and rounds == 1:
            args = {"title": title}
            if phase != "ambiguous":
                args["day"] = "2033-01-08"
            return {"name": "list_calendar_events", "args": args}
        target = self.calendar_case["target"]
        if rounds != 2 or target is None:
            return None
        args = {"id": target["id"], "version": target["version"]}
        if phase == "move":
            return {"name": "update_calendar_event", "args": {
                **args, "start": "2033-01-08T16:30",
            }}
        if phase == "delete":
            return {"name": "delete_calendar_event", "args": args}
        return None


async def put(client, identity, data, version=None, *, status=200):
    version_query = {"version": version} if version is not None else {}
    response = await client.put(
        f"{PREFIX}/{identity}", params=version_query, json=data,
    )
    assert response.status_code == status, (response.status_code, response.text)
    return response.json()


async def tick(app):
    await CONTINUITY["tick"](
        app, TickType.SCHEDULED_INTERACTION_CHECK,
        "expression.scheduled_interaction_check",
    )


async def messages(app):
    return {
        event.id: event for event in await app.bus.list_events(
            event_type=EventType.INITIATE_CHAT
        )
        if "plan_id" in event.content
    }


async def assert_nudge(app, identity, reason, title):
    before = await messages(app)
    await tick(app)
    after = await messages(app)
    sent = [event for key, event in after.items() if key not in before]
    assert len(sent) == 1 and sent[0].content["plan_id"] == identity, sent
    assert sent[0].content["content"] == policy(
        "initiative", "plans.nudges", dict[str, str]
    )[reason].format(title=title)


async def trajectory(folder, clock, model):
    event_id, checkpoint_id, stale_id, combined_id, expired_id, long_id = (
        str(uuid4()) for _ in range(6)
    )
    grace = policy("initiative", "plans.event_grace_minutes", int) * 60
    cooldown = policy("initiative", "defaults.cooldown_minutes", int) * 60
    stale_days = policy("initiative", "plans.stale_days", dict[str, int])
    start = clock.now
    checkpoint = clock.local(2 * 3600)
    event = {
        "kind": "event", "title": "红杉口试", "start": clock.local(300),
        "end": clock.local(3600), "remind": True,
    }
    goal = {"kind": "short_goal", "title": "初稿", "progress": "写好提纲"}
    async with SUPPORT["fixture"](folder, model, fast=True) as (app, client, _):
        first = await put(client, event_id, event)
        assert await put(client, event_id, event) == first
        invalid = {**event, "end": event["start"]}
        await put(client, event_id, invalid, first["version"], status=422)
        assert (await client.get(PREFIX)).json() == [first]
        nyx_plans = await client.get("/api/characters/nyx/plans")
        assert nyx_plans.status_code == 200 and nyx_plans.json() == [first]
        assert (await client.get("/api/characters/alice/plans")).status_code == 404
        async with SUPPORT["stream"](client) as stream:
            reply = await CONTINUITY["main_chat"](
                app, client, stream, "我的红杉口试几点开始？请只说具体时间。",
                timeout=90,
            )
        prompts = [
            entry["content"] for kind, _, entries in model.calls if kind == "reply"
            for entry in entries
        ]
        assert any('"title": "红杉口试"' in prompt and "16:40" in prompt
                   for prompt in prompts)
        if model.real is not None:
            assert "16:40" in reply.content["content"] or "16：40" in reply.content["content"]
        print("PASS calendar API, reply context and configured model"
              if model.real else "PASS calendar API and reply context", flush=True)

        checkpoint_goal = {
            **goal, "checkpoint": checkpoint, "start": clock.local(),
            "end": clock.local(4 * 3600),
        }
        checked = await put(client, checkpoint_id, checkpoint_goal)
        assert checked["start"].startswith(checkpoint_goal["start"])
        assert checked["end"].startswith(checkpoint_goal["end"])
        await put(client, checkpoint_id, {**checkpoint_goal, "start": None},
                  checked["version"], status=422)
        reversed_interval = {**checkpoint_goal, "end": checkpoint_goal["start"]}
        await put(client, checkpoint_id, reversed_interval, checked["version"], status=422)
        legacy = await put(client, checkpoint_id, {**goal, "checkpoint": checkpoint},
                           checked["version"])
        assert (legacy["start"], legacy["end"]) == (checked["start"], checked["end"])
        checked = legacy
        open_goal = await put(client, long_id, {
            "kind": "long_goal", "title": "山地训练", "start": clock.local(),
        })
        assert open_goal["start"].startswith(clock.local()) and open_goal["end"] is None
        await put(client, combined_id, {
            **goal, "title": "作品集",
            "checkpoint": clock.local(stale_days["short_goal"] * SECONDS_PER_DAY),
        })
        missed = {**event, "title": "已过时段", "start": clock.local(-120),
                  "end": clock.local(-60)}
        await put(client, expired_id, missed)
        clock.now += 60
        stale = await put(client, stale_id, {**goal, "title": "词汇"})

        clock.now = start + 300 + grace
        await tick(app)
        assert not await messages(app)
        clock.now += 1
        assert app.initiative is not None
        candidate = await app.initiative.plans.next_nudge(clock.now)
        assert candidate is not None
        with patch.object(app.initiative.plans, "record_nudge",
                          side_effect=RuntimeError("injected receipt failure")):
            try:
                await app.expression.send_plan_nudge(candidate)
            except RuntimeError as error:
                assert str(error) == "injected receipt failure"
            else:
                raise AssertionError("failed receipt was treated as committed")
        assert not await messages(app)
        await assert_nudge(app, event_id, "event", event["title"])
        await tick(app)
        assert len(await messages(app)) == 1
        clock.now = start + 2 * 3600 + 1
        await assert_nudge(app, checkpoint_id, "checkpoint", goal["title"])
        await put(client, checkpoint_id, {**checkpoint_goal, "completed": True},
                  checked["version"])
        assert len(await messages(app)) == 2

        clock.now = start + stale_days["short_goal"] * SECONDS_PER_DAY + 1
        # An edit between selection and commit invalidates the old candidate.
        pending = await app.initiative.plans.next_nudge(clock.now)
        assert pending is not None and pending.plan.id == combined_id
        changed = await put(client, combined_id, {
            **goal, "title": "作品集", "checkpoint": clock.local(-1),
        }, pending.plan.version)
        assert not await app.expression.send_plan_nudge(pending)
        assert changed["version"] != pending.plan.version
        clock.now += cooldown
        await assert_nudge(app, combined_id, "combined", "作品集")
        await tick(app)
        assert len(await messages(app)) == 3
        clock.now += cooldown
        await assert_nudge(app, stale_id, "stale", "词汇")
        latest = next(item for item in (await client.get(PREFIX)).json()
                      if item["id"] == stale_id)
        await put(client, stale_id, {**goal, "title": "词汇", "progress": "已复习第一组"},
                  latest["version"])
        await put(client, stale_id, goal, stale["version"], status=409)
        async with SUPPORT["stream"](client) as stream:
            progress = await CONTINUITY["main_chat"](
                app, client, stream, "我的词汇目标，最新记录里复习到了第几组？",
                timeout=90,
            )
        assert any('"progress": "已复习第一组"' in entry["content"]
                   for kind, _, entries in model.calls if kind == "reply"
                   for entry in entries)
        if model.real is not None:
            assert "第一组" in progress.content["content"]
        before_restart = set(await messages(app))
        print("PASS strict threshold, cooldown, independent and combined nudges", flush=True)

    async with SUPPORT["fixture"](folder, model, fast=True) as (app, client, _):
        await tick(app)
        assert set(await messages(app)) == before_restart
        clock.now += stale_days["short_goal"] * SECONDS_PER_DAY + 1
        await assert_nudge(app, stale_id, "stale", "词汇")
        item = next(item for item in (await client.get(PREFIX)).json()
                    if item["id"] == stale_id)
        deleted = await client.delete(f"{PREFIX}/{stale_id}",
                                      params={"version": item["version"]})
        assert deleted.status_code == 204
        assert stale_id not in {item["id"] for item in (await client.get(PREFIX)).json()}
        clock.now = start + stale_days["long_goal"] * SECONDS_PER_DAY + 1
        long_goal = next(item for item in (await client.get(PREFIX)).json()
                         if item["id"] == long_id)
        assert (long_goal["start"], long_goal["end"]) == (open_goal["start"], None)
        await assert_nudge(app, long_id, "stale", "山地训练")
        print("PASS restart deduplication, progress reset and deletion", flush=True)


async def recurring_calendar(folder, clock, real=None):
    model = Model(real)
    today = datetime(2033, 1, 31, 15, tzinfo=USER_TIMEZONE)
    clock.now = today.timestamp()
    async with SUPPORT["fixture"](folder, model, fast=True) as (app, client, _):
        await calendar_turn(
            app, client, model, "repeat_create",
            "从1月31日开始，每天下午4点到5点背单词，日程重复至2月2日，并开启催促。",
        )
        stored, = (await client.get(PREFIX)).json()
        assert stored["repeat_daily"] and stored["repeat_until"] == "2033-02-02"
        assert "occurrence_day" not in stored
        identity = stored["id"]
        query = {"start": "2033-01-31", "end": "2033-02-04"}
        events = (await client.get(PREFIX, params=query)).json()
        assert [item["occurrence_day"] for item in events] == [
            "2033-01-31", "2033-02-01", "2033-02-02",
        ]
        assert all(item["start"][11:16] == "16:00" for item in events)
        assert all(item["series_start"] == stored["start"] for item in events)
        await calendar_turn(
            app, client, model, "repeat_lookup", "查询我2月2日的日程。",
        )
        assert any("2033-02-02T16:00" in entry["content"]
                   for kind, _, entries in model.calls if kind == "reply"
                   for entry in entries)

        async def complete(day, version, completed, expected):
            response = await client.patch(
                f"{PREFIX}/{identity}/occurrences/{day}",
                params={"version": version}, json={"completed": completed},
            )
            assert response.status_code == expected, response.text
            return response.json()

        version = stored["version"]
        await complete("2033-02-03", version, True, 422)
        marked = await complete("2033-02-01", version, True, 200)
        await complete("2033-02-02", version, True, 409)
        assert marked["completed"]
        events = (await client.get(PREFIX, params=query)).json()
        assert [item["completed"] for item in events] == [False, True, False]
        last = await complete("2033-02-02", marked["version"], True, 200)
        reopened = await complete("2033-02-02", last["version"], False, 200)
        assert not reopened["completed"]
        await put(client, str(uuid4()), {
            "kind": "event", "title": "截止日过早", "start": "2033-02-02T16:00",
            "end": "2033-02-02T17:00", "repeat_daily": True,
            "repeat_until": "2033-02-01",
        }, status=422)
        open_id = str(uuid4())
        open_series = await put(client, open_id, {
            "kind": "event", "title": "每日拉伸", "start": "2033-01-31T21:00",
            "end": "2033-01-31T21:30", "repeat_daily": True,
        })
        future = (await client.get(PREFIX, params={
            "start": "2037-07-31", "end": "2037-08-01",
        })).json()
        assert len(future) == 1 and future[0]["id"] == open_id
        assert future[0]["start"].startswith("2037-07-31T21:00")
        removed = await client.delete(f"{PREFIX}/{open_id}",
                                      params={"version": open_series["version"]})
        assert removed.status_code == 204

        grace = policy("initiative", "plans.event_grace_minutes", int)
        clock.now = (today + timedelta(hours=1, minutes=grace + 1)).timestamp()
        await assert_nudge(app, identity, "event", "背单词")
        await tick(app)
        assert len(await messages(app)) == 1

    async with SUPPORT["fixture"](folder, model, fast=True) as (app, client, _):
        await put(client, identity, {
            "kind": "event", "title": "背单词", "start": "2033-01-31T15:55",
            "end": "2033-01-31T17:00", "remind": True,
            "repeat_daily": True, "repeat_until": "2033-02-02",
        }, reopened["version"])
        await tick(app)
        assert len(await messages(app)) == 1
        clock.now += SECONDS_PER_DAY
        await tick(app)
        assert len(await messages(app)) == 1
        clock.now += SECONDS_PER_DAY
        await assert_nudge(app, identity, "event", "背单词")
        clock.now += SECONDS_PER_DAY
        await tick(app)
        assert len(await messages(app)) == 2
    print("PASS recurring chat, cross-month expansion, per-day completion and nudges"
          + (" with the configured model" if real else ""), flush=True)


async def main(real_model):
    real = None
    if real_model:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
        real = LlmClient.from_config(load_config().llm)
    clock = Clock()
    with tempfile.TemporaryDirectory(prefix="nyx-personal-plans-") as directory:
        with ExitStack() as stack:
            for module in ("api.routes", "runtime", "events.event", "expression.facade"):
                stack.enter_context(patch(f"nyx.{module}.time", clock))
            await trajectory(Path(directory) / "plans", clock, Model(real))
            clock.now = Clock.now
            await calendar_lookup(Path(directory) / "lookup", Model(real))
            await calendar_chat(Path(directory) / "chat", Model(real))
            await recurring_calendar(Path(directory) / "recurring", clock, real)


async def calendar_turn(app, client, model, phase, message, target=None):
    model.calendar_case.update(phase=phase, target=target)
    async with SUPPORT["stream"](client) as stream:
        return await CONTINUITY["main_chat"](
            app, client, stream, message, timeout=150,
        )


async def calendar_chat(folder, model):
    title = "蓝桉答辩彩排"
    async with SUPPORT["fixture"](folder, model, fast=True) as (app, client, _):
        registry = app.expression._tools
        finish = registry.finish_execution
        atomic_receipts = []

        async def check_receipt(log_id, result, error):
            if isinstance(result, dict) and result.get("applied") is True:
                saved = await registry.get_execution(log_id)
                assert saved and json.loads(saved["result_json"]) == result
                atomic_receipts.append(result["operation"])
            await finish(log_id, result, error)

        async def say(phase, message, target=None):
            return await calendar_turn(app, client, model, phase, message, target)

        with patch.object(registry, "finish_execution", check_receipt):
            created = await say("create", f"把明天下午两点到三点的{title}加进我的日程表，开启这条日程的催促。")
            events = (await client.get(PREFIX)).json()
            assert len(events) == 1, (events, created.content, [call[0] for call in model.calls])
            item = events[0]
            assert item["title"] == title and item["remind"], item
            assert item["start"].startswith("2033-01-08T14:00"), item
            assert item["end"].startswith("2033-01-08T15:00"), item
            print("PASS chat creates the same calendar event shown by the panel API",
                  flush=True)

            await say("move", f"把日程表里1月8日的{title}改到下午四点半，时长照旧。", item)
            moved = (await client.get(PREFIX)).json()
            assert len(moved) == 1 and moved[0]["id"] == item["id"], moved
            assert moved[0]["start"].startswith("2033-01-08T16:30"), moved
            assert moved[0]["end"].startswith("2033-01-08T17:30"), moved
            assert moved[0]["remind"] and moved[0]["version"] > item["version"], moved
            print("PASS chat reschedules in place and preserves duration and reminder",
                  flush=True)

            duplicate = await put(client, str(uuid4()), {
                "kind": "event", "title": title, "start": "2033-01-09T15:00",
                "end": "2033-01-09T16:00", "remind": True,
            })
            clarification = await say("ambiguous", f"把日程表里的{title}删掉。")
            if model.real is not None:
                body = clarification.content["content"]
                assert "？" in body or "?" in body, body
            assert len((await client.get(PREFIX)).json()) == 2
            await say("delete", "就1月8日那条。", moved[0])
            assert (await client.get(PREFIX)).json() == [duplicate]
            assert atomic_receipts == ["create", "update", "delete"]
            print("PASS ambiguous delete leaves both events and a clarified delete "
                  "commits one event with its tool receipt", flush=True)


async def calendar_lookup(folder, model):
    async with SUPPORT["fixture"](folder, model, fast=True) as (app, client, _):
        page_size = policy("initiative", "calendar_tools.page_size", int)
        fixtures = [
            ("去年复盘", "2032-12-31T14:00", "2032-12-31T15:00", True),
            ("午夜前结束", "2033-01-06T23:00", "2033-01-07T00:00", False),
            ("跨夜值班", "2033-01-06T23:30", "2033-01-07T03:00", False),
            ("今日体能课", "2033-01-07T18:00", "2033-01-07T20:00", False),
            ("蓝桉答辩彩排", "2033-01-09T15:00", "2033-01-09T16:00", False),
        ]
        dates = [date(2033, 2, 1) + timedelta(days=n)
                 for n in range(2 * page_size - len(fixtures) + 2)]
        extra = [(f"工坊课程{n}", f"{day}T18:00", f"{day}T20:00", False)
                 for n, day in enumerate(dates, 1)]
        created = []
        for name, start, end, completed in [*fixtures, *extra]:
            item = await put(client, str(uuid4()), {
                "kind": "event", "title": name, "start": start,
                "end": end, "completed": completed,
            })
            created.append(item)
        goal = "日程查询应排除的目标"
        await put(client, str(uuid4()), {"kind": "short_goal", "title": goal})
        count = len(fixtures) + len(extra)

        async def inspect_list(phase, message, first, last, names):
            reply = await calendar_turn(
                app, client, model, phase, message,
            )
            assert not any(
                kind in {"tool", "reply"} and correlation == reply.correlation_id
                for kind, correlation, _ in model.calls
            )
            page_heading = policy("expression", "tool_pipeline.reply.calendar.page", str)
            matched = len(names) if phase == "list_today" else count
            heading = page_heading.format(count=matched, first=first, last=last)
            _, found, facts = reply.content["content"].partition(heading)
            assert found, (phase, reply.content)
            lines = facts.splitlines()[1:]
            assert len(lines) == len(names) and all(
                f"「{name}」" in line for line, name in zip(lines, names, strict=True)
            ), lines

        ordered = [name for name, *_ in (*fixtures, *extra)]
        await inspect_list(
            "list_all", "全部的日程吧。",
            1, page_size, ordered[:page_size],
        )
        first = created[0]
        response = await client.delete(
            f"{PREFIX}/{first['id']}", params={"version": first["version"]},
        )
        assert response.status_code == 204
        ordered.pop(0)
        count -= 1
        page_start = page_size - 1
        for offset in range(page_start, count, page_size):
            stop = min(offset + page_size, count)
            await inspect_list(
                "list_next", "下一页。", offset + 1, stop, ordered[offset:stop],
            )
        await inspect_list(
            "list_today", "我今天有哪些日程？", 1, 2,
            ["跨夜值班", "今日体能课"],
        )
        print("PASS all calendar events in chronological pages and Beijing day overlap",
              flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real-model", action="store_true")
    asyncio.run(main(parser.parse_args().real_model))
