"""Exercise desire-driven dialogue through the runtime and chat API."""

import argparse
import asyncio
import json
import runpy
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from nyx.config import load_config  # noqa: E402
from nyx.desire.store import DesireStore  # noqa: E402
from nyx.enums import (  # noqa: E402
    DesireStatus,
    DesireType,
    EventType,
    GoalAction,
    InteractionKind,
    InteractionStatus,
)
from nyx.llm.client import LlmClient  # noqa: E402
from nyx.runtime import check_initiate_chat, on_user_message  # noqa: E402
from nyx.transports.outbox import TransportOutbox  # noqa: E402

support = runpy.run_path(str(Path(__file__).with_name("nyx-p5-conversation-e2e.py")))
fixture, send, settled = (support[name] for name in ("fixture", "send", "settled"))
GOAL = "听用户讲完一件自己小时候经历的事"
OPENING = "如果你愿意，我想听你讲一件小时候的事。"
BEGIN = "我小时候和姐姐在河边发现了一只小狗。接下来还有事，我分两次说。"
END = "后来下起了大雨，我们把它送回隔壁家。原来那是邻居找了一下午的狗。"
COMPLETE = "我小时候在学校把午饭分给了忘带饭盒的同桌，后来我们成了很好的朋友。"
OFF_TOPIC = "今天的晚饭我打算吃面条。"
REFUSAL = "取消刚才的任务，我不想讲小时候的事。"
MODEL_ERROR = "先等等，我想想从哪说起。"


class Model(support["Model"]):
    def __init__(self, real, timeout):
        super().__init__()
        self.real = real
        self.timeout = timeout

    async def complete(self, messages, **kwargs):
        kind = kwargs["output_type"]
        if self.real is not None and kind in (
            "interaction_goal", "late_initiative_reply"
        ):
            self.calls.append((kind, kwargs["correlation_id"], messages))
            return await self.real.complete(messages, **kwargs)
        output = await super().complete(messages, **kwargs)
        if kind == "desire":
            rest = "欲望类型：rest" in messages[-1]["content"]
            output.content = json.dumps(
                {"description": "休息片刻", "count": 1} if rest else {
                    "description": GOAL, "count": 1, "completion_condition": GOAL,
                }
            )
        elif kind == "initiate_chat":
            assert GOAL in messages[-1]["content"]
            output.content = OPENING
        elif kind == "reflection":
            output.content = json.dumps({"summary": "核对本轮交流", "patches": []})
        elif kind == "reply_disposition":
            output.content = json.dumps({"decision": "recorded"})
        elif kind == "late_initiative_reply":
            evidence = json.loads(messages[1]["content"])
            matches = [
                item["id"] for item in evidence["candidates"]
                if item["opening"] == OPENING and evidence["message"] == COMPLETE
            ]
            output.content = json.dumps(
                {"attempt_id": matches[0] if len(matches) == 1 else None}
            )
        elif kind == "interaction_goal":
            evidence = json.loads(messages[1]["content"])
            assert evidence["goal"] == GOAL and evidence["opening"] == OPENING
            current = evidence["current_turn"]
            if current == [BEGIN]:
                verdict = "in_progress"
            elif current == [END]:
                assert [BEGIN] in [turn["user"] for turn in evidence["previous_turns"]]
                verdict = "satisfied"
            elif current == [COMPLETE]:
                verdict = "satisfied"
            elif current in ([OFF_TOPIC], [REFUSAL]):
                verdict = "unmet"
            else:
                assert current == [MODEL_ERROR], current
                output.content = "invalid JSON"
                return output
            output.content = json.dumps({"verdict": verdict})
        return output

    async def wait_turn(self, app, ids):
        if self.real is not None:
            await support["until"](
                lambda: app.bus.has_effect(ids[0], "expression.user_message"),
                timeout=self.timeout,
            )
        return await settled(app, ids)


async def start(app):
    store = DesireStore(app.database)
    await store.apply_value_delta(DesireType.INTERACTION, 1.0, time.time())
    desires = await app.desire.evaluate()
    desire, = desires
    assert desire.type is DesireType.INTERACTION
    assert desire.goal is not None and desire.goal.action is GoalAction.CONVERSE
    assert desire.goal.completion_condition == GOAL
    await check_initiate_chat(app)
    opening, = await app.expression.pending_questions()
    assert opening.source_id == desire.id and opening.text == OPENING
    return desire.id, opening


