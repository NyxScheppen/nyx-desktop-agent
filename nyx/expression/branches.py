"""Conversation branches made from immutable snapshots of completed turns."""

import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, cast

from nyx.db import Database
from nyx.expression.photos import ChatPhoto, ChatPhotos, PhotoUpload
from nyx.llm.client import LlmClient
from nyx.memory.conversation_chunks import text_tokens
from nyx.memory.facts import format_source_time, is_fact_query, parse_fact_extraction
from nyx.policy import policy
from nyx.types import LlmMessage, ReplyAnnotation

_PAGE = policy("expression", "conversation_branches.page_size", int)
_RECENT = policy("expression", "conversation_branches.recent_turns", int)
_RECALL = policy("expression", "conversation_branches.recall_turns", int)
_BUDGET = policy("expression", "conversation_branches.context_characters", int)
_LOGGER = logging.getLogger(__name__)


class BranchConflict(ValueError):
    """The requested operation no longer matches the branch state."""


class InvalidBranchAnnotation(ValueError):
    """The selected text is outside the branch's visible speech."""


@dataclass(frozen=True)
class BranchInput:
    id: str
    text: str
    photo_id: str | None = None


@dataclass(frozen=True)
class BranchEvidence:
    input: BranchInput
    position: int
    timestamp: float


@dataclass(frozen=True)
class BranchTurn:
    id: str
    position: int
    timestamp: float
    inputs: list[BranchInput]
    reply: str
    previous_turn_id: str | None = None
    reply_kind: str | None = None
    annotation: ReplyAnnotation | None = None
    answered_attempt_id: str | None = None


@dataclass(frozen=True)
class ConversationBranch:
    id: str
    parent_id: str | None
    cut_turn_id: str
    head_turn_id: str
    created_at: float
    name: str | None = None
    before_turn: bool = False


