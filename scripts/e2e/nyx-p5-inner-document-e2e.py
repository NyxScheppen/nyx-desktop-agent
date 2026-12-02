"""Exercise reflection edits and the fixed topic boundary in an isolated Nyx host."""

import argparse
import asyncio
import json
import runpy
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from nyx.config import load_config  # noqa: E402
from nyx.enums import EventType, Source  # noqa: E402
from nyx.inner_life.store import InnerLifeStore  # noqa: E402
from nyx.llm.client import LlmClient  # noqa: E402
from nyx.policy import policy  # noqa: E402
from nyx.runtime import root_event  # noqa: E402
from nyx.types import InnerTopic  # noqa: E402

support = runpy.run_path(str(Path(__file__).with_name("nyx-p5-conversation-e2e.py")))
READING = (
    "共读札记：过去三个月读了三部小说，我先被漂亮的修辞吸引，但读过就忘了。"
    "三次重读后，最想留下的反而是人物想说却停住的那些短句。"
    "我渐渐明白，省下解释也能让人感到被接住；这改变了我判断文字是否动人的标准。"
)


class Model(support["Model"]):
    def __init__(self, real: LlmClient | None) -> None:
        super().__init__()
        self.real = real
        self.patches: list[dict[str, Any]] = []

    async def complete(self, messages: list[Any], **kwargs: Any) -> Any:
        if kwargs["output_type"] == "reflection" and self.real is not None:
            return await self.real.complete(messages, **kwargs)
        output = await super().complete(messages, **kwargs)
        if kwargs["output_type"] == "reflection":
            output.content = json.dumps(
                {"summary": "重新理解了留白的作用。", "patches": self.patches},
                ensure_ascii=False,
            )
        return output


async def main(real: LlmClient | None) -> None:
    model = Model(real)
    with tempfile.TemporaryDirectory(prefix="nyx-inner-document-") as directory:
        async with support["fixture"](Path(directory), model) as (app, _, _):
            assert app.database is not None
            before = await app.inner_life.get_document()
            identity = next(t for t in before.topics if t.section == "identity")
            aesthetic = next(t for t in before.topics if t.section == "aesthetic")
            questions = next(t for t in before.topics if t.section == "questions")
            legacy = InnerTopic("narrative", "legacy-story-0", "已有个人叙事", "旧稿原文。")
            before = replace(
                before, topics=[t for t in before.topics if t != questions] + [legacy]
            )
            await InnerLifeStore(app.database).upsert_document(before)
            source = await app.memory.record_reading_evidence(
                "local:reflection-fixture", "共读札记", READING, "excerpt"
            )
            assert source is not None
            event = root_event(
                EventType.REFLECTION, {"reason": "reading_revisit"}, Source.INTERNAL
            )
            edit = {
                "op": "set",
                "section": aesthetic.section,
                "id": aesthetic.id,
                "title": aesthetic.title,
                "content": "我现在也看重节制的文字，留白能让我更清楚地感到人物的心意。",
                "reason": "多次重读让我修正了对文字表现力的判断。",
                "evidence": [{"id": f"reading:{source}", "quote": READING}],
            }
            if real is None:
                for invalid, error in (
                    (dict(id="new-topic"), "revision_target_read_only"),
                    (
                        dict(id=legacy.id, section=legacy.section),
                        "revision_target_read_only",
                    ),
                    (
                        dict(id=questions.id, section=questions.section),
                        "revision_target_read_only",
                    ),
                    (dict(section="worldview"), "revision_target_read_only"),
                    (dict(op="remove"), "revise_document_text_9"),
                    (dict(title="擅自改名"), "revision_title_locked"),
                ):
                    conflicting = (
                        edit
                        | {"id": identity.id, "section": identity.section, "title": identity.title}
                        | invalid
                    )
                    model.patches = [edit, conflicting]
                    try:
                        await app.inner_life.apply_event(event)
                    except ValueError as exc:
                        assert str(exc) == policy("inner_life", f"document.copy.{error}", str)
                    else:
                        raise AssertionError(invalid)
                    assert await app.inner_life.get_document() == before
                    assert source in {item.id for item in await app.memory.pending_reading_evidence()}
                    assert not await app.bus.list_events(
                        correlation_id=event.correlation_id, event_type=EventType.REFLECTION_DONE
                    )
                model.patches = [edit]

                _, _, messages = next(
                    call for call in model.calls if call[0] == "reflection"
                )
                prompt = messages[-1]["content"]
                anchors = json.loads(prompt.split("本轮可编辑主题：", 1)[1].splitlines()[0])
                assert {anchor["id"] for anchor in anchors} == {
                    t.id for t in before.topics if t != legacy
                }

            await app.bus.publish(event)
            consumer = "inner_life.reflection"

            async def completed() -> list[Any]:
                return await app.bus.list_events(
                    correlation_id=event.correlation_id, event_type=EventType.REFLECTION_DONE
                )

            timeout = 15 if real is None else 15 + load_config().llm.timeout
            done = await support["until"](completed, timeout=timeout)
            assert len(done) == 1 and done[0].content["document_changed"] is True
            after = await app.inner_life.get_document()
            assert after.revision == before.revision + 1
            assert len(after.topics) == len(before.topics)
            for old, new in zip(before.topics, after.topics, strict=True):
                if old == aesthetic:
                    assert new.content != old.content
                    assert replace(new, content=old.content) == old
                    if real is None:
                        assert new.content == edit["content"]
                else:
                    assert new == old
            assert source not in {item.id for item in await app.memory.pending_reading_evidence()}
            await app.inner_life.apply_event(event, consumer)
            assert await app.inner_life.get_document() == after
            assert len(await completed()) == 1
    mode = "real model" if real is not None else "controlled model"
    print(f"PASS fixed inner-document topics, atomic reflection and replay ({mode})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real-model", action="store_true")
    args = parser.parse_args()
    real = None
    if args.real_model:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
        real = LlmClient.from_config(load_config().llm)
    asyncio.run(main(real))
