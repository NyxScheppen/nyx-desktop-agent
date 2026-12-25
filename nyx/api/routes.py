"""FastAPI 请求模型与 REST/SSE 路由注册。"""

# pyright: reportPrivateUsage=false, reportUnusedFunction=false
import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from starlette.middleware.base import RequestResponseEndpoint
from starlette.routing import Match, Mount
from starlette.types import Receive, Scope, Send

from nyx.activity.facade import WebTasksDisabledError
from nyx.activity.observe import classify_presence
from nyx.app_context import _App, _Host
from nyx.behavior.store import ResearchPathsPage
from nyx.character_cards import BUILTIN_CARD
from nyx.enums import (
    ActivityType,
    BoundaryResult,
    EventType,
    InteractionKind,
    MemoryKind,
    MemoryType,
)
from nyx.eval.acceptance import REPORT_PATH, AcceptanceReport, read_report
from nyx.events.bus import EventAdmissionError, ReplayComplete
from nyx.expression.branches import (
    BranchConflict,
    Branches,
    BranchTurn,
    ConversationBranch,
    InvalidBranchAnnotation,
)
from nyx.expression.photos import (
    ChatPhoto,
    ChatPhotos,
    InvalidPhoto,
    PhotoUpload,
    decode_photo,
    describe_photo,
)
from nyx.initiative import MAX_COOLDOWN, MIN_COOLDOWN
from nyx.llm.vision import VisionClient
from nyx.memory.facade import build_source_topic
from nyx.planning import PlanConflict, PlanInput, calendar_day_bounds
from nyx.policy import policy
from nyx.reading.facade import (
    BookmarkNotFoundError,
    BookNotFoundError,
    DuplicateBookError,
    NoteNotFoundError,
)
from nyx.reading.store import ProgressConflictError
from nyx.sandbox import SandboxRestarted, SandboxUnavailable
from nyx.speech import SpeechClient, SpeechNotConfigured, SpeechUnavailable
from nyx.tools.web_fetch import build_web_fetch_tool
from nyx.types import (
    Activity,
    Annotation,
    AssignedTask,
    Book,
    BookListItem,
    Bookmark,
    CreationAnnotation,
    CurrentState,
    DesireState,
    EvalRecord,
    EvalStats,
    Event,
    ExpressionHistory,
    InteractionAttempt,
    LlmMessage,
    MemoryFact,
    Paragraph,
    ReadingProgress,
    ReplyAnnotation,
    UserNote,
)

_MAX_ACTIVITY_RESULTS_OFFSET = policy("api", "routes._MAX_ACTIVITY_RESULTS_OFFSET", int)
_MAX_EVAL_OFFSET = policy("api", "routes._MAX_EVAL_OFFSET", int)

RootEvent = Callable[[EventType, dict[str, Any]], Event]


class _ConversationRevisionPayload(BaseModel):
    raw_content: str = Field(
        min_length=1,
        max_length=policy(
            "memory", "limits.ConversationRevisionPayload_raw_content_max_length", int
        ),
    )
    expected_content_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


async def _validation_error(request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, RequestValidationError)
    if request.url.path != "/api/observe":
        return await request_validation_exception_handler(request, error)
    return JSONResponse(
        status_code=422,
        content={
            "detail": [
                {key: item[key] for key in ("loc", "msg", "type")}
                for item in error.errors()
            ],
        },
    )


def _question_payload(
    attempt: InteractionAttempt, server_now: float | None = None
) -> dict[str, Any]:
    return {
        "attempt_id": attempt.id,
        "kind": attempt.kind.value,
        "text": attempt.text,
        "created_at": attempt.created_at,
        **(
            {"expires_at": attempt.expires_at}
            if attempt.kind is not InteractionKind.RESEARCH_QUESTION else {}
        ),
        "status": attempt.status.value,
        "paused_at": attempt.paused_at,
        "server_now": time.time() if server_now is None else server_now,
    }


def _research_attempt_id(event: Event) -> str | None:
    if (
        event.type is EventType.ASK
        and event.content.get("kind") == InteractionKind.RESEARCH_QUESTION.value
    ):
        attempt_id = event.content.get("attempt_id")
        if isinstance(attempt_id, str):
            return attempt_id
    return None


def _with_research_question_text(event: Event, texts: dict[str, str]) -> Event:
    attempt_id = _research_attempt_id(event)
    if attempt_id is None or attempt_id not in texts:
        return event
    return replace(event, content={**event.content, "content": texts[attempt_id]})


class _AnnotationPayload(BaseModel):
    reply_event_id: str = Field(
        ...,
        min_length=1,
        max_length=policy(
            "expression", "limits.AnnotationPayload_reply_event_id_max_length", int
        ),
        strict=True,
    )
    quote: str = Field(
        ...,
        min_length=1,
        max_length=policy(
            "expression", "limits.AnnotationPayload_quote_max_length", int
        ),
        strict=True,
    )
    comment: str = Field(
        ...,
        min_length=1,
        max_length=policy(
            "expression", "limits.AnnotationPayload_comment_max_length", int
        ),
        strict=True,
    )

    @field_validator("reply_event_id", "quote", "comment")
    @classmethod
    def reject_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("annotation fields must contain non-whitespace text")
        return value


class _ChatPayload(BaseModel):
    message: str = Field(
        ...,
        min_length=1,
        max_length=policy("expression", "limits.ChatPayload_message_max_length", int),
        strict=True,
    )
    reply_to: str | None = Field(default=None, min_length=1, strict=True)
    discussion: bool | None = Field(default=None, strict=True)
    annotation: _AnnotationPayload | None = None

    @model_validator(mode="after")
    def validate_annotation(self) -> "_ChatPayload":
        if self.annotation is not None and self.reply_to is not None:
            raise ValueError("annotation cannot be combined with reply_to")
        return self

    @field_validator("message")
    @classmethod
    def reject_blank_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message must contain non-whitespace text")
        return value