class Branches:
    def __init__(
        self,
        db: Database,
        read_terminal: Callable[[str, int], Awaitable[BranchTurn]],
        generate: Callable[
            [list[LlmMessage], list[BranchEvidence], str], Awaitable[str]
        ],
        answer_question: Callable[
            [str, str, float], Awaitable[str | None]
        ] | None = None,
    ) -> None:
        self.db = db
        self.photos = ChatPhotos(db)
        self.read_terminal = read_terminal
        self.generate = generate
        self.answer_question = answer_question

    async def list_branches(self) -> list[ConversationBranch]:
        async with self.db.lock:
            cursor = await self.db.conn.execute(
                "SELECT * FROM conversation_branch ORDER BY created_at DESC, id DESC"
            )
            return [self._branch(row) for row in await cursor.fetchall()]

    async def history(
        self,
        branch_id: str | None,
        before: int | None = None,
    ) -> tuple[list[BranchTurn], bool, str | None]:
        async with self.db.transaction():
            if branch_id is None:
                turns = await self._main_turns(before=before, limit=_PAGE + 1)
                head = None
            else:
                branch = await self._get(branch_id)
                turns = await self._turns(branch_id, before=before, limit=_PAGE + 1)
                head = branch.head_turn_id
        return list(reversed(turns[:_PAGE])), len(turns) > _PAGE, head

    async def fork(
        self,
        identity: str,
        parent_id: str | None,
        cut_turn_id: str,
        name: str | None = None,
        before_turn: bool = False,
    ) -> ConversationBranch:
        async with self.db.transaction(write=True):
            existing = await self._find(identity)
            if existing is not None:
                return self._check_fork(
                    existing, parent_id, cut_turn_id, name, before_turn,
                )
            if parent_id is None:
                prefix = await self._main_turns(cut_turn_id=cut_turn_id)
            else:
                cut = await self._find_turn(parent_id, cut_turn_id)
                if cut is None:
                    raise KeyError(cut_turn_id)
                prefix = await self._turns(parent_id, before=cut.position + 1)
            if not prefix or prefix[0].id != cut_turn_id:
                raise KeyError(cut_turn_id)
            if before_turn:
                prefix = prefix[1:]
            created = ConversationBranch(
                identity, parent_id, cut_turn_id, prefix[0].id if prefix else identity,
                time.time(), name, before_turn,
            )
            cursor = await self.db.conn.execute(
                "INSERT INTO conversation_branch "
                "(id, parent_id, cut_turn_id, head_turn_id, created_at, "
                "name, before_turn) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (id) DO NOTHING",
                (identity, parent_id, cut_turn_id, created.head_turn_id,
                 created.created_at, name, int(before_turn)),
            )
            if cursor.rowcount == 0:
                existing = await self._get(identity)
                return self._check_fork(
                    existing, parent_id, cut_turn_id, name, before_turn,
                )
            previous = None
            for position, turn in enumerate(reversed(prefix), start=1):
                await self._insert(
                    identity,
                    replace(
                        turn,
                        position=position,
                        previous_turn_id=previous,
                    ),
                )
                previous = turn.id
            return created

    @staticmethod
    def _check_fork(
        branch: ConversationBranch,
        parent_id: str | None,
        cut_turn_id: str,
        name: str | None,
        before_turn: bool,
    ) -> ConversationBranch:
        if (branch.parent_id, branch.cut_turn_id, branch.name, branch.before_turn) != (
            parent_id, cut_turn_id, name, before_turn,
        ):
            raise BranchConflict(branch.id)
        return branch

    async def reply(
        self,
        branch_id: str,
        identity: str,
        expected_head: str,
        message: str,
        annotation: ReplyAnnotation | None = None,
        *,
        photo: PhotoUpload | None = None,
        recognize: Callable[[PhotoUpload, str], Awaitable[str]] | None = None,
    ) -> BranchTurn:
        item = BranchInput(identity, message, identity if photo is not None else None)
        digest = photo.digest if photo is not None else None
        async with self.db.transaction():
            existing = await self._retry(
                branch_id, expected_head, item, annotation, digest,
            )
            if existing is not None:
                return replace(
                    existing,
                    answered_attempt_id=await self._answered_attempt_id(existing.id),
                )
            if (await self._get(branch_id)).head_turn_id != expected_head:
                raise BranchConflict(branch_id)
            history = await self._turns(branch_id)
        if annotation is not None:
            anchor = next(
                (turn for turn in history if turn.id == annotation["reply_event_id"]),
                None,
            )
            if (
                anchor is None
                or anchor.reply_kind != "speak"
                or annotation["quote"] not in anchor.reply
                or annotation["comment"] != message
            ):
                raise InvalidBranchAnnotation(branch_id)
        messages, evidence = self._context(
            history, self._annotation_context(message, annotation)
        )
        visual: ChatPhoto | None = None
        if photo is not None:
            assert recognize is not None
            visual = ChatPhoto(
                identity, time.time(), message, await recognize(photo, message),
            )
            if not message:
                messages[-1] = LlmMessage(
                    role="user", content=policy("vision", "chat.photo_only", str),
                )
        photo_context = await self.photos.context(
            message, branch_id=branch_id, current_photo=visual,
        )
        if photo_context:
            messages.insert(-1, LlmMessage(role="system", content=photo_context))
        answer = await self.generate(messages, evidence, identity)
        if not answer.strip():
            raise RuntimeError(
                policy("expression", "conversation_branches.copy.empty", str)
            )
        turn = BranchTurn(
            identity,
            history[0].position + 1 if history else 1,
            visual.timestamp if visual is not None else time.time(),
            [item],
            answer,
            expected_head,
            "speak",
            annotation,
        )
        async with self.db.transaction():
            cursor = await self.db.conn.execute(
                "UPDATE conversation_branch SET head_turn_id=? "
                "WHERE id=? AND head_turn_id=?",
                (identity, branch_id, expected_head),
            )
            if cursor.rowcount == 0:
                existing = await self._retry(
                    branch_id, expected_head, item, annotation, digest,
                )
                if existing is None:
                    raise BranchConflict(branch_id)
                return replace(
                    existing,
                    answered_attempt_id=await self._answered_attempt_id(existing.id),
                )
            if photo is not None and visual is not None:
                if await self.photos.digest(identity) is not None:
                    raise BranchConflict(identity)
                await self.photos.insert(visual, photo, main=False)
            await self._insert(branch_id, turn)
            if (
                self.answer_question is not None
                and history
                and history[0].reply_kind == "ask"
            ):
                turn = replace(
                    turn,
                    answered_attempt_id=await self.answer_question(
                        history[0].id, identity, turn.timestamp,
                    ),
                )
        return turn

    async def _main_turns(
        self,
        *,
        before: int | None = None,
        cut_turn_id: str | None = None,
        limit: int | None = None,
    ) -> list[BranchTurn]:
        # Resolve the latest terminal per input before applying the page/cut range.
        statement = (
            "WITH terminals AS (SELECT e.id, e.event_seq, ROW_NUMBER() OVER "
            "(PARTITION BY e.correlation_id ORDER BY e.timestamp DESC, e.id DESC) "
            "AS rank "
            "FROM event_log e JOIN event_log u ON e.correlation_id=u.id "
            "WHERE u.type='user_message' AND e.type IN ('speak','ask')) "
            "SELECT id, event_seq FROM terminals WHERE rank=1"
        )
        parameters: list[int | str] = []
        if cut_turn_id is not None:
            statement += (
                " AND event_seq <= (SELECT event_seq FROM terminals WHERE id=?)"
            )
            parameters.append(cut_turn_id)
        if before is not None:
            statement += " AND event_seq < ?"
            parameters.append(before)
        statement += " ORDER BY event_seq DESC"
        if limit is not None:
            statement += " LIMIT ?"
            parameters.append(limit)
        cursor = await self.db.conn.execute(statement, parameters)
        return [
            await self.read_terminal(str(row["id"]), int(row["event_seq"]))
            for row in await cursor.fetchall()
        ]

    async def _find(self, identity: str) -> ConversationBranch | None:
        cursor = await self.db.conn.execute(
            "SELECT * FROM conversation_branch WHERE id=?", (identity,)
        )
        row = await cursor.fetchone()
        return None if row is None else self._branch(row)

    async def _get(self, identity: str) -> ConversationBranch:
        branch = await self._find(identity)
        if branch is None:
            raise KeyError(identity)
        return branch

    @staticmethod
    def _branch(row: Any) -> ConversationBranch:
        return ConversationBranch(
            row["id"],
            row["parent_id"],
            row["cut_turn_id"],
            row["head_turn_id"],
            row["created_at"],
            row["name"],
            bool(row["before_turn"]),
        )

    @staticmethod
    def _turn(row: Any) -> BranchTurn:
        inputs = [BranchInput(*item) for item in json.loads(row["inputs"])]
        kind = row["reply_kind"]
        if kind is None and len(inputs) == 1 and inputs[0].id == row["turn_id"]:
            # Legacy branch-generated replies used the request ID for both.
            kind = "speak"
        return BranchTurn(
            row["turn_id"],
            row["position"],
            row["timestamp"],
            inputs,
            row["reply"],
            row["previous_turn_id"],
            kind,
            json.loads(row["annotation"]) if row["annotation"] is not None else None,
        )

    async def _turns(
        self,
        branch_id: str,
        *,
        before: int | None = None,
        limit: int | None = None,
    ) -> list[BranchTurn]:
        statement = "SELECT * FROM conversation_branch_turn WHERE branch_id=?"
        parameters: list[int | str] = [branch_id]
        if before is not None:
            statement += " AND position < ?"
            parameters.append(before)
        statement += " ORDER BY position DESC"
        if limit is not None:
            statement += " LIMIT ?"
            parameters.append(limit)
        cursor = await self.db.conn.execute(statement, parameters)
        return [self._turn(row) for row in await cursor.fetchall()]

    async def _find_turn(self, branch_id: str, identity: str) -> BranchTurn | None:
        cursor = await self.db.conn.execute(
            "SELECT * FROM conversation_branch_turn WHERE branch_id=? AND turn_id=?",
            (branch_id, identity),
        )
        row = await cursor.fetchone()
        return None if row is None else self._turn(row)

    async def _answered_attempt_id(self, reply_id: str) -> str | None:
        cursor = await self.db.conn.execute(
            "SELECT id FROM expression_interaction_attempt "
            "WHERE answer_event_id=? LIMIT 1",
            (reply_id,),
        )
        row = await cursor.fetchone()
        return None if row is None else str(row["id"])

    async def _retry(
        self,
        branch_id: str,
        expected_head: str,
        item: BranchInput,
        annotation: ReplyAnnotation | None,
        digest: str | None,
    ) -> BranchTurn | None:
        turn = await self._find_turn(branch_id, item.id)
        if turn is not None and (
            turn.previous_turn_id != expected_head
            or turn.inputs != [item]
            or turn.annotation != annotation
            or (digest is not None and await self.photos.digest(item.id) != digest)
        ):
            raise BranchConflict(item.id)
        return turn

    async def _insert(self, branch_id: str, turn: BranchTurn) -> None:
        await self.db.conn.execute(
            "INSERT INTO conversation_branch_turn "
            "(branch_id, position, turn_id, timestamp, inputs, reply, "
            "previous_turn_id, reply_kind, annotation) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                branch_id,
                turn.position,
                turn.id,
                turn.timestamp,
                json.dumps(
                    [
                        (item.id, item.text, item.photo_id)
                        if item.photo_id is not None else (item.id, item.text)
                        for item in turn.inputs
                    ],
                    ensure_ascii=False,
                ),
                turn.reply,
                turn.previous_turn_id,
                turn.reply_kind,
                json.dumps(turn.annotation, ensure_ascii=False)
                if turn.annotation else None,
            ),
        )
        for item in turn.inputs:
            if item.photo_id is not None:
                await self.db.conn.execute(
                    "INSERT INTO chat_photo_branch (branch_id, photo_id) VALUES (?, ?) "
                    "ON CONFLICT (branch_id, photo_id) DO NOTHING",
                    (branch_id, item.photo_id),
                )

    @staticmethod
    def _annotation_context(message: str, annotation: ReplyAnnotation | None) -> str:
        if annotation is None:
            return message
        template = policy(
            "expression", "conversation_branches.annotation_template", str,
        )
        return template.format(quote=annotation["quote"], comment=message)

    @staticmethod
    def _context(
        history: list[BranchTurn],
        message: str,
    ) -> tuple[list[LlmMessage], list[BranchEvidence]]:
        # Reserve space for older evidence when the recent tail fills the budget.
        budget = max(0, _BUDGET - len(message))
        recent: list[LlmMessage] = []
        recent_evidence: list[BranchEvidence] = []
        older = history
        for turn in history[:_RECENT]:
            entries: list[LlmMessage] = [
                *(LlmMessage(role="user", content=Branches._annotation_context(
                    item.text, turn.annotation,
                )) for item in turn.inputs),
                LlmMessage(role="assistant", content=turn.reply),
            ]
            size = sum(len(entry["content"]) for entry in entries)
            if size > budget // 2:
                break
            budget -= size
            recent[0:0] = entries
            recent_evidence[0:0] = [
                BranchEvidence(item, turn.position, turn.timestamp)
                for item in turn.inputs
            ]
            older = older[1:]
        terms = set(text_tokens(message))
        ranked: list[tuple[int, BranchEvidence]] = []
        for turn in older:
            for item in turn.inputs:
                overlap = len(terms.intersection(text_tokens(item.text)))
                if overlap:
                    ranked.append(
                        (
                            overlap,
                            BranchEvidence(item, turn.position, turn.timestamp),
                        )
                    )
        ranked.sort(key=lambda pair: (pair[0], pair[1].position), reverse=True)
        evidence: list[BranchEvidence] = []
        for _, item in ranked[:_RECALL]:
            text = item.input.text
            if len(text) <= budget:
                budget -= len(text)
                evidence.append(item)
        messages: list[LlmMessage] = []
        if evidence:
            evidence.sort(key=lambda entry: entry.position)
            heading = policy(
                "expression", "conversation_branches.evidence_heading", str
            )
            rendered = json.dumps(
                [item.input.text for item in evidence],
                ensure_ascii=False,
            )
            messages.append(LlmMessage(role="system", content=heading + rendered))
        return (
            [*messages, *recent, LlmMessage(role="user", content=message)],
            [*evidence, *recent_evidence],
        )