async def status(app, desire_id, expected, *, legacy_expiry=False):
    desire = await app.desire.get_desire(desire_id)
    assert desire.status == expected, (expected, desire)
    events = [
        event.type for event in await app.bus.list_events(correlation_id=desire_id)
        if event.type in (EventType.DESIRE_SATISFIED, EventType.DESIRE_EXPIRED)
    ]
    if legacy_expiry:
        assert events.count(EventType.DESIRE_EXPIRED) == 1
        events.remove(EventType.DESIRE_EXPIRED)
    assert events == {
        DesireStatus.ACTIVE: [],
        DesireStatus.AWAITING_REPLY: [],
        DesireStatus.SATISFIED: [EventType.DESIRE_SATISFIED],
        DesireStatus.EXPIRED: [EventType.DESIRE_EXPIRED],
    }[expected]


async def story(folder, model):
    async with fixture(folder, model, fast=True) as (app, client, _):
        outbox = TransportOutbox(app.database, "goal-fixture")
        await outbox.initialize()
        desire_id, opening = await start(app)
        first = await send(client, BEGIN, reply_to=opening.id)
        terminal = await model.wait_turn(app, [first])
        following, = await app.expression.pending_questions()
        assert following.source_id == desire_id and following.id != opening.id
        assert terminal.content["attempt_id"] == following.id
        assert await app.expression.latest_initiate_chat_at() == opening.created_at
        await status(app, desire_id, DesireStatus.ACTIVE)
        await outbox.scan()
        while event := await outbox.claim():
            await outbox.sent(event.id, event.id)
        assert await outbox.quoted_initiative(terminal.id) == following.id
    async with fixture(folder, model, fast=True) as (app, client, _):
        waiting, = await app.expression.pending_questions()
        assert waiting.id == following.id
        second = await send(client, END, reply_to=opening.id)
        await model.wait_turn(app, [second])
        await status(app, desire_id, DesireStatus.SATISFIED)
        assert not await app.expression.pending_questions()
        event = await app.bus.get_event(second)
        await on_user_message(app, event)
        await status(app, desire_id, DesireStatus.SATISFIED)
        assert sum(kind == "interaction_goal" and cid == second
                   for kind, cid, _ in model.calls) == 1


async def reply_outcome(folder, model, text, expected):
    async with fixture(folder, model, fast=True) as (app, client, _):
        desire_id, opening = await start(app)
        target = {"reply_to": opening.id} if text != OFF_TOPIC else {}
        identity = await send(client, text, **target)
        await model.wait_turn(app, [identity])
        await status(app, desire_id, expected)
        assert not any(kind == "reply_disposition" and cid == identity
                       for kind, cid, _ in model.calls)
        if expected is DesireStatus.ACTIVE:
            following, = await app.expression.pending_questions()
            await app.expression.check_timeouts(following.expires_at)
            await status(app, desire_id, DesireStatus.AWAITING_REPLY)
        assert not await app.expression.pending_questions()


async def timeout(folder, model, *, tick, quoted, legacy=False):
    async with fixture(folder, model, fast=True) as (app, client, _):
        desire_id, opening = await start(app)
        old_deadline = time.time() - 3 * 24 * 60 * 60
        async with app.database.transaction() as conn:
            await conn.execute(
                "UPDATE expression_interaction_attempt "
                "SET created_at=?, expires_at=? WHERE id=?",
                (old_deadline - 1, old_deadline, opening.id),
            )
        if tick:
            await app.expression.check_timeouts(time.time())
            await status(app, desire_id, DesireStatus.AWAITING_REPLY)
        if legacy:
            await app.desire.expire(desire_id)
            await status(app, desire_id, DesireStatus.EXPIRED)
        if not quoted:
            unrelated = await send(client, OFF_TOPIC)
            await support["until"](
                lambda: app.bus.has_effect(unrelated, "expression.user_message"),
                timeout=model.timeout if model.real else 15,
            )
            assert await app.bus.get_event(f"{unrelated}:reply-disposition:recorded")
            await status(app, desire_id, DesireStatus.AWAITING_REPLY)
            assert not any(kind == "interaction_goal" and cid == unrelated
                           for kind, cid, _ in model.calls)
        current = await app.expression.register_question(
            "你现在方便一起读书吗？", InteractionKind.CHAT_ASK,
            "current", "current-question",
        )
        target = {"reply_to": opening.id} if quoted else {}
        late = await send(client, COMPLETE, **target)
        terminal = await model.wait_turn(app, [late])
        assert terminal.content["answered_attempt_id"] == opening.id
        await status(app, desire_id, DesireStatus.SATISFIED, legacy_expiry=legacy)
        waiting, = await app.expression.pending_questions()
        assert waiting.id == current
        original = await app.expression._interaction_store.get(opening.id)
        assert original.answer_event_id == late
        await on_user_message(app, await app.bus.get_event(late))
        await status(app, desire_id, DesireStatus.SATISFIED, legacy_expiry=legacy)
        assert sum(kind == "interaction_goal" and cid == late
                   for kind, cid, _ in model.calls) == 1


