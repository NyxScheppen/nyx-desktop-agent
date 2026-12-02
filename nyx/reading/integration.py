# pyright: reportPrivateUsage=false
"""陪读输出缓冲与章末记忆整合。"""

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, cast

from nyx.enums import BoundaryResult, EventType
from nyx.eval.evaluator import Evaluator
from nyx.events.bus import EventBus
from nyx.events.event import internal_event
from nyx.llm.client import LlmClient
from nyx.memory.facade import MemoryFacade, build_source_topic
from nyx.policy import policy
from nyx.reading.epub import is_copyright_section
from nyx.reading.store import ReadingStore
from nyx.types import Paragraph

NYX_BUFFER_MAXLEN = policy("reading", "integration.NYX_BUFFER_MAXLEN", int)
_INTEGRATION_PROMPT_MAX_CHARS = policy(
    "reading", "integration._INTEGRATION_PROMPT_MAX_CHARS", int
)
_SOURCE_BLOCK_CHARS = policy("reading", "integration._SOURCE_BLOCK_CHARS", int)

_READING_NOTE_SYSTEM = policy("reading", "integration._READING_NOTE_SYSTEM", str)


@dataclass
class NyxBufferEntry:
    """进程内、按产生顺序保存的陪读输出。"""

    paragraph_index: int
    content: str
    source: str