async def project_branch_facts(
    llm: LlmClient,
    query: str,
    evidence: list[BranchEvidence],
    identity: str,
) -> LlmMessage | None:
    """Apply current fact values using only certified quotes from visible inputs."""
    if not evidence or not is_fact_query(query):
        return None
    base = policy("expression", "conversation_branches.fact_extract_base", str)
    prompt = policy("expression", "conversation_branches.fact_extract_prompt", str)
    sources = [
        {
            "source_id": item.input.id,
            "text": item.input.text,
            "timestamp": format_source_time(item.timestamp),
        }
        for item in evidence
    ]
    try:
        output = await llm.complete(
            [
                LlmMessage(role="system", content=f"{base}\n\n{prompt}"),
                LlmMessage(
                    role="user",
                    content=json.dumps(
                        {"question": query, "sources": sources},
                        ensure_ascii=False,
                    ),
                ),
            ],
            module="memory",
            output_type="branch_fact_extraction",
            correlation_id=identity,
            json_mode=True,
        )
        answer: object = json.loads(output.content)
        current = _current_branch_facts(answer, evidence)
    except Exception:
        _LOGGER.exception(
            policy("expression", "conversation_branches.fact_error", str),
            identity,
        )
        return None
    if not current:
        return None
    heading = policy("expression", "conversation_branches.fact_heading", str)
    return LlmMessage(
        role="system",
        content=heading + json.dumps(current, ensure_ascii=False),
    )