async def late_continuation(folder, model):
    async with fixture(folder, model, fast=True) as (app, client, _):
        desire_id, opening = await start(app)
        await app.expression.check_timeouts(opening.expires_at)
        first = await send(client, BEGIN, reply_to=opening.id)
        terminal = await model.wait_turn(app, [first])
        continuation = await app.expression._interaction_store.get(
            terminal.content["attempt_id"]
        )
        assert continuation.status is InteractionStatus.EXPIRED
        assert not await app.expression.pending_questions()
        await status(app, desire_id, DesireStatus.AWAITING_REPLY)
    async with fixture(folder, model, fast=True) as (app, client, _):
        second = await send(client, END, reply_to=opening.id)
        terminal = await model.wait_turn(app, [second])
        assert terminal.content["answered_attempt_id"] == continuation.id
        assert not await app.expression.pending_questions()
        await status(app, desire_id, DesireStatus.SATISFIED)


async def refresh(folder, model):
    async with fixture(folder, model, fast=True) as (app, client, _):
        desire_id, opening = await start(app)
        model.pause = "interaction_goal"
        first = await send(client, COMPLETE, reply_to=opening.id)
        await asyncio.wait_for(model.entered.wait(), 15)
        second = await send(client, REFUSAL)
        model.release.set()
        await settled(app, [first, second])
        await status(app, desire_id, DesireStatus.EXPIRED)
        assert not await app.expression.pending_questions()


async def rest(folder, model):
    async with fixture(folder, model, fast=True) as (app, _, _):
        store = DesireStore(app.database)
        await store.apply_value_delta(DesireType.REST, 1.0, time.time())
        desire, = await app.desire.evaluate()
        assert desire.type is DesireType.REST and desire.goal.action is GoalAction.REST

        async def completed():
            stored = await app.desire.get_desire(desire.id)
            return stored.status is DesireStatus.SATISFIED

        await support["until"](completed)
        await status(app, desire.id, DesireStatus.SATISFIED)
        results = await app.bus.list_events(
            event_type=EventType.ACTIVITY_END, correlation_id=desire.id
        )
        assert len(results) == 1 and results[0].content["goal_met"] is True


async def main(real, model_timeout):
    model = Model(real, model_timeout)
    with tempfile.TemporaryDirectory(prefix="nyx-interaction-goals-") as directory:
        path = Path(directory)
        await story(path / "story", model)
        await reply_outcome(path / "complete", model, COMPLETE, DesireStatus.SATISFIED)
        await reply_outcome(path / "off-topic", model, OFF_TOPIC, DesireStatus.EXPIRED)
        await reply_outcome(path / "refusal", model, REFUSAL, DesireStatus.EXPIRED)
        await timeout(path / "quoted-timeout", model, tick=True, quoted=True)
        await timeout(path / "implicit-timeout", model, tick=True, quoted=False)
        if real is None:
            await reply_outcome(
                path / "model-error", model, MODEL_ERROR, DesireStatus.ACTIVE
            )
            await reply_outcome(path / "incomplete", model, BEGIN, DesireStatus.ACTIVE)
            await timeout(path / "late-before-tick", model, tick=False, quoted=True)
            await timeout(
                path / "legacy-timeout", model, tick=True, quoted=True, legacy=True
            )
            await late_continuation(path / "late-continuation", model)
            await refresh(path / "refresh", model)
            await rest(path / "rest", model)
    print("PASS: interaction goals", "configured model" if real else "controlled model")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real-model", action="store_true")
    real_model = None
    model_timeout = 0
    if parser.parse_args().real_model:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
        config = load_config().llm
        real_model = LlmClient.from_config(config)
        model_timeout = 3 * config.timeout
    asyncio.run(main(real_model, model_timeout))