def parse_reading_note(raw: str) -> tuple[str, str]:
    """Parse a structured reading-memory response."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(
            policy(
                "reading", "integration.templates.parse_reading_note_text", str
            ).format(p0=type(data).__name__)
        )
    parsed = cast(dict[str, Any], data)
    content = parsed.get("content")
    summary = parsed.get("summary")
    if not isinstance(content, str) or not content:
        raise ValueError(
            policy("reading", "integration.copy.parse_reading_note_text", str)
        )
    if not isinstance(summary, str) or not summary:
        raise ValueError(
            policy("reading", "integration.copy.parse_reading_note_text_2", str)
        )
    return content, summary


class ReadingIntegration:
    """管理 Nyx 陪读 buffer，并在边界处沉淀长期记忆。"""

    def __init__(
        self,
        llm: LlmClient,
        evaluator: Evaluator,
        memory: MemoryFacade,
        bus: EventBus,
        store: ReadingStore | None = None,
        canon: str = "",
    ) -> None:
        self._llm = llm
        self._evaluator = evaluator
        self._memory = memory
        self._bus = bus
        self._store = store
        self._canon = canon
        self._logger = logging.getLogger(__name__)
        self.buffer: dict[str, list[NyxBufferEntry]] = {}
        self._source_locks: dict[str, asyncio.Lock] = {}

    async def sediment(
        self,
        book_id: str,
        through_paragraph: int,
        *,
        flush: bool,
        correlation_id: str | None = None,
    ) -> None:
        """Sediment bounded source blocks through one visible paragraph."""
        if self._store is None:
            return
        lock = self._source_locks.setdefault(book_id, asyncio.Lock())
        async with lock:
            book = await self._store.find_book(book_id)
            if book is None:
                return
            state = await self._store.get_memory_state(book_id)
            skip_copyright = book.origin == "external"
            raw_pending = state.get("pending")
            pending = (
                cast(dict[str, Any], raw_pending)
                if isinstance(raw_pending, dict)
                else None
            )
            if (
                skip_copyright
                and pending is not None
                and pending.get("copyright_filtered") is not True
                and await self._pending_includes_copyright(
                    book_id, state.get("cursor"), pending.get("cursor")
                )
            ):
                # Rebuild an unfinished pre-filter snapshot from the committed cursor.
                state["pending"] = None
                await self._store.update_memory_state(book_id, state)
            while True:
                pending = state.get("pending")
                if not isinstance(pending, dict):
                    block = await self._next_source_block(
                        book_id, state, through_paragraph, flush, skip_copyright
                    )
                    if block is None:
                        return
                    text, cursor, skipped_copyright = block
                    if not text:
                        state["cursor"] = cursor
                        await self._store.update_memory_state(book_id, state)
                        return
                    pending = {
                        "cursor": cursor,
                        "copyright_filtered": skip_copyright,
                        "skipped_copyright": skipped_copyright,
                        "source_text": text,
                        "source_name": book.title,
                        "author": book.author,
                        "source_owner": book.origin,
                        "block_key": json.dumps(
                            [state.get("cursor", {}), cursor], sort_keys=True
                        ),
                    }
                    state["pending"] = pending
                    await self._store.update_memory_state(book_id, state)
                await self._commit_pending(
                    book_id,
                    state,
                    cast(dict[str, Any], pending),
                    correlation_id or book_id,
                )

    async def _pending_includes_copyright(
        self, book_id: str, start: object, end: object
    ) -> bool:
        if self._store is None or not isinstance(end, dict):
            return False
        first, _ = _source_cursor(start)
        last, offset = _source_cursor(cast(dict[str, Any], end))
        if offset == 0:
            last -= 1
        paragraphs = await self._store.list_paragraphs(book_id, first, last)
        return any(is_copyright_section(paragraph.section) for paragraph in paragraphs)

    async def _commit_pending(
        self,
        book_id: str,
        state: dict[str, Any],
        pending: dict[str, Any],
        correlation_id: str,
    ) -> None:
        chunk_id: str | None = None
        source_text = pending.get("source_text")
        source_name = str(pending.get("source_name", book_id))
        if isinstance(source_text, str) and source_text.strip():
            chunk_id = await self._memory.record_reading_evidence(
                build_source_topic("book", book_id),
                source_name,
                source_text,
                str(pending.get("block_key", "")),
                book_id=book_id,
                location=f"{source_name} {pending.get('block_key', '')}",
                # A prior similar block can still contain the removed text.
                allow_semantic_match=pending.get("skipped_copyright") is not True,
            )
            if "knowledge" not in pending:
                raw_profile = state.get("profile")
                profile, knowledge = await self._memory.digest_source_block(
                    source_text,
                    source_name,
                    correlation_id,
                    author=str(pending.get("author", "")),
                    source_owner=str(pending.get("source_owner", "external")),
                    source_chunk_id=chunk_id,
                    profile=cast(dict[str, object], raw_profile)
                    if isinstance(raw_profile, dict)
                    else None,
                )
                for item in knowledge:
                    item["source_topic"] = build_source_topic("book", book_id)
                    item["source_name"] = source_name
                pending.update(
                    profile=profile, knowledge=knowledge, source_chunk_id=chunk_id
                )
                if self._store is not None:
                    await self._store.update_memory_state(book_id, state)
            else:
                saved_chunk = pending.get("source_chunk_id")
                chunk_id = saved_chunk if isinstance(saved_chunk, str) else None
        raw_items = pending.get("knowledge", [])
        items = (
            [
                cast(dict[str, str], item)
                for item in cast(list[object], raw_items)
                if isinstance(item, dict)
            ]
            if isinstance(raw_items, list)
            else []
        )
        if items:
            await self._memory.remember_knowledge(
                items, correlation_id, source_chunk_id=chunk_id
            )
        if self._store is not None:
            raw_cursor = pending.get("cursor")
            raw_profile = pending.get("profile")
            committed_state = {
                **state,
                "cursor": (
                    cast(dict[str, Any], raw_cursor)
                    if isinstance(raw_cursor, dict)
                    else {}
                ),
                "profile": (
                    cast(dict[str, Any], raw_profile)
                    if isinstance(raw_profile, dict)
                    else {}
                ),
                "pending": None,
            }
            async with self._store.db.transaction():
                await self._store.update_memory_state(book_id, committed_state)
            state.update(committed_state)

    async def _next_source_block(
        self,
        book_id: str,
        state: dict[str, Any],
        through_paragraph: int,
        flush: bool,
        skip_copyright: bool,
    ) -> tuple[str, dict[str, int], bool] | None:
        if self._store is None:
            return None
        paragraph_index, char_offset = _source_cursor(state.get("cursor"))
        if paragraph_index > through_paragraph:
            return None
        paragraphs = await self._store.list_paragraphs(
            book_id, paragraph_index, through_paragraph
        )
        text, next_paragraph, next_offset, skipped_copyright = _take_source_block(
            paragraphs, paragraph_index, char_offset, skip_copyright
        )
        if text and len(text) < _SOURCE_BLOCK_CHARS and not flush:
            return None
        if not text and next_paragraph == paragraph_index:
            return None
        return (
            text,
            {"paragraph_index": next_paragraph, "char_offset": next_offset},
            skipped_copyright,
        )

    async def record(
        self, book_id: str, paragraph_index: int, content: str, source: str
    ) -> None:
        """Append one output and cap each book's in-memory buffer."""
        entries = self.buffer.setdefault(book_id, [])
        entries.append(NyxBufferEntry(paragraph_index, content, source))
        if len(entries) > NYX_BUFFER_MAXLEN:
            del entries[: len(entries) - NYX_BUFFER_MAXLEN]

    async def integrate(
        self, book_id: str, result: BoundaryResult, pre_read_count: int
    ) -> None:
        """Persist one buffer snapshot, preserving it when integration fails."""
        lock = self._source_locks.setdefault(book_id, asyncio.Lock())
        async with lock:
            await self._integrate(book_id, result, pre_read_count)

    async def _integrate(
        self, book_id: str, result: BoundaryResult, pre_read_count: int
    ) -> None:
        entries = list(self.buffer.get(book_id, []))
        if not entries:
            return
        try:
            lines: list[str] = []
            consumed: list[tuple[NyxBufferEntry, int]] = []
            remaining = _INTEGRATION_PROMPT_MAX_CHARS
            for entry in entries:
                prefix = policy(
                    "reading", "integration.templates.integrate_text", str
                ).format(p0=entry.source, p1=entry.paragraph_index)
                available = remaining - len(prefix) - (1 if lines else 0)
                if available <= 0:
                    break
                fragment = entry.content[:available]
                lines.append(prefix + fragment)
                consumed.append((entry, len(fragment)))
                remaining -= len(prefix) + len(fragment) + (1 if len(lines) > 1 else 0)
                if len(fragment) < len(entry.content):
                    break
            user = (
                policy("reading", "integration.copy.integrate_text_2", str)
                + "\n".join(lines)
                + policy("reading", "integration.copy.integrate_text", str)
            )
            output = await self._llm.complete(
                [
                    {
                        "role": "system",
                        "content": self._canon + "\n\n" + _READING_NOTE_SYSTEM,
                    },
                    {"role": "user", "content": user},
                ],
                module="reading",
                output_type="reading_note",
                correlation_id=book_id,
                json_mode=True,
            )
            await self._evaluator.evaluate(output)
            content, summary = parse_reading_note(output.content)
            book = await self._store.find_book(book_id) if self._store else None
            await self._memory.remember_reading(
                content,
                summary,
                book_id,
                source_name=book.title if book else None,
                source_topic=build_source_topic("book", book_id),
            )
            if pre_read_count >= 1:
                await self._bus.publish(
                    internal_event(
                        EventType.REFLECTION,
                        {
                            "reason": "reading_revisit",
                            "book_id": book_id,
                            "evidence": summary,
                        },
                        book_id,
                    )
                )
            current = self.buffer.get(book_id)
            if current is not None:
                for entry, count in consumed:
                    for index, candidate in enumerate(current):
                        if candidate is entry:
                            if count == len(entry.content):
                                del current[index]
                            else:
                                entry.content = entry.content[count:]
                            break
        except Exception:
            self._logger.exception(
                policy("reading", "integration.copy.integrate_text_3", str),
                book_id,
                result.value,
            )