def _current_branch_facts(
    answer: object,
    evidence: list[BranchEvidence],
) -> list[dict[str, str | int]]:
    if not isinstance(answer, dict):
        return []
    raw = cast(dict[str, object], answer).get("facts")
    if not isinstance(raw, list):
        return []
    # Replay evidence order, independently of the order returned by the model.
    by_id = {item.input.id: index for index, item in enumerate(evidence)}
    candidates: list[tuple[int, dict[str, Any]]] = []
    for value in cast(list[object], raw):
        if not isinstance(value, dict):
            continue
        candidate = cast(dict[str, Any], value)
        identity, quote = candidate.get("source_id"), candidate.get("quote")
        if not isinstance(identity, str) or not isinstance(quote, str):
            continue
        index = by_id.get(identity)
        if (
            index is None
            or not quote.strip()
            or quote not in evidence[index].input.text
        ):
            continue
        candidates.append((index, candidate))
    candidates.sort(
        key=lambda entry: (
            entry[0],
            evidence[entry[0]].input.text.find(entry[1]["quote"]),
        )
    )
    current: dict[tuple[str, str, str | None], dict[str, str | int]] = {}
    for index, candidate in candidates:
        item = evidence[index]
        parsed = parse_fact_extraction(
            json.dumps({"facts": [candidate]}),
            valid_from=item.timestamp,
            source_scope="quoted",
        )
        for fact in parsed.facts:
            value_key = fact.object_value if fact.multi_valued else None
            current[fact.subject, fact.predicate, value_key] = {
                "subject": fact.subject,
                "predicate": fact.predicate,
                "object": fact.object_value,
                "polarity": fact.polarity,
                "source_id": item.input.id,
                "quote": candidate["quote"],
                "valid_from": format_source_time(item.timestamp),
            }
    return list(current.values())
