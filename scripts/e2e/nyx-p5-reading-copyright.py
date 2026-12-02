"""Exercise copyright-page filtering on persisted books through the reading API."""

# pyright: reportPrivateUsage=false
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from nyx.config import Config  # noqa: E402
from nyx.enums import EventType, ReadingBehavior  # noqa: E402
from nyx.main import build_app, build_app_context  # noqa: E402
from nyx.memory.facade import build_source_topic  # noqa: E402
from nyx.memory.store import MemoryStore  # noqa: E402
from nyx.reading.segmenter import Segment  # noqa: E402
from nyx.types import BookSection, LLMOutput  # noqa: E402

COPYRIGHT = "图书在版编目（CIP）数据"
ISBN = "ISBN 978-7-80745-082-5"
PREFACE = "前言介绍了史料的来源。"
BODY = "这篇正文讨论印刷史与 ISBN 的来历。"


class Model:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def can_initiate(self) -> bool:
        return True

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        module: str,
        output_type: str,
        correlation_id: str,
        **_options: Any,
    ) -> LLMOutput:
        prompt = str(messages[-1]["content"])
        self.calls.append((output_type, prompt))
        if output_type == "source_digest":
            content = json.dumps(
                {
                    "summary": "史料和印刷史",
                    "themes": [],
                    "content_category": "nonfiction",
                    "points": [],
                }
            )
        elif output_type == "reading_note":
            content = json.dumps({"content": "我在读印刷史。", "summary": "印刷史"})
        else:
            content = "这些印刷资料从哪里来？"
        return LLMOutput(module, output_type, "reading-test", content, correlation_id)


async def matching_embedding(_text: str) -> list[float]:
    return [1.0, 0.0, 0.0]


async def main() -> None:
    model = Model()
    with (
        tempfile.TemporaryDirectory(prefix="nyx-reading-copyright-") as directory,
        patch.dict(os.environ, {"NYX_WORKSPACE": directory, "NYX_DB": ":memory:",
                               "NYX_DATABASE_URL": "", "NYX_AUTH_TOKEN": "",
                               "NYX_PUBLIC_ORIGIN": ""}),
        patch("nyx.app_context.LlmClient.from_config", return_value=model),
        patch("nyx.app_context.build_embed", return_value=matching_embedding),
    ):
        app = await build_app_context(Config())
        assert app.database is not None
        try:
            store = app.reading._store
            copyright_page = BookSection("书首 / 版权页", "copyright.xhtml", "", "toc")
            body_section = BookSection("印刷史与版权", "body.xhtml", "", "toc")
            book, inserted = await store.insert_book_with_paragraphs(
                "印刷史", "示例作者", "book.epub", uuid4().hex,
                [
                    Segment(COPYRIGHT, True, section=copyright_page),
                    Segment(ISBN, False, section=copyright_page),
                    Segment(PREFACE, True),
                    Segment(BODY, True, section=body_section),
                ],
            )
            assert inserted
            topic = build_source_topic("book", book.id)
            body_with_preface = f"{PREFACE}\n{BODY}"
            historical_source = f"{COPYRIGHT}\n{body_with_preface}"
            old_chunk = await app.memory.record_reading_evidence(
                topic, book.title, historical_source, "historical-block",
                book_id=book.id,
            )
            assert old_chunk is not None
            semantic_match = await app.memory.record_reading_evidence(
                topic, book.title, body_with_preface, "dedup-probe", book_id=book.id
            )
            assert semantic_match == old_chunk
            await store.update_memory_state(book.id, {
                "cursor": {"paragraph_index": 1, "char_offset": 0},
                "pending": {
                    "cursor": {"paragraph_index": 4, "char_offset": 0},
                    "source_text": "\n".join((COPYRIGHT, ISBN, PREFACE)),
                    "block_key": "legacy-unfinished-block",
                },
            })
            memory_store = MemoryStore(app.database)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=build_app(app)),
                base_url="http://127.0.0.1:8000",
            ) as client:
                paragraphs = (await client.get(
                    f"/api/books/{book.id}/paragraphs", params={"from": 1, "to": 4}
                )).raise_for_status().json()
                assert [item["index"] for item in paragraphs] == [1, 2, 3, 4]
                texts = [item["text"] for item in paragraphs]
                assert texts == [COPYRIGHT, ISBN, PREFACE, BODY]
                progress = (await client.put(f"/api/progress/{book.id}", json={
                    "user_position": 2, "nyx_position": 2, "reading_speed": 30,
                    "expected_revision": 0,
                })).raise_for_status().json()
                assert progress["user_position"] == progress["nyx_position"] == 2
                with patch("nyx.reading.facade.check_triggers",
                           return_value=[ReadingBehavior.QUESTION_KNOWLEDGE]):
                    for index in (1, 2, 4):
                        triggered = (await client.post("/api/impulse/evaluate", json={
                            "book_id": book.id,
                            "paragraph_index": index,
                            "last_paragraph_index": index - 1,
                        })).raise_for_status().json()
                        expected = [] if index < 4 else ["question_knowledge"]
                        assert triggered == {"triggered": expected}, triggered
                        if index == 2:
                            assert await app.reading.drain()
                            assert not model.calls
                assert await app.reading.drain()
                questions = await app.bus.list_events(
                    event_type=EventType.READING_QUESTION
                )
                assert [event.content["paragraph_index"] for event in questions] == [4]
                note = (await client.post("/api/notes/user", json={
                    "book_id": book.id,
                    "paragraph_id": paragraphs[1]["id"],
                    "content": "这条书号是哪个版本的？",
                })).raise_for_status().json()
                annotation = (await client.post(
                    f"/api/notes/{note['id']}/show-to-nyx"
                )).raise_for_status().json()
                assert annotation["content"]
                assert any(kind == "reading_annotation" and ISBN in prompt
                           for kind, prompt in model.calls)

            await app.reading.read_for_activity(book.id, 4, book.id)
            assert await app.reading.drain()
            chunks = await memory_store.list_knowledge_chunks(source_topic=topic)
            assert {chunk.content for chunk in chunks} == {
                body_with_preface, historical_source
            }
            digested = [
                json.loads(prompt)["source_text"]
                for kind, prompt in model.calls
                if kind == "source_digest"
            ]
            assert digested == [body_with_preface]
            state = await store.get_memory_state(book.id)
            assert state["cursor"] == {"paragraph_index": 5, "char_offset": 0}
            assert state["pending"] is None

            copyright_only, _ = await store.insert_book_with_paragraphs(
                "只有版权页", "", "copyright.epub", uuid4().hex,
                [Segment(COPYRIGHT, True, section=copyright_page)],
            )
            calls_before = list(model.calls)
            await app.reading.read_for_activity(copyright_only.id, 1, copyright_only.id)
            assert await app.reading.drain()
            assert model.calls == calls_before
            state = await store.get_memory_state(copyright_only.id)
            assert state["cursor"] == {"paragraph_index": 2, "char_offset": 0}
        finally:
            await app.reading.quiesce()
            await app.reading.drain()
            await app.database.close()
    print("PASS copyright page, pending replay, source cursor and annotations")


if __name__ == "__main__":
    asyncio.run(main())