def _as_int(value: object, default: int) -> int:
    try:
        return int(cast(Any, value))
    except (TypeError, ValueError):
        return default


def _source_cursor(value: object) -> tuple[int, int]:
    cursor = cast(dict[str, Any], value) if isinstance(value, dict) else {}
    return (
        max(1, _as_int(cursor.get("paragraph_index"), 1)),
        max(0, _as_int(cursor.get("char_offset"), 0)),
    )


def _take_source_block(
    paragraphs: list[Paragraph],
    paragraph_index: int,
    char_offset: int,
    skip_copyright: bool,
) -> tuple[str, int, int, bool]:
    parts: list[str] = []
    remaining = _SOURCE_BLOCK_CHARS
    next_paragraph = paragraph_index
    next_offset = char_offset
    skipped_copyright = False
    for paragraph in paragraphs:
        if skip_copyright and is_copyright_section(paragraph.section):
            skipped_copyright = True
            next_paragraph = paragraph.index + 1
            next_offset = 0
            continue
        offset = char_offset if paragraph.index == paragraph_index else 0
        source = paragraph.text[offset:]
        if parts and remaining > 0:
            parts.append("\n")
            remaining -= 1
        take = min(len(source), remaining)
        if take:
            parts.append(source[:take])
            remaining -= take
        if take < len(source):
            next_paragraph = paragraph.index
            next_offset = offset + take
            break
        next_paragraph = paragraph.index + 1
        next_offset = 0
        if remaining == 0:
            break
    return "".join(parts), next_paragraph, next_offset, skipped_copyright