class _ResearchQuestionAnswerPayload(BaseModel):
    answer: str = Field(
        ...,
        min_length=1,
        max_length=policy("expression", "limits.ChatPayload_message_max_length", int),
        strict=True,
    )
    request_id: UUID

    @field_validator("answer")
    @classmethod
    def reject_blank_answer(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("answer must contain non-whitespace text")
        return value


class _SandboxVisibilityPayload(BaseModel):
    visible: bool = Field(strict=True)


class _SandboxAdvancePayload(BaseModel):
    request_id: UUID


class _SandboxChatPayload(_SandboxAdvancePayload):
    message: str = Field(
        min_length=1,
        max_length=policy("expression", "limits.ChatPayload_message_max_length", int),
        strict=True,
    )

    @field_validator("message")
    @classmethod
    def reject_blank_message(cls, value: str) -> str:
        return _ChatPayload.reject_blank_message(value)


class _PlanCompletionPayload(BaseModel):
    completed: bool


class _InitiativeSettingsPayload(BaseModel):
    cooldown_minutes: int = Field(strict=True, ge=MIN_COOLDOWN, le=MAX_COOLDOWN)


class _BranchForkPayload(BaseModel):
    request_id: UUID
    parent_id: UUID | None = None
    cut_turn_id: str = Field(min_length=1)
    name: str | None = Field(
        default=None, min_length=1,
        max_length=policy("expression", "conversation_branches.name_max_length", int),
    )
    before_turn: bool = False

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class _BranchReplyPayload(BaseModel):
    request_id: UUID
    expected_head: str = Field(min_length=1)
    message: str = Field(
        min_length=1,
        max_length=policy("expression", "limits.ChatPayload_message_max_length", int),
        strict=True,
    )
    annotation: _AnnotationPayload | None = None

    @field_validator("message")
    @classmethod
    def reject_blank_message(cls, value: str) -> str:
        return _ChatPayload.reject_blank_message(value)


class _ScheduledChangePayload(BaseModel):
    version: int = Field(strict=True, ge=1)
    operation: Literal["pause", "resume", "reschedule", "cancel", "skip"]
    local_time: str | None = None


class _ExportPayload(BaseModel):
    format: str


class _KnowledgeSourcePayload(BaseModel):
    text: str | None = Field(
        default=None,
        max_length=policy(
            "memory", "limits.KnowledgeSourcePayload_text_max_length", int
        ),
        strict=True,
    )
    url: str | None = Field(
        default=None,
        max_length=policy(
            "memory", "limits.KnowledgeSourcePayload_url_max_length", int
        ),
        strict=True,
    )

    @model_validator(mode="after")
    def require_source(self) -> "_KnowledgeSourcePayload":
        if not ((self.text and self.text.strip()) or (self.url and self.url.strip())):
            raise ValueError(policy("api", "routes.copy.require_source_text", str))
        return self


class _ObservePayload(BaseModel):
    presence: Literal["online", "away", "busy"]
    window_title: str = Field(
        default="",
        max_length=policy(
            "activity", "limits.ObservePayload_window_title_max_length", int
        ),
        strict=True,
    )
    idle_seconds: float = Field(
        ...,
        ge=0,
        le=policy("activity", "limits.ObservePayload_idle_seconds_le", int),
        strict=True,
        allow_inf_nan=False,
    )
    sampled_at: float = Field(
        ...,
        ge=0,
        le=policy("activity", "limits.ObservePayload_sampled_at_le", int),
        strict=True,
        allow_inf_nan=False,
    )

    @model_validator(mode="after")
    def validate_sample(self) -> "_ObservePayload":
        if self.idle_seconds > self.sampled_at:
            raise ValueError("idle_seconds exceeds sampled_at")
        if self.presence != classify_presence(self.idle_seconds):
            raise ValueError("presence disagrees with idle_seconds")
        return self


def _require_desktop(request: Request) -> None:
    if (
        request.headers.get("x-nyx-client") != "desktop"
        or request.client is None
        or request.client.host not in ("127.0.0.1", "::1")
        or request.url.hostname not in ("127.0.0.1", "localhost", "::1")
    ):
        raise HTTPException(409, policy("api", "routes.copy.require_desktop_text", str))


class _SpeechPayload(BaseModel):
    text: str = Field(max_length=policy("speech", "max_segment_characters", int))


class _ProgressPayload(BaseModel):
    user_position: int = Field(..., ge=1)
    nyx_position: int = Field(..., ge=1)
    reading_speed: int = Field(
        ...,
        ge=policy("reading", "limits.ProgressPayload_reading_speed_ge", int),
        le=policy("reading", "reader.max_speed", int),
    )
    expected_revision: int = Field(..., ge=0)
    user_read: bool = False


class _ImpulsePayload(BaseModel):
    book_id: str
    paragraph_index: int = Field(..., ge=1)
    last_paragraph_index: int = Field(..., ge=0)


class _UserNotePayload(BaseModel):
    book_id: str
    paragraph_id: str | None = None
    content: str = Field(
        ...,
        max_length=policy("reading", "limits.UserNotePayload_content_max_length", int),
    )
    selected_text: str | None = Field(
        default=None,
        max_length=policy(
            "reading", "limits.UserNotePayload_selected_text_max_length", int
        ),
    )
    selection_start: int | None = Field(default=None, ge=0)
    selection_end: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_note_or_highlight(self) -> "_UserNotePayload":
        if self.content:
            return self
        if (
            self.paragraph_id is None
            or not self.selected_text
            or self.selection_start is None
            or self.selection_end is None
        ):
            raise ValueError(
                policy("api", "routes.copy.validate_note_or_highlight_text", str)
            )
        return self


class _UpdateNotePayload(BaseModel):
    expected_revision: int | None = Field(default=None, ge=0)
    content: str = Field(
        ...,
        min_length=1,
        max_length=policy(
            "reading", "limits.UpdateNotePayload_content_max_length", int
        ),
    )


class _BoundaryPayload(BaseModel):
    book_id: str
    nyx_position: int = Field(..., ge=1)


class _BookmarkPayload(BaseModel):
    book_id: str
    paragraph_id: str


class _WebTaskPayload(BaseModel):
    url: str = Field(
        ...,
        min_length=1,
        max_length=policy("activity", "limits.WebTaskPayload_url_max_length", int),
    )

    @model_validator(mode="after")
    def validate_http_url(self) -> "_WebTaskPayload":
        parsed = urlsplit(self.url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(policy("api", "routes.copy.validate_http_url_text", str))
        return self


class _BookTaskPayload(BaseModel):
    book_id: str = Field(..., min_length=1)
    target_paragraph: int = Field(..., ge=1)


class _CreationAnnotationPayload(BaseModel):
    selected_text: str = Field(
        ...,
        min_length=1,
        max_length=policy(
            "activity", "limits.CreationAnnotationPayload_text_max_length", int
        ),
    )
    selection_start: int = Field(..., ge=0)
    selection_end: int = Field(..., ge=1)
    comment: str = Field(
        ...,
        min_length=1,
        max_length=policy(
            "activity", "limits.CreationAnnotationPayload_comment_max_length", int
        ),
    )

    @model_validator(mode="after")
    def validate_content(self) -> "_CreationAnnotationPayload":
        if not self.selected_text.strip() or not self.comment.strip():
            raise ValueError(
                policy(
                    "activity", "copy.ActivityPanel.creation_annotation_empty_text", str
                )
            )
        if self.selection_end <= self.selection_start:
            raise ValueError(
                policy(
                    "activity", "copy.ActivityPanel.creation_annotation_range_text", str
                )
            )
        return self


def sanitize_filename(name: str) -> str:
    """Remove path, control, and HTML-dangerous characters from an upload name."""
    cleaned = "".join(
        char for char in Path(name).name if char.isprintable() and char not in '<>"'
    )
    return cleaned[:255] or "book.epub"


def build_app(
    app: _App,
    *,
    root_event: RootEvent,
    max_epub_bytes: int,
    sse_queue_size: int,
    launch_nonce: str | None,
) -> FastAPI:
    """Build the FastAPI application around an assembled app context."""
    fast = FastAPI(title="Nyx Agent")
    speech = SpeechClient()

    @fast.post("/api/speech")
    async def api_speech(payload: _SpeechPayload, request: Request) -> Response:
        text = payload.text.strip()
        if not text:
            raise HTTPException(422, policy("speech", "copy.invalid_text", str))

        async def wait_for_disconnect() -> None:
            while (await request.receive())["type"] != "http.disconnect":
                pass

        synthesis = asyncio.create_task(speech.synthesize(text))
        disconnected = asyncio.create_task(wait_for_disconnect())
        try:
            done, _ = await asyncio.wait(
                (synthesis, disconnected), return_when=asyncio.FIRST_COMPLETED
            )
            if disconnected in done:
                return Response(status_code=204)
            return Response(
                synthesis.result(),
                media_type="audio/mpeg",
                headers={"Cache-Control": "no-store"},
            )
        except SpeechNotConfigured as error:
            raise HTTPException(
                503, policy("speech", "copy.not_configured", str)
            ) from error
        except SpeechUnavailable as error:
            raise HTTPException(
                502, policy("speech", "copy.unavailable", str)
            ) from error
        finally:
            synthesis.cancel()
            disconnected.cancel()
            await asyncio.gather(synthesis, disconnected, return_exceptions=True)

    def conversation_branches() -> Branches:
        if app.database is None:
            raise HTTPException(
                503, policy("expression", "conversation_branches.copy.unavailable", str)
            )
        return Branches(
            app.database,
            app.expression.read_branch_terminal,
            app.expression.generate_branch_reply,
            app.expression.answer_branch_question,
        )

    def chat_photos() -> ChatPhotos:
        if app.database is None:
            raise HTTPException(503, policy("vision", "chat.errors.unavailable", str))
        return ChatPhotos(app.database)

    async def read_photo(image: UploadFile) -> PhotoUpload:
        try:
            size = policy("vision", "chat.max_bytes", int)
            return await asyncio.to_thread(decode_photo, await image.read(size + 1))
        except InvalidPhoto as error:
            if error.too_large:
                raise HTTPException(
                    413, policy("vision", "chat.errors.too_large", str),
                ) from error
            raise HTTPException(
                422, policy("vision", "chat.errors.invalid", str),
            ) from error

    async def recognize(upload: PhotoUpload, message: str) -> str:
        try:
            return await describe_photo(
                VisionClient.from_config(app.config.vision), upload, message,
            )
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Chat photo recognition failed (%s)", type(error).__name__,
            )
            raise HTTPException(
                503, policy("vision", "chat.errors.unavailable", str),
            ) from error

    @fast.get("/api/chat/photos")
    async def api_chat_photos(
        branch_id: UUID | None = None, before: UUID | None = None,
    ) -> dict[str, Any]:
        try:
            photos, has_more = await chat_photos().page(
                str(branch_id) if branch_id else None,
                str(before) if before else None,
            )
        except KeyError as error:
            raise HTTPException(
                404, policy("vision", "chat.errors.missing", str),
            ) from error
        return {"photos": photos, "has_more": has_more}

    @fast.get("/api/chat/photos/{photo_id}")
    async def api_chat_photo_image(
        photo_id: UUID, branch_id: UUID | None = None, thumbnail: bool = False,
    ) -> Response:
        try:
            media_type, image = await chat_photos().image(
                str(branch_id) if branch_id else None, str(photo_id),
                thumbnail=thumbnail,
            )
        except KeyError as error:
            raise HTTPException(
                404, policy("vision", "chat.errors.missing", str),
            ) from error
        return Response(
            image, media_type=media_type, headers={"Cache-Control": "no-store"},
        )

    @fast.post("/api/chat/branches/{branch_id}/photos", response_model=None)
    async def api_chat_branch_photo(
        branch_id: UUID,
        request_id: Annotated[UUID, Form()],
        expected_head: Annotated[str, Form(min_length=1)],
        image: Annotated[UploadFile, File()],
        message: Annotated[str, Form(max_length=policy(
            "expression", "limits.ChatPayload_message_max_length", int,
        ))] = "",
    ) -> BranchTurn:
        upload = await read_photo(image)
        try:
            return await conversation_branches().reply(
                str(branch_id), str(request_id), expected_head, message.strip(),
                photo=upload, recognize=recognize,
            )
        except KeyError as error:
            raise HTTPException(
                404, policy("expression", "conversation_branches.copy.missing", str),
            ) from error
        except BranchConflict as error:
            raise HTTPException(
                409, policy("expression", "conversation_branches.copy.conflict", str),
            ) from error

    @fast.post("/api/chat/photos")
    async def api_chat_send_photo(
        request: Request,
        request_id: Annotated[UUID, Form()],
        image: Annotated[UploadFile, File()],
        message: Annotated[str, Form(max_length=policy(
            "expression", "limits.ChatPayload_message_max_length", int,
        ))] = "",
        reply_to: Annotated[str | None, Form()] = None,
        discussion: Annotated[bool | None, Form()] = None,
    ) -> dict[str, str]:
        photos = chat_photos()
        upload = await read_photo(image)
        identity = str(request_id)
        caption = message.strip()
        content: dict[str, Any] = {
            "message": caption,
            "discussion": discussion,
            "photo_id": identity,
        }
        if reply_to is not None:
            content["reply_to"] = reply_to
        if request.state.nyx_auth == "device":
            content["transport"] = "paired_device"
        event = replace(
            root_event(EventType.USER_MESSAGE, content),
            id=identity, correlation_id=identity,
        )

        async def already_committed() -> bool:
            previous = await app.bus.get_event(identity)
            digest = await photos.digest(identity)
            if previous is None and digest is None:
                return False
            if (
                previous is not None
                and previous.type is EventType.USER_MESSAGE
                and previous.content.get("photo_id") == identity
                and previous.content.get("message") == caption
                and digest == upload.digest
            ):
                return True
            raise HTTPException(409, policy("vision", "chat.errors.conflict", str))

        try:
            async with photos.db.transaction():
                if await already_committed():
                    return {"event_id": identity}
            description = await recognize(upload, caption)
            if app.host is not None:
                await app.host.online_before_chat(f"chat:{identity}")
            async with photos.db.transaction(write=True):
                if await already_committed():
                    return {"event_id": identity}
                if not app.bus.accepting:
                    raise RuntimeError(policy("vision", "chat.errors.unavailable", str))
                event = replace(event, timestamp=time.time())
                await app.bus.append_in_transaction(event)
                await photos.insert(
                    ChatPhoto(identity, event.timestamp, caption, description), upload,
                    main=True,
                )
        except (RuntimeError, TimeoutError) as error:
            raise HTTPException(
                503, policy("vision", "chat.errors.unavailable", str),
            ) from error
        await app.bus.announce_committed(event)
        return {"event_id": identity}

    @fast.get("/api/chat/branches")
    async def api_chat_branches() -> list[ConversationBranch]:
        return await conversation_branches().list_branches()

    @fast.get("/api/chat/turns")
    async def api_chat_turns(
        branch_id: UUID | None = None, before: int | None = Query(default=None, ge=1),
    ) -> dict[str, Any]:
        try:
            turns, has_more, head = await conversation_branches().history(
                str(branch_id) if branch_id else None, before,
            )
        except KeyError as error:
            raise HTTPException(
                404, policy("expression", "conversation_branches.copy.missing", str)
            ) from error
        return {"turns": turns, "has_more": has_more, "head_turn_id": head}

    @fast.post("/api/chat/branches")
    async def api_chat_branch_fork(payload: _BranchForkPayload) -> ConversationBranch:
        try:
            return await conversation_branches().fork(
                str(payload.request_id),
                str(payload.parent_id) if payload.parent_id else None,
                payload.cut_turn_id,
                payload.name, payload.before_turn,
            )
        except KeyError as error:
            raise HTTPException(
                404, policy("expression", "conversation_branches.copy.missing", str)
            ) from error
        except BranchConflict as error:
            raise HTTPException(
                409, policy("expression", "conversation_branches.copy.conflict", str)
            ) from error

    @fast.post("/api/chat/branches/{branch_id}/turns", response_model=None)
    async def api_chat_branch_reply(
        branch_id: UUID, payload: _BranchReplyPayload,
    ) -> BranchTurn:
        try:
            return await conversation_branches().reply(
                str(branch_id), str(payload.request_id),
                payload.expected_head, payload.message,
                cast(ReplyAnnotation, payload.annotation.model_dump())
                if payload.annotation is not None else None,
            )
        except InvalidBranchAnnotation as error:
            raise HTTPException(
                422,
                policy(
                    "expression", "conversation_branches.copy.invalid_annotation", str,
                ),
            ) from error
        except KeyError as error:
            raise HTTPException(
                404, policy("expression", "conversation_branches.copy.missing", str)
            ) from error
        except BranchConflict as error:
            raise HTTPException(
                409, policy("expression", "conversation_branches.copy.conflict", str)
            ) from error

    @fast.exception_handler(RequestValidationError)
    async def validation_error(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        if request.url.path != "/api/observe":
            return await request_validation_exception_handler(request, error)
        # Rejected input may contain NaN/Infinity, which JSONResponse cannot encode.
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {key: item[key] for key in ("loc", "msg", "type")}
                    for item in error.errors()
                ],
            },
        )

    @fast.get("/api/state", response_model=None)
    async def api_state() -> CurrentState:
        return await app.inner_life.get_state()

    @fast.get("/api/ready")
    async def api_ready() -> dict[str, str | None]:
        return {
            "service": policy("runtime", "desktop.service", str),
            "launch_nonce": launch_nonce,
        }

    @fast.post("/api/knowledge/sources")
    async def api_knowledge_source(payload: _KnowledgeSourcePayload) -> dict[str, Any]:
        result: dict[str, Any] = {
            "created_memories": 0, "created_facts": 0, "chunks": [],
        }
        errors: list[str] = []
        ingestions: list[dict[str, Any]] = []
        if payload.text and payload.text.strip():
            ingestions.append(
                await app.memory.ingest_source(
                    payload.text,
                    build_source_topic("local", payload.text),
                    policy("api", "routes.copy.api_knowledge_source_text_2", str),
                    str(uuid.uuid4()),
                )
            )
        if payload.url and payload.url.strip():
            if not app.config.exploration.web_enabled:
                errors.append(
                    policy("api", "routes.copy.api_knowledge_source_text", str)
                )
            else:
                url = payload.url.strip()
                fetched = await build_web_fetch_tool().handler(url=url)
                text = fetched.get("text")
                if isinstance(text, str) and text.strip():
                    ingestions.append(await app.memory.ingest_source(
                        text, build_source_topic("web", url), url,
                        str(uuid.uuid4()), location=url,
                    ))
                else:
                    errors.append(
                        policy("api", "routes.copy.api_knowledge_source_text_3", str)
                    )
        for ingestion in ingestions:
            for key in ("created_memories", "created_facts"):
                result[key] += ingestion.get(key, 0)
            result["chunks"].extend(ingestion.get("chunks", []))
            errors.extend(ingestion.get("errors", []))
        if errors:
            if not result["chunks"]:
                raise HTTPException(
                    status_code=409
                    if errors
                    == policy(
                        "api", "routes.copy.api_knowledge_source_words", list[str]
                    )
                    else 400,
                    detail="；".join(errors),
                )
            result["errors"] = errors
        return result

    @fast.post("/api/chat")
    async def api_chat(payload: _ChatPayload, request: Request) -> dict[str, str]:
        content: dict[str, Any] = {
            "message": payload.message,
            "discussion": payload.discussion,
        }
        if request.state.nyx_auth == "device":
            content["transport"] = "paired_device"
        if payload.reply_to is not None:
            content["reply_to"] = payload.reply_to
        if payload.annotation is not None:
            annotation = cast(ReplyAnnotation, payload.annotation.model_dump())
            try:
                anchor = await app.bus.get_event(annotation["reply_event_id"])
            except Exception as error:
                logging.getLogger(__name__).exception(
                    policy("api", "routes.copy.api_chat_text", str)
                )
                raise HTTPException(
                    status_code=503,
                    detail=policy("api", "routes.copy.api_chat_text", str),
                ) from error
            if anchor is None:
                raise HTTPException(
                    status_code=404,
                    detail=policy("api", "routes.copy.api_chat_text_2", str),
                )
            if anchor.type is not EventType.SPEAK or not isinstance(
                anchor.content.get("content"), str
            ) or annotation["quote"] not in anchor.content["content"]:
                raise HTTPException(
                    status_code=422,
                    detail=policy("api", "routes.copy.api_chat_text_3", str),
                )
            content["annotation"] = annotation
        event = root_event(EventType.USER_MESSAGE, content)
        try:
            if app.host is not None:
                await app.host.online_before_chat(f"chat:{event.id}")
            await app.bus.publish(event)
        except (EventAdmissionError, RuntimeError) as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        result = {"event_id": event.id}
        if payload.annotation is not None:
            recorded = False
            try:
                recorded = await app.memory.has_annotation_feedback(
                    payload.annotation.reply_event_id, payload.annotation.comment
                )
            except Exception:
                logging.getLogger(__name__).exception(
                    policy("api", "routes.copy.api_chat_text_4", str)
                )
            result["annotation_persistence"] = "recorded" if recorded else "pending"
        return result

    @fast.get("/api/chat/pending")
    async def api_chat_pending() -> dict[str, Any]:
        assert app.database is not None
        async with app.database.lock:
            cursor = await app.database.conn.execute(
                "SELECT e.id AS event_id, e.timestamp, d.status "
                "FROM event_delivery d JOIN event_log e ON e.id = d.event_id "
                "WHERE d.consumer_id = 'expression.user_message' "
                "AND d.status IN "
                "('pending', 'processing', 'retry_wait', 'dead_letter') "
                "AND NOT EXISTS (SELECT 1 FROM event_effect f WHERE f.event_id = e.id "
                "AND f.consumer_id = d.consumer_id) "
                "AND NOT EXISTS (SELECT 1 FROM event_log reply WHERE "
                "reply.correlation_id = e.id "
                "AND reply.type IN ('speak', 'ask', 'reply_disposition')) "
                "ORDER BY CASE WHEN d.status = 'dead_letter' THEN 1 ELSE 0 END, "
                "e.event_seq LIMIT 1001"
            )
            rows = list(await cursor.fetchall())
        return {
            "server_now": time.time(),
            "items": [
                dict(row)
                for row in rows[
                    : policy(
                        "api",
                        "routes.parameters.api_chat_pending_items_chars_or_items",
                        int,
                    )
                ]
            ],
            "truncated": len(rows)
            > policy("api", "routes.parameters.api_chat_pending_truncated_limit", int),
        }

    @fast.get("/api/initiative/settings")
    async def api_initiative_settings() -> dict[str, int]:
        assert app.initiative is not None
        return {"cooldown_minutes": await app.initiative.cooldown()}

    @fast.put("/api/initiative/settings")
    async def api_update_initiative_settings(
        payload: _InitiativeSettingsPayload,
    ) -> dict[str, int]:
        assert app.initiative is not None
        return {
            "cooldown_minutes": await app.initiative.set_cooldown(
                payload.cooldown_minutes
            )
        }

    @fast.get("/api/initiative/schedules")
    async def api_schedules() -> list[dict[str, object]]:
        assert app.initiative is not None
        return await app.initiative.list_items()

    @fast.put("/api/initiative/schedules/{identifier}")
    async def api_change_schedule(
        identifier: str, payload: _ScheduledChangePayload,
    ) -> dict[str, object]:
        assert app.initiative is not None
        try:
            item = await app.initiative.modify(
                identifier, payload.version, payload.operation, payload.local_time,
            )
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return item.result()

    @fast.get("/api/plans")
    async def api_personal_plans(
        start: date | None = None, end: date | None = None,
    ) -> list[dict[str, object]]:
        assert app.initiative is not None
        plans = app.initiative.plans
        if start is None and end is None:
            return [item.result() for item in await plans.list()]
        max_days = policy("initiative", "plans.calendar_window_days", int)
        if start is None or end is None or not 0 < (end - start).days <= max_days:
            raise HTTPException(422, policy(
                "initiative", "plans.copy.invalid_calendar_window", str,
            ))
        lower, _ = calendar_day_bounds(start)
        upper, _ = calendar_day_bounds(end)
        return [item.result() for item in await plans.calendar_between(
            lower, upper, include_goals=True,
        )]

    @fast.put("/api/plans/{identity}")
    async def api_save_personal_plan(
        identity: UUID, payload: PlanInput,
        version: Annotated[int | None, Query(ge=1)] = None,
    ) -> dict[str, object]:
        assert app.initiative is not None
        try:
            item = await app.initiative.plans.save(
                str(identity), payload, version, time.time(),
            )
        except PlanConflict as error:
            raise HTTPException(409, str(error)) from error
        return item.result()

    @fast.patch("/api/plans/{identity}/occurrences/{day}")
    async def api_complete_plan_occurrence(
        identity: UUID, day: date, version: Annotated[int, Query(ge=1)],
        payload: _PlanCompletionPayload,
    ) -> dict[str, object]:
        assert app.initiative is not None
        try:
            item = await app.initiative.plans.complete_occurrence(
                str(identity), version, day, payload.completed,
            )
        except PlanConflict as error:
            raise HTTPException(409, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        return item.result()

    @fast.delete("/api/plans/{identity}", status_code=204)
    async def api_delete_personal_plan(
        identity: UUID, version: Annotated[int, Query(ge=1)],
    ) -> Response:
        assert app.initiative is not None
        try:
            await app.initiative.plans.remove(str(identity), version)
        except PlanConflict as error:
            raise HTTPException(409, str(error)) from error
        return Response(status_code=204)

    @fast.get("/api/questions/pending")
    async def api_pending_questions() -> dict[str, Any]:
        attempts = await app.expression.pending_questions()
        texts = (
            await app.research.chat_question_texts()
            if app.research and any(
                attempt.kind is InteractionKind.RESEARCH_QUESTION
                for attempt in attempts
            ) else {}
        )
        return {
            "server_now": time.time(),
            "questions": [
                _question_payload(
                    replace(attempt, text=texts.get(attempt.id, attempt.text))
                )
                for attempt in attempts
            ],
        }

    @fast.post("/api/questions/{attempt_id}/answer")
    async def api_answer_research_question(
        attempt_id: str, payload: _ResearchQuestionAnswerPayload,
    ) -> dict[str, str]:
        if app.research is None:
            raise HTTPException(
                404, policy("api", "routes.copy.api_resume_research_text", str)
            )
        accepted = await app.expression.answer_research_question(
            attempt_id,
            payload.answer,
            str(payload.request_id),
            app.research,
        )
        if not accepted:
            raise HTTPException(
                409,
                policy("api", "routes.copy.api_research_question_answer_text", str),
            )
        return {"attempt_id": attempt_id, "status": "answered"}

    @fast.post("/api/questions/{attempt_id}/pause")
    async def api_pause_question(attempt_id: str) -> dict[str, Any]:
        attempt = await app.expression.pause_question(attempt_id)
        if attempt is None:
            raise HTTPException(
                status_code=404,
                detail=policy("api", "routes.copy.api_pause_question_text", str),
            )
        if attempt.status.value != "waiting" or attempt.paused_at is None:
            raise HTTPException(
                status_code=409,
                detail=policy("api", "routes.copy.api_pause_question_text_2", str),
            )
        return _question_payload(attempt)

    @fast.post("/api/questions/{attempt_id}/resume")
    async def api_resume_question(attempt_id: str) -> dict[str, Any]:
        attempt = await app.expression.resume_question(attempt_id)
        if attempt is None:
            raise HTTPException(
                status_code=404,
                detail=policy("api", "routes.copy.api_pause_question_text", str),
            )
        if attempt.status.value != "waiting" or attempt.paused_at is not None:
            raise HTTPException(
                status_code=409,
                detail=policy("api", "routes.copy.api_resume_question_text", str),
            )
        return _question_payload(attempt)

    @fast.get("/api/memories")
    async def api_memories(
        kind: MemoryKind | None = None, type: MemoryType | None = None
    ) -> list[dict[str, Any]]:
        memories = await app.memory.list_memories(kind, type, include_embedding=False)
        return [
            {k: v for k, v in vars(m).items() if k != "embedding"} for m in memories
        ]

    @fast.get("/api/memories/search")
    async def api_memory_search(
        q: str, kind: MemoryKind | None = None
    ) -> list[dict[str, Any]]:
        memories = await app.memory.search(q, kind)
        return [
            {k: v for k, v in vars(m).items() if k != "embedding"} for m in memories
        ]

    @fast.get("/api/memories/facts")
    async def api_memory_facts(
        limit: int = Query(
            policy("api", "routes.parameters.api_memory_facts_query_default", int),
            ge=0,
            le=policy("api", "routes.parameters.api_memory_facts_query_le", int),
        ),
        scope: Literal["profile", "conversation", "knowledge"] | None = None,
    ) -> list[MemoryFact]:
        return await app.memory.recent_facts(limit, scope)

    @fast.get("/api/memories/conversations")
    async def api_memory_conversations(
        q: str = Query(
            "",
            max_length=policy(
                "api", "routes.parameters.api_memory_conversations_max_length", int
            ),
        ),
        limit: int = Query(
            policy(
                "api", "routes.parameters.api_memory_conversations_query_default", int
            ),
            ge=1,
            le=policy(
                "api", "routes.parameters.api_memory_conversations_query_le", int
            ),
        ),
        offset: int = Query(
            0,
            ge=0,
            le=policy(
                "api", "routes.parameters.api_memory_conversations_query_le_2", int
            ),
        ),
        long_term: bool | None = None,
    ) -> list[dict[str, Any]]:
        segments = await app.memory.browse_conversations(
            q, limit=limit, offset=offset, long_term=long_term
        )
        return [
            {**{key: value for key, value in asdict(item).items()
                if key != "embedding"},
             "content_hash": hashlib.sha256(item.raw_content.encode()).hexdigest()}
            for item in segments
        ]

    @fast.get("/api/memories/rag/status")
    async def api_conversation_rag_status() -> dict[str, object]:
        return await app.memory.conversation_rag_status()

    @fast.post("/api/memories/rag/rebuild", status_code=202)
    async def api_conversation_rag_rebuild() -> dict[str, object]:
        await app.memory.rebuild_conversation_indexes()
        return await app.memory.conversation_rag_status()

    @fast.get("/api/memories/rag/traces")
    async def api_conversation_rag_traces(
        limit: int = Query(
            policy(
                "api",
                "routes.parameters.api_conversation_rag_traces_query_default",
                int,
            ),
            ge=1,
            le=policy(
                "api", "routes.parameters.api_conversation_rag_traces_query_le", int
            ),
        ),
    ) -> list[dict[str, object]]:
        return await app.memory.conversation_retrieval_traces(limit)

    @fast.patch("/api/memories/conversations/{segment_id}")
    async def api_conversation_revise(
        segment_id: str, payload: _ConversationRevisionPayload,
    ) -> dict[str, str]:
        try:
            segment = await app.memory.revise_conversation_segment(
                segment_id, payload.raw_content, payload.expected_content_hash,
            )
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        if segment is None:
            raise HTTPException(
                404, policy("api", "routes.copy.api_conversation_revise_text", str)
            )
        return {"segment_id": segment.id,
                "content_hash": hashlib.sha256(
                    segment.raw_content.encode(),
                ).hexdigest()}

    @fast.delete("/api/memories/conversations/{segment_id}", status_code=204)
    async def api_conversation_delete(segment_id: str) -> Response:
        if not await app.memory.delete_conversation_segment(segment_id):
            raise HTTPException(
                404, policy("api", "routes.copy.api_conversation_revise_text", str)
            )
        return Response(status_code=204)

    @fast.get("/api/desires")
    async def api_desires() -> DesireState:
        return await app.desire.get_all()

    @fast.get("/api/activity")
    async def api_activity() -> dict[str, Any]:
        return {
            "current": await app.activity.get_current(),
            "schedule": await app.activity.get_schedule(),
        }

    @fast.get("/api/activity/results")
    async def api_activity_results(
        limit: int = Query(
            policy("api", "routes.parameters.api_activity_results_query_default", int),
            ge=1,
            le=policy("api", "routes.parameters.api_activity_results_query_le", int),
        ),
        offset: int = Query(0, ge=0, le=_MAX_ACTIVITY_RESULTS_OFFSET),
        activity_type: Literal["creation"] | None = None,
    ) -> list[Activity]:
        selected_type = ActivityType.CREATION if activity_type == "creation" else None
        return await app.activity.get_results(limit, offset, selected_type)

    @fast.get("/api/creations/{activity_id}/annotations")
    async def api_creation_annotations(activity_id: str) -> list[CreationAnnotation]:
        try:
            return await app.activity.get_creation_annotations(activity_id)
        except KeyError as error:
            raise HTTPException(
                404,
                policy(
                    "activity",
                    "copy.ActivityPanel.creation_annotation_missing_text",
                    str,
                ),
            ) from error

    @fast.post("/api/creations/{activity_id}/annotations", status_code=201)
    async def api_add_creation_annotation(
        activity_id: str, payload: _CreationAnnotationPayload
    ) -> CreationAnnotation:
        try:
            return await app.activity.add_creation_annotation(
                activity_id,
                payload.selected_text,
                payload.selection_start,
                payload.selection_end,
                payload.comment,
            )
        except KeyError as error:
            raise HTTPException(
                404,
                policy(
                    "activity",
                    "copy.ActivityPanel.creation_annotation_missing_text",
                    str,
                ),
            ) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @fast.get("/api/tasks")
    async def api_tasks() -> list[AssignedTask]:
        return await app.activity.list_tasks()

    @fast.post("/api/tasks/web", status_code=201)
    async def api_assign_web_task(payload: _WebTaskPayload) -> AssignedTask:
        try:
            return await app.activity.assign_web_task(payload.url)
        except WebTasksDisabledError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @fast.post("/api/tasks/browser-survey", status_code=201)
    async def api_assign_browser_survey_task(payload: _WebTaskPayload) -> AssignedTask:
        try:
            return await app.activity.assign_browser_survey_task(payload.url)
        except WebTasksDisabledError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @fast.post("/api/tasks/book", status_code=201)
    async def api_assign_book_task(payload: _BookTaskPayload) -> AssignedTask:
        try:
            return await app.activity.assign_book_task(
                payload.book_id, payload.target_paragraph
            )
        except BookNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @fast.get("/api/events/log")
    async def api_events_log(
        limit: int = policy("api", "routes.parameters.api_events_log_limit", int),
        event_type: EventType | None = None,
        correlation_id: str | None = None,
        after: str | None = None,
    ) -> list[Event]:
        if app.host is not None and after is not None:
            prefix = app.character_id + ":"
            if not after.startswith(prefix):
                raise HTTPException(
                    409, policy("api", "routes.copy.api_events_log_text", str)
                )
            after = after[len(prefix) :]
        events = await app.bus.list_events(limit, event_type, correlation_id, after)
        if app.research is None or not any(
            _research_attempt_id(event) for event in events
        ):
            return events
        texts = await app.research.chat_question_texts()
        return [_with_research_question_text(event, texts) for event in events]

    @fast.get("/api/research/runs")
    async def api_research_runs(
        limit: int = Query(
            policy("api", "routes.parameters.api_research_runs_query_default", int),
            ge=1,
            le=policy("api", "routes.parameters.api_research_runs_query_le", int),
        ),
        correlation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if app.research is None:
            return []
        return await app.research.store.list_records(
            "research_run", limit, correlation_id
        )

    @fast.get("/api/research/paths", response_model=None)
    async def api_research_paths(
        page: int = Query(1, ge=1),
    ) -> ResearchPathsPage:
        if app.research is None:
            return {"page": 1, "total_pages": 1, "paths": []}
        return await app.research.store.list_research_paths(page)

    @fast.get("/api/research/runs/{run_id}")
    async def api_research_run(run_id: str) -> dict[str, Any]:
        record = await app.research.store.get(
            "research_run", run_id
        ) if app.research else None
        if record is None:
            raise HTTPException(
                404, policy("api", "routes.copy.api_research_run_text", str)
            )
        return record

    @fast.get("/api/behavior/reflections")
    async def api_behavior_reflections(
        limit: int = Query(
            policy(
                "api", "routes.parameters.api_behavior_reflections_query_default", int
            ),
            ge=1,
            le=policy(
                "api", "routes.parameters.api_behavior_reflections_query_le", int
            ),
        ),
    ) -> list[dict[str, Any]]:
        if app.behavior is None:
            return []
        return await app.behavior.store.list_records("behavior_reflection", limit)

    @fast.post("/api/research/runs/{run_id}/resume")
    async def api_resume_research(
        run_id: str, answer: str | None = None,
    ) -> dict[str, Any]:
        if app.research is None:
            raise HTTPException(
                404, policy("api", "routes.copy.api_resume_research_text", str)
            )
        try:
            return await app.research.resume(run_id, answer)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @fast.get("/api/skills/{name}/versions")
    async def api_skill_versions(name: str) -> list[dict[str, Any]]:
        if app.behavior is None or name not in {"conversation", "discussion"}:
            raise HTTPException(
                404, policy("api", "routes.copy.api_skill_versions_text", str)
            )
        return await app.behavior.skills.history(name)

    @fast.post("/api/research/runs/{run_id}/cancel")
    async def api_cancel_research(run_id: str) -> dict[str, Any]:
        if app.research is None:
            raise HTTPException(
                404, policy("api", "routes.copy.api_resume_research_text", str)
            )
        try:
            result = await app.research.cancel(run_id)
            if result.get("status") == "cancelled":
                await app.activity.finish_cancelled_research(run_id)
            return result
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @fast.get("/api/expression/history")
    async def api_expression_history(
        limit: int = Query(
            policy(
                "api", "routes.parameters.api_expression_history_query_default", int
            ),
            ge=1,
            le=policy("api", "routes.parameters.api_expression_history_query_le", int),
        ),
    ) -> ExpressionHistory:
        return await app.expression.expression_history(limit)

    @fast.get("/api/eval/recent")
    async def api_eval_recent(
        limit: int = Query(
            policy("api", "routes.parameters.api_eval_recent_query_default", int),
            ge=1,
            le=policy("api", "routes.parameters.api_eval_recent_query_le", int),
        ),
        offset: int = Query(0, ge=0, le=_MAX_EVAL_OFFSET),
    ) -> list[EvalRecord]:
        return await app.eval_store.list_recent(limit, offset)

    @fast.get("/api/eval/total_tokens")
    async def api_eval_total_tokens() -> EvalStats:
        return await app.eval_store.total_tokens()

    @fast.get("/api/eval/{record_id}/prompt", response_model=None)
    async def api_eval_prompt(
        record_id: str,
        response: Response,
    ) -> list[LlmMessage] | None:
        response.headers["Cache-Control"] = "no-store"
        try:
            found, prompt = await app.eval_store.get_prompt(record_id)
        except ValueError as error:
            raise HTTPException(
                status_code=500, detail="stored prompt is invalid"
            ) from error
        if not found:
            raise HTTPException(status_code=404, detail="eval record not found")
        return prompt

    @fast.post("/api/export")
    async def api_export(payload: _ExportPayload) -> Response:
        content = await app.memory.export(payload.format)
        media_type = "application/json" if payload.format == "json" else "text/markdown"
        return Response(content=content, media_type=media_type)

    @fast.post("/api/books", status_code=201)
    async def api_books(file: UploadFile = File(...)) -> Book:
        filename = sanitize_filename(file.filename or "book.epub")
        suffix = Path(filename).suffix.lower()
        is_epub = suffix == ".epub"
        if not is_epub and suffix not in policy(
            "reading", "text_work.extensions", frozenset[str]
        ):
            raise HTTPException(
                status_code=400, detail=policy("api", "routes.copy.api_books_text", str)
            )
        max_bytes = (
            max_epub_bytes if is_epub
            else policy("reading", "text_work.max_upload_bytes", int)
        )
        data = bytearray()
        total = 0
        while chunk := await file.read(1 << 20):
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(
                    status_code=400,
                    detail=policy("api", "routes.copy.api_books_text_3", str),
                )
            data += chunk
        try:
            if is_epub:
                return await app.reading.import_book(filename, bytes(data))
            return await app.reading.import_text_work(filename, bytes(data))
        except DuplicateBookError as error:
            raise HTTPException(
                status_code=409,
                detail={
                    "existing_book_id": error.existing_book_id,
                    "title": error.title,
                },
            ) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except Exception:
            logging.getLogger(__name__).exception(
                policy("api", "routes.copy.api_books_text_2", str), filename
            )
            raise HTTPException(
                status_code=500,
                detail=policy("api", "routes.copy.api_books_text_4", str),
            ) from None

    @fast.get("/api/books")
    async def api_books_list() -> list[BookListItem]:
        return await app.reading.list_books()

    @fast.get("/api/books/{book_id}/paragraphs")
    async def api_book_paragraphs(
        book_id: str,
        from_: int = Query(..., ge=1, alias="from"),
        to: int = Query(..., ge=1),
    ) -> list[Paragraph]:
        if to < from_:
            raise HTTPException(
                status_code=422,
                detail=policy("api", "routes.copy.api_book_paragraphs_text", str),
            )
        try:
            return await app.reading.list_paragraphs(book_id, from_, to)
        except BookNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @fast.get("/api/progress/{book_id}")
    async def api_get_progress(book_id: str) -> ReadingProgress:
        try:
            return await app.reading.get_progress(book_id)
        except BookNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @fast.put("/api/progress/{book_id}")
    async def api_put_progress(
        book_id: str, payload: _ProgressPayload
    ) -> ReadingProgress:
        try:
            progress = await app.reading.save_progress(
                book_id,
                payload.user_position,
                payload.nyx_position,
                payload.reading_speed,
                payload.expected_revision,
                **({"user_read": True} if payload.user_read else {}),
            )
        except BookNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ProgressConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        return progress

    @fast.post("/api/impulse/evaluate")
    async def api_impulse_evaluate(
        payload: _ImpulsePayload,
    ) -> dict[str, list[str]]:
        triggered = await app.reading.evaluate_paragraph(
            payload.book_id, payload.paragraph_index, payload.last_paragraph_index
        )
        return {"triggered": [behavior.value for behavior in triggered]}

    @fast.get("/api/notes/{book_id}")
    async def api_list_notes(book_id: str) -> list[UserNote]:
        try:
            return await app.reading.list_user_notes(book_id)
        except BookNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @fast.post("/api/notes/user", status_code=201)
    async def api_add_user_note(payload: _UserNotePayload) -> UserNote:
        try:
            return await app.reading.add_user_note(
                payload.book_id,
                payload.paragraph_id,
                payload.content,
                payload.selected_text,
                payload.selection_start,
                payload.selection_end,
            )
        except BookNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @fast.put("/api/notes/user/{note_id}")
    async def api_update_user_note(
        note_id: str, payload: _UpdateNotePayload
    ) -> UserNote:
        try:
            if payload.expected_revision is None:
                return await app.reading.update_user_note(note_id, payload.content)
            return await app.reading.update_user_note(
                note_id, payload.content, payload.expected_revision
            )
        except ProgressConflictError as error:
            raise HTTPException(
                status_code=409,
                detail=policy("reading", "facade.copy.update_user_note_conflict", str),
            ) from error
        except NoteNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @fast.delete("/api/notes/user/{note_id}", status_code=204)
    async def api_delete_user_note(note_id: str) -> None:
        try:
            await app.reading.delete_user_note(note_id)
        except NoteNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @fast.post("/api/notes/{user_note_id}/show-to-nyx")
    async def api_show_to_nyx(user_note_id: str) -> Annotation | None:
        try:
            return await app.reading.show_to_nyx(user_note_id)
        except NoteNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @fast.get("/api/bookmarks/{book_id}")
    async def api_list_bookmarks(book_id: str) -> list[Bookmark]:
        try:
            return await app.reading.list_bookmarks(book_id)
        except BookNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @fast.post("/api/bookmarks", status_code=201)
    async def api_add_bookmark(payload: _BookmarkPayload) -> Bookmark:
        try:
            return await app.reading.add_bookmark(payload.book_id, payload.paragraph_id)
        except BookNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @fast.delete("/api/bookmarks/{bookmark_id}", status_code=204)
    async def api_delete_bookmark(bookmark_id: str) -> None:
        try:
            await app.reading.delete_bookmark(bookmark_id)
        except BookmarkNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @fast.post("/api/notes/check-chapter-boundary")
    async def api_check_chapter_boundary(
        payload: _BoundaryPayload,
    ) -> dict[str, bool]:
        try:
            result = await app.reading.check_chapter_boundary(
                payload.book_id, payload.nyx_position
            )
        except BookNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {
            "is_boundary": result is BoundaryResult.CHAPTER_END,
            "book_finished": result is BoundaryResult.BOOK_FINISHED,
        }

    @fast.post("/api/observe")
    async def api_observe(payload: _ObservePayload, request: Request) -> dict[str, str]:
        _require_desktop(request)
        event = root_event(
            EventType.OBSERVATION_STATE,
            {
                "presence": payload.presence,
                "window_title": payload.window_title,
                "sampled_at": payload.sampled_at,
            },
        )
        if payload.sampled_at > event.timestamp:
            raise HTTPException(status_code=422, detail="sampled_at is in the future")
        try:
            accepted = await app.publish_observation(event, payload.idle_seconds)
        except EventAdmissionError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        if not accepted:
            raise HTTPException(status_code=409, detail="stale presence sample")
        app.desktop_heartbeat()
        return {"event_id": event.id}

    @fast.get("/api/events")
    async def api_events(
        request: Request = cast(Request, None),
    ) -> StreamingResponse:
        last_event_id = request.headers.get("last-event-id") if request else None
        if app.host is not None and last_event_id:
            prefix = app.character_id + ":"
            if not last_event_id.startswith(prefix):
                raise HTTPException(
                    409, policy("api", "routes.copy.api_events_text", str)
                )
            last_event_id = last_event_id[len(prefix) :]
        async def generate() -> AsyncGenerator[str, None]:
            stream = app.bus.stream_events(
                last_event_id, sse_queue_size, replay_boundary=True
            )
            try:
                async for event in stream:
                    if isinstance(event, ReplayComplete):
                        payload = json.dumps({
                            "character_id": app.character_id,
                            "event_seq": event.event_seq,
                        })
                        yield f"event: replay_complete\ndata: {payload}\n\n"
                        continue
                    if event is None:
                        yield ": keepalive\n\n"
                        continue
                    if app.research is not None and _research_attempt_id(event):
                        event = _with_research_question_text(
                            event, await app.research.chat_question_texts()
                        )
                    data = {
                        **event.content,
                        "event_id": event.id,
                        "correlation_id": event.correlation_id,
                        "timestamp": event.timestamp,
                        "character_id": app.character_id,
                    }
                    payload = json.dumps(data, ensure_ascii=False, default=str)
                    yield (
                        f"id: {app.character_id + ':' if app.host else ''}{event.id}\n"
                        f"event: {event.type.value}\n"
                        f"data: {payload}\n\n"
                    )
            finally:
                await stream.aclose()

        return StreamingResponse(generate(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
        })

    install_local_guard(fast, app.host)
    return fast


def install_local_guard(fast: FastAPI, host: _Host | None = None) -> None:
    """Apply the same localhost and origin guard to host and bound role APIs."""

    token = os.environ.get("NYX_AUTH_TOKEN", "")
    public_origin = os.environ.get("NYX_PUBLIC_ORIGIN", "")
    public_host: str | None = None
    public_port: int | None = None
    if public_origin:
        parsed_origin = urlsplit(public_origin)
        if (
            parsed_origin.scheme != "https" or not parsed_origin.hostname
            or parsed_origin.username or parsed_origin.password
            or parsed_origin.path or parsed_origin.query or parsed_origin.fragment
        ):
            raise ValueError("NYX_PUBLIC_ORIGIN must be an HTTPS origin")
        if not token:
            raise ValueError("NYX_PUBLIC_ORIGIN requires NYX_AUTH_TOKEN")
        public_host = parsed_origin.hostname
        public_port = parsed_origin.port if parsed_origin.port is not None else 443
    trusted_origins = frozenset(
        (
            f"http://localhost:{policy('runtime', 'desktop.frontend_port', int)}",
            "http://tauri.localhost",
            "tauri://localhost",
            *([public_origin] if public_origin else []),
        )
    )

    @fast.middleware("http")
    async def local_api_guard(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        if not request.url.path.startswith("/api"):
            return await call_next(request)
        origin = request.headers.get("origin")

        def reject(status: int, code: str) -> JSONResponse:
            return JSONResponse(
                status_code=status,
                content={
                    "detail": {
                        "code": code,
                        "message": "Request rejected",
                        "retryable": False,
                    }
                },
            )

        try:
            request_host = urlsplit("http://" + request.headers.get("host", ""))
            public_request = (
                public_host is not None
                and public_port is not None
                and request_host.hostname == public_host
                and (request_host.port if request_host.port is not None else 443)
                == public_port
                and not request_host.username
                and not request_host.password
                and not request_host.path
                and not request_host.query
                and not request_host.fragment
            )
            valid_host = (
                request_host.hostname in ("localhost", "127.0.0.1", "::1")
                and request_host.port == policy("runtime", "main._LOCAL_PORT", int)
                and not request_host.username
                and not request_host.password
                and not request_host.path
                and not request_host.query
                and not request_host.fragment
            )
            valid_host = valid_host or public_request
        except ValueError:
            public_request = False
            valid_host = False
        if not valid_host or (public_request and request.url.path == "/api/ready"):
            return reject(400, "invalid_host")
        if origin is not None and origin not in trusted_origins:
            return reject(403, "origin_forbidden")
        if (
            request.headers.get("sec-fetch-site") == "cross-site"
            and origin not in trusted_origins
        ):
            return reject(403, "origin_forbidden")

        method = (
            request.headers.get("access-control-request-method", "")
            if request.method == "OPTIONS"
            else request.method
        )
        scope = {**request.scope, "method": method}
        route = next(
            (
                item
                for item in fast.routes
                if isinstance(item, (APIRoute, Mount))
                and item.matches(scope)[0] is Match.FULL
            ),
            None,
        )
        if request.method == "OPTIONS":
            headers = {
                item.strip().lower()
                for item in request.headers.get(
                    "access-control-request-headers", ""
                ).split(",")
                if item.strip()
            }
            if (
                origin not in trusted_origins
                or route is None
                or headers - {
                    "content-type", "x-nyx-selection-revision",
                    "authorization", "last-event-id", "x-nyx-client",
                }
                or method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}
            ):
                return reject(403, "origin_forbidden")
            response: Response | None = Response(
                status_code=204,
                headers={
                    "Access-Control-Allow-Methods": ", ".join(
                        sorted(
                            (
                                route.methods
                                if isinstance(route, APIRoute)
                                else {"GET", "POST", "PUT", "PATCH", "DELETE"}
                            )
                            | {"OPTIONS"}
                        )
                    ),
                    "Access-Control-Allow-Headers": (
                        "Content-Type, X-Nyx-Selection-Revision, "
                        "Authorization, Last-Event-ID, X-Nyx-Client"
                    ),
                },
            )
            if request.headers.get("access-control-request-private-network") == "true":
                response.headers["Access-Control-Allow-Private-Network"] = "true"
        else:
            presented = request.headers.get("authorization", "")
            root_authorized = bool(token) and secrets.compare_digest(
                presented.encode(), f"Bearer {token}".encode()
            )
            device_authorized = False
            if token and not root_authorized and host is not None:
                device_authorized = await host.authenticate_device(
                    presented.removeprefix("Bearer ").strip()
                    if presented.startswith("Bearer ") else ""
                )
            request.state.nyx_auth = "root" if root_authorized else (
                "device" if device_authorized else ""
            )
            if (
                token and request.url.path not in ("/api/ready", "/api/devices/pair")
                and not (root_authorized or device_authorized)
            ):
                response = JSONResponse(
                    status_code=401, content={"detail": "Authentication required"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            else:
                response = None
            if (
                response is None
                and request.method in ("POST", "PUT", "PATCH", "DELETE")
                and isinstance(route, APIRoute)
            ):
                content_type = request.headers.get("content-type", "")
                media = content_type.split(";", 1)[0].strip().lower()
                if route.body_field is not None:
                    required = getattr(
                        route.body_field.field_info, "media_type", "application/json"
                    )
                    if media != required or (
                        media == "multipart/form-data"
                        and "boundary=" not in content_type.lower()
                    ):
                        response = reject(415, "unsupported_media_type")
                elif await request.body():
                    response = reject(415, "unsupported_media_type")
            if response is None:
                response = await call_next(request)
        if origin is not None and origin in trusted_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            vary = response.headers.get("Vary")
            response.headers["Vary"] = f"{vary}, Origin" if vary else "Origin"
        return response


class _PairingPayload(BaseModel):
    name: str = Field(
        ...,
        min_length=1,
        max_length=policy("api", "limits.PairingPayload_name_max_length", int),
        strict=True,
    )

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("name must contain non-whitespace text")
        return name


class _PairPayload(_PairingPayload):
    code: str = Field(
        ...,
        min_length=1,
        max_length=policy("api", "limits.PairPayload_code_max_length", int),
        strict=True,
    )


class _HostObservePayload(_ObservePayload):
    sample_id: str = Field(
        min_length=1,
        max_length=policy("api", "limits.HostObservePayload_sample_id_max_length", int),
        strict=True,
    )
    character_id: str | None = None
    selection_revision: int | None = Field(default=None, ge=0)


def build_host_app(host: _Host, *, launch_nonce: str | None) -> FastAPI:
    """Serve the formal instance through both established Nyx API paths."""
    fast = FastAPI(title="Nyx Agent")
    fast.add_exception_handler(RequestValidationError, _validation_error)
    bound: FastAPI | None = None

    async def sandbox_command(
        session: UUID, operation: str, **data: object,
    ) -> dict[str, Any]:
        try:
            return await host.sandbox.command(str(session), operation, **data)
        except SandboxRestarted as error:
            raise HTTPException(
                404, policy("eval", "sandbox.copy.restarted", str),
            ) from error
        except SandboxUnavailable as error:
            raise HTTPException(
                503, policy("eval", "sandbox.copy.unavailable", str),
            ) from error

    @fast.put("/api/sandbox/visibility")
    async def sandbox_visibility(
        payload: _SandboxVisibilityPayload, request: Request,
    ) -> dict[str, bool]:
        _require_desktop(request)
        await host.set_sandbox_visibility(payload.visible)
        return {"visible": payload.visible}

    @fast.post("/api/sandbox")
    async def start_sandbox(response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        try:
            return await host.sandbox.start()
        except (SandboxRestarted, SandboxUnavailable) as error:
            raise HTTPException(
                503, policy("eval", "sandbox.copy.unavailable", str),
            ) from error

    @fast.get("/api/sandbox/{session}")
    async def sandbox_snapshot(session: UUID, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return await sandbox_command(session, "snapshot")

    @fast.post("/api/sandbox/{session}/tick")
    async def sandbox_advance(
        session: UUID, payload: _SandboxAdvancePayload,
    ) -> dict[str, Any]:
        return await sandbox_command(
            session, "tick", request_id=str(payload.request_id),
        )

    @fast.post("/api/sandbox/{session}/chat")
    async def sandbox_chat(
        session: UUID, payload: _SandboxChatPayload,
    ) -> dict[str, Any]:
        return await sandbox_command(
            session, "chat", request_id=str(payload.request_id),
            message=payload.message,
        )

    @fast.get("/api/sandbox/{session}/eval/{record_id}/prompt", response_model=None)
    async def sandbox_prompt(
        session: UUID, record_id: str, response: Response,
    ) -> list[LlmMessage] | None:
        response.headers["Cache-Control"] = "no-store"
        result = await sandbox_command(session, "prompt", record_id=record_id)
        if not result["found"]:
            raise HTTPException(404, policy("eval", "sandbox.copy.restarted", str))
        return cast(list[LlmMessage] | None, result["prompt"])

    @fast.get("/api/e2e-report")
    async def e2e_report() -> AcceptanceReport | None:
        try:
            return await asyncio.to_thread(read_report, host.root / REPORT_PATH)
        except (OSError, ValidationError) as error:
            raise HTTPException(
                503, policy("eval", "e2e.unavailable", str)
            ) from error

    @fast.get("/api/ready")
    async def ready() -> dict[str, str | None]:
        return {
            "service": policy("runtime", "desktop.service", str),
            "launch_nonce": launch_nonce,
        }

    @fast.post("/api/devices/pairing")
    async def create_pairing(
        payload: _PairingPayload, request: Request
    ) -> dict[str, Any]:
        if not os.environ.get("NYX_AUTH_TOKEN"):
            raise HTTPException(404, "Device pairing is disabled")
        if request.state.nyx_auth != "root":
            raise HTTPException(403, "Root authentication required")
        code, expires_at = await host.create_pairing_code(payload.name)
        return {"code": code, "expires_at": expires_at}

    @fast.post("/api/devices/pair")
    async def pair_device(payload: _PairPayload) -> dict[str, str]:
        if not os.environ.get("NYX_AUTH_TOKEN"):
            raise HTTPException(404, "Device pairing is disabled")
        result = await host.redeem_pairing_code(payload.code, payload.name)
        if result is None:
            raise HTTPException(401, "Invalid pairing code")
        device_id, access_token = result
        return {"device_id": device_id, "access_token": access_token}

    @fast.get("/api/devices")
    async def devices(request: Request) -> list[dict[str, Any]]:
        if not os.environ.get("NYX_AUTH_TOKEN"):
            raise HTTPException(404, "Device pairing is disabled")
        if request.state.nyx_auth != "root":
            raise HTTPException(403, "Root authentication required")
        return await host.list_devices()

    @fast.delete("/api/devices/{device_id}")
    async def revoke_device(device_id: str, request: Request) -> None:
        if not os.environ.get("NYX_AUTH_TOKEN"):
            raise HTTPException(404, "Device pairing is disabled")
        if request.state.nyx_auth != "root":
            raise HTTPException(403, "Root authentication required")
        if not await host.revoke_device(device_id):
            raise HTTPException(404, "Device not found")

    @fast.get("/api/characters")
    async def characters() -> dict[str, Any]:
        record = host.record
        identity = record["id"]
        async with host.database.lock:
            sync_error = await (
                await host.database.conn.execute(
                    "SELECT error FROM presence_delivery WHERE character_id=? "
                    "AND status='pending' AND attempts>=? "
                    "ORDER BY sequence DESC LIMIT 1",
                    (identity, policy("events", "bus._DELIVERY_MAX_ATTEMPTS", int)),
                )
            ).fetchone()
        manifest = host.card.manifest
        return {
            "characters": [
                {key: record[key] for key in ("id", "name", "status", "error")}
                | {
                    "assets": {
                        key: f"/api/characters/{identity}/assets/{key}"
                        for key in manifest.assets
                    },
                    "sync_error": sync_error["error"] if sync_error else None,
                }
            ],
            "current_id": identity,
            "selection_revision": host.revision,
            "limit": 1,
        }

    @fast.put("/api/characters/current", status_code=410)
    @fast.post("/api/characters", status_code=410)
    @fast.post("/api/characters/create", status_code=410)
    @fast.delete("/api/characters/{identity}", status_code=410)
    @fast.post("/api/characters/{identity}/restore", status_code=410)
    @fast.post("/api/characters/{identity}/retry-start", status_code=410)
    async def retired_character_management() -> None:
        raise HTTPException(
            410, policy("api", "routes.copy.character_management_removed", str)
        )

    def known(identity: str) -> None:
        if identity != host.record["id"]:
            raise HTTPException(404, policy("api", "routes.copy.known_text", str))

    @fast.get("/api/characters/{identity}/card")
    async def character_card(identity: str) -> dict[str, Any]:
        known(identity)
        card = host.card
        return card.manifest.model_dump(mode="json") | {
            "canon": card.files["canon.md"].decode("utf-8"),
            "character_reference": card.files.get(
                "character-reference.md", b""
            ).decode("utf-8"),
        }

    @fast.get("/api/characters/{identity}/assets/{key}")
    async def asset(identity: str, key: str) -> FileResponse:
        known(identity)
        directory = BUILTIN_CARD
        card = host.card
        if key not in card.manifest.assets:
            raise HTTPException(404, policy("api", "routes.copy.asset_text", str))
        return FileResponse(directory / card.manifest.assets[key])

    @fast.post("/api/observe")
    async def observe(payload: _HostObservePayload, request: Request) -> dict[str, Any]:
        _require_desktop(request)
        if payload.sampled_at > time.time():
            raise HTTPException(422, "sampled_at is in the future")
        try:
            sequence = await host.observe(payload.model_dump(), desktop=True)
        except Exception as error:
            raise HTTPException(
                503, policy("api", "routes.copy.observe_text", str)
            ) from error
        return {"sequence": sequence, "event_id": f"presence:{sequence}"}

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal bound
        path = scope["path"]
        if path.startswith("/api/characters/"):
            parts = path[len("/api/characters/") :].split("/", 1)
            identity = parts[0]
            relative = "/api/" + (parts[1] if len(parts) == 2 else "")
        else:
            identity, relative = "nyx", path
        if relative == "/api/observe":
            await JSONResponse(
                {"detail": policy("api", "routes.copy.dispatch_text_2", str)},
                status_code=404,
            )(scope, receive, send)
            return
        record, app = host.record, host.app
        response: Response | None = None
        if identity != record["id"]:
            response = JSONResponse(
                {"detail": policy("api", "routes.copy.known_text", str)},
                status_code=404,
            )
        elif host.closing or record["status"] != "RUNNING" or app is None:
            response = JSONResponse(
                {"detail": policy("api", "routes.copy.dispatch_text", str)},
                status_code=503,
            )
        elif scope["method"] in ("POST", "PUT", "PATCH", "DELETE"):
            headers = dict(scope["headers"])
            expected = str(host.revision).encode()
            # Older clients use the scoped path and send the host revision.
            stale = path.startswith("/api/characters/") and (
                headers.get(b"x-nyx-selection-revision") != expected
            )
            if stale:
                response = JSONResponse(
                    {"detail": policy("api", "routes.copy.dispatch_text_3", str)},
                    status_code=409,
                )
        if response is not None:
            await response(scope, receive, send)
            return
        assert app is not None
        if bound is None:
            from nyx.runtime import root_event

            bound = build_app(
                app,
                root_event=root_event,
                max_epub_bytes=policy("runtime", "main._MAX_EPUB_BYTES", int),
                sse_queue_size=policy(
                    "api", "routes.parameters.dispatch_sse_queue_size", int
                ),
                launch_nonce=launch_nonce,
            )
        task = asyncio.current_task()
        if task is not None:
            host.requests.add(task)
        try:
            await bound(
                {
                    **scope,
                    "path": relative,
                    "raw_path": relative.encode(),
                    "root_path": "",
                },
                receive,
                send,
            )
        finally:
            if task is not None:
                host.requests.discard(task)

    fast.mount("/api/characters", dispatch)
    fast.mount("/api", dispatch)
    install_local_guard(fast, host)
    return fast
