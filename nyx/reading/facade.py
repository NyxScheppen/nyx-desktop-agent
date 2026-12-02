"""阅读门面（reading-system spec）：EPUB → 去重 → 落库；
翻页 → 段落特征 → 冲动分派。

`parse_epub` 是同步 CPU 阻塞调用，用 `asyncio.to_thread` 卸载，不阻塞事件循环。
构造注入 9 依赖（store + inner_life/desire/memory/llm/evaluator/bus/canon/expression）。
"""
# pyright: reportUnusedFunction=false

import asyncio
import logging
import time
from collections.abc import Coroutine
from typing import Any, cast

from nyx.desire.facade import DesireFacade
from nyx.enums import BoundaryResult, DesireType, EventType, ReadingBehavior
from nyx.eval.evaluator import Evaluator
from nyx.events.bus import EventBus
from nyx.events.event import internal_event
from nyx.expression.facade import ExpressionFacade
from nyx.expression.prompt import build_system_prompt
from nyx.inner_life.facade import InnerLifeFacade
from nyx.llm.client import LlmClient
from nyx.memory.facade import MemoryFacade, build_source_topic
from nyx.policy import policy
from nyx.reading.companions import ReadingCompanion
from nyx.reading.epub import is_copyright_section, parse_epub
from nyx.reading.impulse import (
    MUTTER_COOLDOWN_SEC,
    MUTTER_RICHNESS_THRESHOLD,
    QUESTION_BEHAVIORS,
    build_drives,
    check_triggers,
    compute_composite,
    extract,
)
from nyx.reading.integration import (
    NYX_BUFFER_MAXLEN,
    ReadingIntegration,
)
from nyx.reading.store import ReadingStore
from nyx.reading.text_work import parse_text_work
from nyx.types import (
    Annotation,
    Book,
    BookListItem,
    Bookmark,
    CurrentState,
    DesireValue,
    Paragraph,
    ReadingProgress,
    UserNote,
)

# 每本书 Nyx 输出 buffer 的条数上限：
# 长书长时间不触章末时的内存兜底，超限丢弃最旧条目。
# 值远大于单章正常产量，仅防无界增长。
_NYX_BUFFER_MAXLEN = NYX_BUFFER_MAXLEN
_READING_INPUT_MAX_CHARS = policy("reading", "facade._READING_INPUT_MAX_CHARS", int)
_READING_PROMPT_MAX_CHARS = policy("reading", "facade._READING_PROMPT_MAX_CHARS", int)
_IMPULSE_MAX_CONCURRENCY_PER_BOOK = policy(
    "reading", "facade._IMPULSE_MAX_CONCURRENCY_PER_BOOK", int
)


def _desire_value(values: list[DesireValue], type_: DesireType) -> float:
    """从 `DesireState.values` 取某类压力值；缺省 0.0。"""
    for v in values:
        if v.type is type_:
            return v.value
    return 0.0


def _work_context(book: Book) -> str:
    if book.origin != "user":
        return ""
    return "\n\n" + policy("reading", "facade.copy.user_work_context", str)


def _selection_matches(
    text: str,
    start: int,
    end: int,
    selected_text: str | None,
) -> bool:
    """按 UTF-16 code unit 校验选区，拒绝越界和拆开代理对。"""
    if selected_text is None or start < 0 or end <= start:
        return False
    encoded = text.encode("utf-16-le")
    if end * 2 > len(encoded):
        return False
    try:
        selected = encoded[start * 2 : end * 2].decode("utf-16-le")
    except UnicodeDecodeError:
        return False
    return selected == selected_text


class DuplicateBookError(Exception):
    """正文重复导入（`content_hash` 命中已有书）；端点据此映射 409。"""

    def __init__(self, existing_book_id: str, title: str) -> None:
        self.existing_book_id = existing_book_id
        self.title = title
        super().__init__(
            policy("reading", "facade.templates.init_text", str).format(
                p0=title, p1=existing_book_id
            )
        )


class BookNotFoundError(Exception):
    """书不存在（`book_id` 查无此书）；端点据此映射 404。"""

    def __init__(self, book_id: str) -> None:
        self.book_id = book_id
        super().__init__(
            policy("reading", "facade.templates.init_text_2", str).format(p0=book_id)
        )


class NoteNotFoundError(Exception):
    """用户笔记不存在（note_id 查无此行）；端点据此映射 404。"""

    def __init__(self, note_id: str) -> None:
        self.note_id = note_id
        super().__init__(
            policy("reading", "facade.templates.init_text_3", str).format(p0=note_id)
        )


class BookmarkNotFoundError(Exception):
    """书签不存在；端点据此映射 404。"""

    def __init__(self, bookmark_id: str) -> None:
        self.bookmark_id = bookmark_id
        super().__init__(
            policy("reading", "facade.templates.init_text_4", str).format(
                p0=bookmark_id
            )
        )


class ReadingFacade:
    """陪读门面：内容导入、进度/书架、阅读冲动引擎和笔记。"""

    def __init__(
        self,
        store: ReadingStore,
        inner_life: InnerLifeFacade,
        desire: DesireFacade,
        memory: MemoryFacade,
        llm: LlmClient,
        evaluator: Evaluator,
        bus: EventBus,
        canon: str,
        expression: ExpressionFacade,
    ) -> None:
        self._store = store
        self._inner_life = inner_life
        self._desire = desire
        self._memory = memory
        self._llm = llm
        self._evaluator = evaluator
        self._bus = bus
        self._canon = canon
        self._logger = logging.getLogger(__name__)
        # 冷却时间戳是唯一内存态（per 进程，重启清零），用单调钟 time.monotonic
        # 防墙钟跳变；问题共用一个时间戳，联想和 mutter 各自独立；无并发锁——
        # 见阅读系统 spec 关键决策。
        self._cooldowns: dict[ReadingBehavior, float] = {}
        self._question_cooldown_at = 0.0
        self._question_pending = False
        self._mutter_at = 0.0
        self._integration = ReadingIntegration(
            llm, evaluator, memory, bus, store, canon
        )
        self._nyx_buffer = self._integration.buffer
        self._companion = ReadingCompanion(
            llm, evaluator, bus, memory, expression, canon, self.record_nyx_output
        )
        # 已完成整本 ++ 的 book 标记：
        # 判 BOOK_FINISHED 时仅首次 ++，
        # nyx_position 回到 < total（回翻/重读）时清除，下一遍读完再次 ++。
        self._finished_books: set[str] = set()
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._accepting_background = True
        self._impulse_semaphores: dict[str, asyncio.Semaphore] = {}
        self._impulse_inflight: dict[tuple[str, int], asyncio.Task[None]] = {}
        self._integration_tasks: dict[str, asyncio.Task[None]] = {}

    async def import_book(self, filename: str, data: bytes) -> Book:
        """解析 EPUB → 去重 → 插入 books + paragraphs → 返回 Book。

        title 缺失回退 filename（`parse_epub` 只拿 bytes、不知文件名）；
        正文重复抛 `DuplicateBookError`；空正文抛 `ValueError`（不插书）。
        """
        result = await asyncio.to_thread(parse_epub, data)
        if not result.segments:
            raise ValueError(policy("reading", "facade.copy.import_book_text", str))
        title = result.title or filename
        book, inserted = await self._store.insert_book_with_paragraphs(
            title, result.author, filename, result.content_hash, result.segments
        )
        if not inserted:
            raise DuplicateBookError(book.id, book.title)
        return book

    async def import_text_work(self, filename: str, data: bytes) -> Book:
        """Import a user-authored UTF-8 text or Markdown work into the reading shelf."""
        result = await asyncio.to_thread(parse_text_work, filename, data)
        book, inserted = await self._store.insert_book_with_paragraphs(
            result.title,
            "",
            filename,
            result.content_hash,
            result.segments,
            origin="user",
        )
        if not inserted:
            raise DuplicateBookError(book.id, book.title)
        return book

    # ---- 阅读系统：进度 / 书架 / 分页 ----

    async def list_books(self) -> list[BookListItem]:
        """书架列表（直通 store；列表本身不需要某本书存在，故不判书存在）。"""
        return await self._store.list_books()

    async def get_book(self, book_id: str) -> Book:
        """Return one imported book or raise the public not-found error."""
        book = await self._store.find_book(book_id)
        if book is None:
            raise BookNotFoundError(book_id)
        return book

    async def list_readable_books(self) -> list[Book]:
        """Return EPUB candidates that Nyx has not durably completed."""
        return await self._store.list_readable_books()

    async def list_paragraphs(
        self, book_id: str, from_idx: int, to_idx: int
    ) -> list[Paragraph]:
        """读段落范围；书不存在抛 `BookNotFoundError`，`to_idx` 越界抛 `ValueError`。"""
        book = await self._store.find_book(book_id)
        if book is None:
            raise BookNotFoundError(book_id)
        if from_idx > book.total_paragraphs or to_idx > book.total_paragraphs:
            raise ValueError(policy("reading", "facade.copy.list_paragraphs_text", str))
        return await self._store.list_paragraphs(book_id, from_idx, to_idx)

    async def get_progress(self, book_id: str) -> ReadingProgress:
        """读进度；书不存在抛 `BookNotFoundError`，无进度行返回默认进度。"""
        book = await self._store.find_book(book_id)
        if book is None:
            raise BookNotFoundError(book_id)
        progress = await self._store.get_progress(book_id)
        if progress is None:
            return ReadingProgress(
                book_id, 1, 1, policy("reading", "reader.default_speed", int), 0, 0.0
            )
        return progress

    async def save_progress(
        self,
        book_id: str,
        user_position: int,
        nyx_position: int,
        reading_speed: int,
        expected_revision: int,
        *,
        user_read: bool = False,
    ) -> ReadingProgress:
        """按 revision 条件写进度；位置必须落在本书段落范围内。"""
        book = await self._store.find_book(book_id)
        if book is None:
            raise BookNotFoundError(book_id)
        if (
            user_position < 1
            or nyx_position < 1
            or user_position > book.total_paragraphs
            or nyx_position > book.total_paragraphs
        ):
            raise ValueError(policy("reading", "facade.copy.list_paragraphs_text", str))
        progress = await self._store.upsert_progress(
            book_id, user_position, nyx_position, reading_speed, expected_revision,
            user_read=user_read,
        )
        await self._publish_progress(progress, correlation_id=book_id)
        return progress

    async def read_for_activity(
        self,
        book_id: str,
        target_paragraph: int | None,
        correlation_id: str,
    ) -> dict[str, Any]:
        """Read EPUB source for an activity without producing companion impulses."""
        book = await self.get_book(book_id)
        progress = await self.get_progress(book_id)
        explicit_target = target_paragraph is not None
        if target_paragraph is None:
            start = (
                progress.nyx_position
                if progress.revision == 0
                else progress.nyx_position + 1
            )
            if start > book.total_paragraphs:
                return {
                    "book_id": book.id,
                    "book": book.title,
                    "source_owner": book.origin,
                    "target_paragraph": progress.nyx_position,
                    "completed": True,
                }
            target_paragraph = await self._activity_read_target(book, start)
        if target_paragraph < 1 or target_paragraph > book.total_paragraphs:
            raise ValueError(policy("reading", "facade.copy.list_paragraphs_text", str))
        if progress.revision > 0 and target_paragraph <= progress.nyx_position:
            return {
                "book_id": book.id,
                "book": book.title,
                "source_owner": book.origin,
                "target_paragraph": progress.nyx_position,
                "completed": explicit_target or progress.read_count > 0,
            }
        await self._integration.sediment(
            book_id,
            target_paragraph,
            flush=True,
            correlation_id=correlation_id,
        )
        advanced = await self._store.advance_nyx_position(book_id, target_paragraph)
        boundary = await self.check_chapter_boundary(book_id, target_paragraph)
        if boundary is BoundaryResult.BOOK_FINISHED:
            advanced = await self.get_progress(book_id)
        else:
            await self._publish_progress(advanced, correlation_id=correlation_id)
        return {
            "book_id": book.id,
            "book": book.title,
            "source_owner": book.origin,
            "target_paragraph": advanced.nyx_position,
            "completed": target_paragraph >= book.total_paragraphs,
        }

    async def _publish_progress(
        self, progress: ReadingProgress, *, correlation_id: str
    ) -> None:
        """Broadcast committed progress; persistence remains authoritative."""
        event = internal_event(
            EventType.READING_PROGRESS,
            {
                "book_id": progress.book_id,
                "user_position": progress.user_position,
                "nyx_position": progress.nyx_position,
                "reading_speed": progress.reading_speed,
                "read_count": progress.read_count,
                "revision": progress.revision,
            },
            correlation_id,
        )
        try:
            await self._bus.publish(event)
        except Exception:
            self._logger.exception(
                policy("reading", "facade.copy.publish_progress_text", str),
                progress.book_id,
                progress.revision,
            )

    async def _activity_read_target(self, book: Book, start: int) -> int:
        """Choose a paragraph endpoint containing roughly one source block."""
        cursor = start
        target = start
        chars = 0
        while cursor <= book.total_paragraphs and chars < _READING_PROMPT_MAX_CHARS:
            end = min(
                cursor + policy("reading", "reader.window_size", int) - 1,
                book.total_paragraphs,
            )
            paragraphs = await self._store.list_paragraphs(book.id, cursor, end)
            if not paragraphs:
                break
            for paragraph in paragraphs:
                target = paragraph.index
                chars += len(paragraph.text) + 1
                if chars >= _READING_PROMPT_MAX_CHARS:
                    break
            cursor = end + 1
        return target

    # ---- 阅读系统：段落冲动引擎 ----

    async def evaluate_paragraph(
        self, book_id: str, paragraph_index: int, last_paragraph_index: int
    ) -> list[ReadingBehavior]:
        """翻页冲动判定：取段 → 现算 → 复合 → 阈值+冷却 → 记冷却 → 后台分派。

        回翻/重读（`paragraph_index <= last_paragraph_index`）与书/段不存在
        都提前返回 `[]`（幂等，不抛异常）。触发行为（复合行为列表，不含 mutter）
        同步返回，分派产出的 LLM/记忆检索在后台任务里跑，不阻塞端点。
        """
        if paragraph_index <= last_paragraph_index:
            return []
        key = (book_id, paragraph_index)
        if key in self._impulse_inflight:
            return []
        paragraphs = await self._store.list_paragraphs(
            book_id, paragraph_index, paragraph_index
        )
        if not paragraphs:
            return []
        paragraph = paragraphs[0]
        if is_copyright_section(paragraph.section):
            book = await self._store.find_book(book_id)
            if book is None or book.origin == "external":
                return []
        text = paragraph.text
        self._spawn_background(
            self._integration.sediment(book_id, paragraph_index, flush=False)
        )

        state = await self._inner_life.get_state()
        desires = await self._desire.get_all()
        features = extract(text)
        drives = build_drives(
            features,
            energy=state.energy,
            exploration_value=_desire_value(desires.values, DesireType.EXPLORATION),
            interaction_value=_desire_value(desires.values, DesireType.INTERACTION),
        )
        composite = compute_composite(drives)
        now = time.monotonic()

        # 冷却读写是连续同步块（读问题/联想/mutter 时间戳 → 写），无 await 隔断，
        # asyncio 天然串行无竞态。
        triggered = check_triggers(
            composite,
            self._cooldowns,
            now,
            question_cooldown_at=self._question_cooldown_at,
            question_pending=self._question_pending,
        )
        mutter = (
            features.richness_score > MUTTER_RICHNESS_THRESHOLD
            and now - self._mutter_at >= MUTTER_COOLDOWN_SEC
        )
        has_question = any(behavior in QUESTION_BEHAVIORS for behavior in triggered)
        for behavior in triggered:
            if behavior not in QUESTION_BEHAVIORS:
                self._cooldowns[behavior] = now
        if mutter:
            self._mutter_at = now

        if triggered or mutter:
            if key not in self._impulse_inflight:
                if has_question:
                    self._question_pending = True
                task = self._spawn_background(
                    self._dispatch(
                        book_id, paragraph_index, text, triggered, mutter, state
                    )
                )
                if task is not None:
                    self._impulse_inflight[key] = task
                    task.add_done_callback(
                        lambda _task, key=key: self._impulse_inflight.pop(key, None)
                    )
                elif has_question:
                    self._question_pending = False
        return triggered

    async def _dispatch(
        self,
        book_id: str,
        paragraph_index: int,
        text: str,
        behaviors: list[ReadingBehavior],
        mutter: bool,
        state: CurrentState,
    ) -> None:
        semaphore = self._impulse_semaphores.setdefault(
            book_id, asyncio.Semaphore(_IMPULSE_MAX_CONCURRENCY_PER_BOOK)
        )
        has_question = any(behavior in QUESTION_BEHAVIORS for behavior in behaviors)
        try:
            async with semaphore:
                book = await self._store.find_book(book_id)
                if book is None:
                    return
                question_succeeded = await self._companion.dispatch(
                    book_id, paragraph_index, text, behaviors, mutter, state,
                    work_context=_work_context(book),
                )
            if has_question and question_succeeded:
                self._question_cooldown_at = time.monotonic()
        finally:
            if has_question:
                self._question_pending = False

    def _spawn_background(
        self, coroutine: Coroutine[Any, Any, None]
    ) -> asyncio.Task[None] | None:
        if not self._accepting_background:
            coroutine.close()
            return None
        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_done)
        return task

    def _background_done(self, task: asyncio.Task[None]) -> None:
        self._background_tasks.discard(task)
        self._log_task_error(task)

    def _log_task_error(self, task: asyncio.Future[None]) -> None:
        """后台分派兜底：记逃逸异常（best-effort 旁路，不反噬主流程）。"""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._logger.exception(
                policy("reading", "facade.copy.log_task_error_text", str), exc_info=exc
            )

    # ---- 阅读系统：用户笔记 / Nyx 批注 / 章末整合 ----

    async def add_user_note(
        self,
        book_id: str,
        paragraph_id: str | None,
        content: str,
        selected_text: str | None,
        selection_start: int | None = None,
        selection_end: int | None = None,
    ) -> UserNote:
        """新增用户笔记；书不存在抛 `BookNotFoundError`，段落不存在/跨书抛
        `ValueError`。校验在写库前做，避免 FK 违约直接 500；跨书段落错配会让
        批注拼错原文。
        """
        book = await self._store.find_book(book_id)
        if book is None:
            raise BookNotFoundError(book_id)
        if len(content) > _READING_INPUT_MAX_CHARS:
            raise ValueError(policy("reading", "facade.copy.add_user_note_text", str))
        if selected_text is not None and len(selected_text) > _READING_INPUT_MAX_CHARS:
            raise ValueError(policy("reading", "facade.copy.add_user_note_text_2", str))
        has_range = selection_start is not None and selection_end is not None
        if (selection_start is None) != (selection_end is None):
            raise ValueError(policy("reading", "facade.copy.add_user_note_text_3", str))
        if not content and (paragraph_id is None or not selected_text or not has_range):
            raise ValueError(policy("reading", "facade.copy.add_user_note_text_4", str))
        if paragraph_id is not None:
            paragraph = await self._store.get_paragraph(paragraph_id)
            if paragraph is None:
                raise ValueError(
                    policy("reading", "facade.copy.add_bookmark_text", str)
                )
            if paragraph.book_id != book_id:
                raise ValueError(
                    policy("reading", "facade.copy.add_bookmark_text_2", str)
                )
            if has_range and not _selection_matches(
                paragraph.text,
                cast(int, selection_start),
                cast(int, selection_end),
                selected_text,
            ):
                raise ValueError(
                    policy("reading", "facade.copy.add_user_note_text_5", str)
                )
        elif has_range:
            raise ValueError(policy("reading", "facade.copy.add_user_note_text_6", str))
        return await self._store.insert_user_note(
            book_id,
            paragraph_id,
            content,
            selected_text,
            selection_start,
            selection_end,
        )

    async def list_user_notes(self, book_id: str) -> list[UserNote]:
        """某本书的用户笔记（按时间降序），每条附批注列表（派生字段）。

        批注一次批量查（`IN (...)`）而非逐条 N+1；无笔记直接返回空表。
        """
        if await self._store.find_book(book_id) is None:
            raise BookNotFoundError(book_id)
        notes = await self._store.list_user_notes(book_id)
        if not notes:
            return notes
        annotations = await self._store.list_annotations_for_notes(
            [note.id for note in notes]
        )
        by_note: dict[str, list[Annotation]] = {}
        for ann in annotations:
            by_note.setdefault(ann.user_note_id, []).append(ann)
        for note in notes:
            note.annotations = by_note.get(note.id, [])
        return notes

    async def update_user_note(
        self,
        note_id: str,
        content: str,
        expected_revision: int | None = None,
    ) -> UserNote:
        """改笔记正文；不存在抛 `NoteNotFoundError`。"""
        if not content or len(content) > _READING_INPUT_MAX_CHARS:
            raise ValueError(
                policy("reading", "facade.copy.update_user_note_text", str)
            )
        updated = await self._store.update_user_note(
            note_id, content, expected_revision
        )
        if updated is None:
            raise NoteNotFoundError(note_id)
        return updated

    async def delete_user_note(self, note_id: str) -> None:
        """删笔记（批注随 FK CASCADE 清空）；不存在抛 `NoteNotFoundError`。"""
        if not await self._store.delete_user_note(note_id):
            raise NoteNotFoundError(note_id)

    async def list_bookmarks(self, book_id: str) -> list[Bookmark]:
        """列出当前书书签。"""
        if await self._store.find_book(book_id) is None:
            raise BookNotFoundError(book_id)
        return await self._store.list_bookmarks(book_id)

    async def add_bookmark(self, book_id: str, paragraph_id: str) -> Bookmark:
        """同书同段幂等新增书签。"""
        if await self._store.find_book(book_id) is None:
            raise BookNotFoundError(book_id)
        paragraph = await self._store.get_paragraph(paragraph_id)
        if paragraph is None:
            raise ValueError(policy("reading", "facade.copy.add_bookmark_text", str))
        if paragraph.book_id != book_id:
            raise ValueError(policy("reading", "facade.copy.add_bookmark_text_2", str))
        return await self._store.insert_bookmark(book_id, paragraph_id)

    async def delete_bookmark(self, bookmark_id: str) -> None:
        """删除书签；不存在抛 BookmarkNotFoundError。"""
        if not await self._store.delete_bookmark(bookmark_id):
            raise BookmarkNotFoundError(bookmark_id)

    async def show_to_nyx(self, note_id: str) -> Annotation | None:
        """「给尼克斯看」：读笔记（+原段落）→ LLM 批注 → 插 `annotations` 返回。

        书已删（book_id=NULL）时只读笔记文字，不读段落（`ON DELETE SET NULL` 兜底）。
        同一笔记多次展示每次新增一行（不覆盖旧批注）。LLM 失败/空返回 None（不落
        批注、不反噬端点），对齐 best-effort 旁路——用户主动点一次抖动不该 500。
        """
        note = await self._store.get_user_note(note_id)
        if note is None:
            raise NoteNotFoundError(note_id)
        paragraph_text: str | None = None
        if note.paragraph_id is not None:
            paragraph = await self._store.get_paragraph(note.paragraph_id)
            if paragraph is not None:
                paragraph_text = paragraph.text
        state = await self._inner_life.get_state()
        system = build_system_prompt(self._canon, state)
        user = policy("reading", "facade.templates.show_to_nyx_text", str).format(
            p0=note.content[:_READING_INPUT_MAX_CHARS]
        )
        if note.selected_text:
            user += policy(
                "reading", "facade.templates.show_to_nyx_text_3", str
            ).format(p0=note.selected_text[:_READING_INPUT_MAX_CHARS])
        if paragraph_text is not None:
            user += policy(
                "reading", "facade.templates.show_to_nyx_text_2", str
            ).format(p0=paragraph_text[:_READING_PROMPT_MAX_CHARS])
        user += policy("reading", "facade.copy.show_to_nyx_text", str)
        try:
            output = await self._llm.complete(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                module="reading",
                output_type="reading_annotation",
                correlation_id=note_id,
            )
            await self._evaluator.evaluate(output)
            content = output.content.strip()
            if not content:
                return None
        except Exception:
            self._logger.exception(
                policy("reading", "facade.copy.show_to_nyx_text_2", str), note_id
            )
            return None
        annotation = await self._store.insert_annotation(note_id, content)
        if annotation is None:
            raise NoteNotFoundError(note_id)
        return annotation

    async def record_nyx_output(
        self, book_id: str, paragraph_index: int, content: str, source: str
    ) -> None:
        """Nyx 陪读输出（mutter/question）追加进内存 buffer（章末整合攒料）。

        associate（记忆检索、无 LLM 产出）不调；buffer 进程内 transient、重启清零。
        超 `_NYX_BUFFER_MAXLEN` 丢弃最旧条目，防长书长时间不触章末时无界增长。
        """
        await self._integration.record(book_id, paragraph_index, content, source)

    async def build_reply_context(self, source_id: str, query: str) -> str:
        """Build the three-layer context for a reply to a reading question."""
        book_id, separator, raw_index = source_id.rpartition(":")
        if not separator:
            return ""
        try:
            paragraph_index = int(raw_index)
        except ValueError:
            return ""
        book = await self._store.find_book(book_id)
        if book is None:
            return ""
        paragraphs = await self._store.list_paragraphs(
            book_id, paragraph_index, paragraph_index
        )
        if not paragraphs:
            return ""
        state = await self._store.get_memory_state(book_id)
        raw_profile = state.get("profile")
        profile = (
            cast(dict[str, Any], raw_profile) if isinstance(raw_profile, dict) else {}
        )
        memories = await self._memory.search_source(
            query,
            build_source_topic("book", book_id),
            limit=policy("reading", "facade.parameters.build_reply_context_limit", int),
        )
        summary = profile.get("summary")
        raw_themes = profile.get("themes")
        themes = (
            "、".join(str(theme) for theme in cast(list[object], raw_themes))
            if isinstance(raw_themes, list)
            else ""
        )
        category = profile.get("content_category")
        lines = [
            policy("reading", "facade.copy.build_reply_context_text", str),
            policy("reading", "facade.copy.build_reply_context_text_2", str),
            policy("reading", "facade.copy.build_reply_context_text_3", str),
            _work_context(book).strip(),
            policy("reading", "facade.templates.build_reply_context_text", str).format(
                p0=book.title
            ),
            policy(
                "reading", "facade.templates.build_reply_context_text_2", str
            ).format(
                p0=book.author
                or policy("reading", "facade.copy.build_reply_context_extra_text", str)
            ),
            policy(
                "reading", "facade.templates.build_reply_context_text_3", str
            ).format(
                p0=summary
                if isinstance(summary, str) and summary
                else policy(
                    "reading", "facade.copy.build_reply_context_extra_text_2", str
                )
            ),
            policy(
                "reading", "facade.templates.build_reply_context_text_4", str
            ).format(
                p0=themes
                or policy(
                    "reading", "facade.copy.build_reply_context_extra_text_2", str
                )
            ),
            (
                policy(
                    "reading", "facade.templates.build_reply_context_text_5", str
                ).format(
                    p0=category if isinstance(category, str) and category else "unknown"
                )
            ),
            policy("reading", "facade.copy.build_reply_context_text_4", str),
        ]
        if memories:
            lines.extend(f"- {memory.content}" for memory in memories)
        else:
            lines.append(
                policy("reading", "facade.copy.build_reply_context_text_5", str)
            )
        lines.extend(
            [
                policy("reading", "facade.copy.build_reply_context_text_6", str),
                paragraphs[0].text,
            ]
        )
        return "\n".join(lines)

    async def check_chapter_boundary(
        self, book_id: str, nyx_position: int
    ) -> BoundaryResult:
        """章末/整本读完检测 + 后台整合。

        `nyx_position >= total` → BOOK_FINISHED（先 ++ 再整本整合/反思）；
        下一段 `is_chapter_start` → CHAPTER_END（章末整合）；否则 NONE。
        `increment_read_count` 是确定性动作（「读完整本」已发生），在判到
        BOOK_FINISHED 时同步执行，不挂后台整合——整合可能因 buffer 空/LLM 失败
        提前返回，挂那儿会漏 ++。幂等靠 `_finished_books`，且判据上移到「是否
        spawn」整个动作：同一次读完的重复调用（nyx_position 停在 >= total）在
        `book_id in _finished_books` 时直接 return（不 get_progress、不 spawn 后台
        整合、不误触 reflect）；nyx_position 回到 < total 时清除标记，下一遍读完
        再次 ++ + 整合。
        """
        book = await self._store.find_book(book_id)
        if book is None:
            raise BookNotFoundError(book_id)
        if nyx_position >= book.total_paragraphs:
            result = BoundaryResult.BOOK_FINISHED
        else:
            paragraphs = await self._store.list_paragraphs(
                book_id, nyx_position + 1, nyx_position + 1
            )
            result = (
                BoundaryResult.CHAPTER_END
                if paragraphs and paragraphs[0].is_chapter_start
                else BoundaryResult.NONE
            )
        if result is BoundaryResult.NONE:
            await self._store.reset_completion_marker(book_id, nyx_position)
            self._finished_books.discard(book_id)
            return result
        progress = await self._store.get_progress(book_id)
        if result is BoundaryResult.BOOK_FINISHED and (
            book_id in self._finished_books
            or (
                progress is not None
                and progress.nyx_position >= book.total_paragraphs
                and progress.read_count >= 1
            )
        ):
            # 同一次读完不重复 ++；首次整合失败时仍允许用保留的 buffer
            # 重试，但沿用首次 ++ 前的 read_count，避免误发重读反思。
            self._finished_books.add(book_id)
            source_pending = await self._source_memory_pending(
                book_id, book.total_paragraphs
            )
            if book_id not in self._integration_tasks and (
                self._nyx_buffer.get(book_id) or source_pending
            ):
                pre_read_count = max((progress.read_count - 1), 0) if progress else 0
                task = self._spawn_background(
                    self._integrate_buffer(
                        book_id, result, pre_read_count, book.total_paragraphs
                    )
                )
                if task is not None:
                    self._integration_tasks[book_id] = task
                    task.add_done_callback(
                        lambda _task, book_id=book_id: self._integration_tasks.pop(
                            book_id, None
                        )
                    )
            return result
        pre_read_count = progress.read_count if progress is not None else 0
        if result is BoundaryResult.BOOK_FINISHED:
            completed = await self._store.increment_read_count(
                book_id, book.total_paragraphs
            )
            await self._publish_progress(completed, correlation_id=book_id)
            self._finished_books.add(book_id)
        else:
            self._finished_books.discard(book_id)
        if book_id not in self._integration_tasks:
            task = self._spawn_background(
                self._integrate_buffer(book_id, result, pre_read_count, nyx_position)
            )
            if task is not None:
                self._integration_tasks[book_id] = task
                task.add_done_callback(
                    lambda _task, book_id=book_id: self._integration_tasks.pop(
                        book_id, None
                    )
                )
        return result

    async def _source_memory_pending(self, book_id: str, total_paragraphs: int) -> bool:
        state = await self._store.get_memory_state(book_id)
        if isinstance(state.get("pending"), dict):
            return True
        raw_cursor = state.get("cursor")
        if not isinstance(raw_cursor, dict):
            return True
        cursor = cast(dict[str, Any], raw_cursor)
        paragraph_index = cursor.get("paragraph_index")
        return not isinstance(paragraph_index, int) or (
            paragraph_index <= total_paragraphs
        )

    async def _integrate_buffer(
        self,
        book_id: str,
        result: BoundaryResult,
        pre_read_count: int,
        through_paragraph: int,
    ) -> None:
        """章末/整本整合：buffer 攒的 Nyx 输出 → LLM 第一人称记忆 → remember_reading。

        buffer 空跳过（不生成记忆）；重读（++ 前 read_count >= 1）每次整合
        额外发布 REFLECTION。
        整本读完 ++ 已在 check_chapter_boundary 同步完成。整合成功只删已消费的
        快照前缀（`remember_reading` 落库后）——失败保留，下次边界重试；LLM 等待
        期间新 append 的条目不吞掉，留给下一轮。
        """
        try:
            await self._integration.sediment(book_id, through_paragraph, flush=True)
        except Exception:
            self._logger.exception(
                policy("reading", "facade.copy.integrate_buffer_text", str), book_id
            )
        await self._integration.integrate(book_id, result, pre_read_count)

    async def quiesce(self) -> None:
        """Stop accepting new best-effort reading background work."""
        self._accepting_background = False

    async def drain(
        self,
        timeout: float = policy("reading", "facade.parameters.drain_timeout", float),
    ) -> bool:
        """Wait for tracked reading work before the shared database closes."""
        if not self._background_tasks:
            return True
        tasks = tuple(self._background_tasks)
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=timeout
            )
        except asyncio.TimeoutError:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._logger.warning(policy("reading", "facade.copy.drain_text", str))
            return False
        return True
