import asyncio
import hashlib
import heapq
import json
import logging
import re
import time
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from itertools import islice
from typing import Any, cast
from uuid import uuid4

from nyx.behavior.service import BehaviorService
from nyx.config import MemoryConfig
from nyx.enums import EventType, MemoryEdgeKind, MemoryKind, MemoryType
from nyx.eval.evaluator import Evaluator
from nyx.events.bus import EventBus
from nyx.events.event import internal_event
from nyx.llm.client import LlmClient
from nyx.memory.ann import AnnIndex, Projection, add_sorted_run, discard_sorted_run
from nyx.memory.conversation_chunks import index_version
from nyx.memory.conversation_indexing import maintain_indexes
from nyx.memory.conversation_retrieval import ConversationRetrieval
from nyx.memory.facts import (
    FactCandidate,
    MemoryFactStore,
    extract_fact_candidates,
    format_source_time,
    parse_fact_extraction,
)
from nyx.memory.retrieval import (
    _MIN_RECALL_COSINE,  # pyright: ignore[reportPrivateUsage]
    _MIN_RECALL_KEYWORD_SCORE,  # pyright: ignore[reportPrivateUsage]
    EmbedFn,
    MemoryRetrieval,
    extract_keywords,
)
from nyx.memory.segments import append_turn, search_segments, should_continue
from nyx.memory.store import MemoryStore
from nyx.policy import policy
from nyx.types import (
    ConversationSegment,
    Event,
    Memory,
    MemoryEdge,
    MemoryFact,
    ReadingEvidence,
)

_SEGMENT_EVALUATION_SYSTEM = (
    policy("memory", "facade._SEGMENT_EVALUATION_SYSTEM", str)
)

_FACT_EXTRACTION_SYSTEM = (
    policy("memory", "facade._FACT_EXTRACTION_SYSTEM", str)
)

_SOURCE_DIGEST_SYSTEM = (
    policy("memory", "facade._SOURCE_DIGEST_SYSTEM", str)
)

_SOURCE_CONTENT_CATEGORIES = {
    "fiction",
    "nonfiction",
    "essay",
    "poetry",
    "drama",
    "reference",
    "unknown",
}
_SOURCE_DIGEST_MAX_CHARS = policy("memory", "facade._SOURCE_DIGEST_MAX_CHARS", int)
_SOURCE_TOPIC_PREFIXES = ("book:", "material:", "web:", "local:")

_CONTRADICTION_SYSTEM = (
    policy("memory", "facade._CONTRADICTION_SYSTEM", str)
)

_PERSIST_SEMANTIC_CANDIDATE_K = policy(
    "memory", "facade._PERSIST_SEMANTIC_CANDIDATE_K", int
)
_CONTRADICTION_CANDIDATE_K = policy("memory", "facade._CONTRADICTION_CANDIDATE_K", int)
_CONTRADICTION_SIM_THRESHOLD = policy(
    "memory", "facade._CONTRADICTION_SIM_THRESHOLD", float
)
_DEDUP_SIM_THRESHOLD = policy("memory", "facade._DEDUP_SIM_THRESHOLD", float)
_LESSON_PROMOTE_THRESHOLD = policy("memory", "facade._LESSON_PROMOTE_THRESHOLD", int)
_EPISODE_DEDUP_SIM_THRESHOLD = policy(
    "memory", "facade._EPISODE_DEDUP_SIM_THRESHOLD", float
)
_EPISODE_DEDUP_WINDOW_SECONDS = policy(
    "memory", "facade._EPISODE_DEDUP_WINDOW_SECONDS", float
)
_EDGE_SEMANTIC_CANDIDATE_K = policy("memory", "facade._EDGE_SEMANTIC_CANDIDATE_K", int)
_EDGE_ENTITY_CANDIDATE_K = policy("memory", "facade._EDGE_ENTITY_CANDIDATE_K", int)
_EDGE_KEYWORD_CANDIDATE_K = policy("memory", "facade._EDGE_KEYWORD_CANDIDATE_K", int)
_EDGE_TEMPORAL_CANDIDATE_K = policy("memory", "facade._EDGE_TEMPORAL_CANDIDATE_K", int)
_EDGE_LLM_CANDIDATE_K = policy("memory", "facade._EDGE_LLM_CANDIDATE_K", int)
_EDGE_PER_KIND_LIMIT = policy("memory", "facade._EDGE_PER_KIND_LIMIT", int)
_EDGE_TOTAL_LIMIT = policy("memory", "facade._EDGE_TOTAL_LIMIT", int)
_ENTITY_THRESHOLD = policy("memory", "facade._ENTITY_THRESHOLD", float)
_KEYWORD_THRESHOLD = policy("memory", "facade._KEYWORD_THRESHOLD", float)
_TEMPORAL_WINDOW_SECONDS = policy("memory", "facade._TEMPORAL_WINDOW_SECONDS", float)
_CONTENT_PREVIEW_CHARS = policy("memory", "facade._CONTENT_PREVIEW_CHARS", int)
_NEGATION_WORDS = policy("memory", "facade._NEGATION_WORDS", tuple[str, ...])
_ENGLISH_NEGATION_RE = policy("memory", "facade._ENGLISH_NEGATION_RE", re.Pattern[str])
_NUMBER_RE = policy("memory", "facade._NUMBER_RE", re.Pattern[str])
_TIME_ANCHOR_RE = policy("memory", "facade._TIME_ANCHOR_RE", re.Pattern[str])
_ENTITY_BOOK_RE = policy("memory", "facade._ENTITY_BOOK_RE", re.Pattern[str])
_ENTITY_ASCII_RE = policy("memory", "facade._ENTITY_ASCII_RE", re.Pattern[str])
_ENTITY_PROPER_RE = policy("memory", "facade._ENTITY_PROPER_RE", re.Pattern[str])
_ENTITY_CJK_RE = policy("memory", "facade._ENTITY_CJK_RE", re.Pattern[str])
_RELATION_EDGE_KINDS = policy(
    "memory", "facade._RELATION_EDGE_KINDS", set[MemoryEdgeKind]
)
_PRUNE_KIND_WEIGHT = policy(
    "memory", "facade._PRUNE_KIND_WEIGHT", dict[MemoryEdgeKind, float]
)


@dataclass
class PersistSemanticHit:
    memory: Memory
    cosine: float


@dataclass
class _PersistResult:
    memory: Memory
    candidates: list[PersistSemanticHit]
    created: bool
    created_event: Event | None = None
    created_facts: int = 0


def _new_memory(
    content: str,
    kind: MemoryKind,
    summary: str,
    type: MemoryType,
    topics: list[str] | None = None,
    aspect: list[str] | None = None,
) -> Memory:
    """构造一条新记忆：id/created_at/freshness/recall_count/embedding 固定尾段。

    aspect 缺省空列表（多数记忆无 aspect），画像记忆显式传入。
    """
    return Memory(
        id=str(uuid4()),
        created_at=time.time(),
        content=content,
        kind=kind,
        summary=summary,
        freshness=1.0,
        type=type,
        topics=_normalize_topics(topics or []),
        recall_count=0,
        aspect=aspect if aspect is not None else [],
        embedding=None,
    )


def _chunk_memory(chunk: ReadingEvidence) -> Memory:
    """Adapt source snapshots to the existing ANN index."""
    return Memory(
        id=chunk.id, created_at=chunk.created_at, content=chunk.content,
        kind=MemoryKind.KNOWLEDGE, summary=chunk.source_name, freshness=1.0,
        type=MemoryType.LONG_TERM, embedding=chunk.embedding,
    )


def _text_grams(text: str) -> set[str]:
    lowered = text.lower()
    return {lowered[index:index + 2] for index in range(len(lowered) - 1)}


_ChunkIndexes = tuple[
    dict[str, ReadingEvidence], AnnIndex, dict[str, AnnIndex],
    dict[str, list[list[str]]], dict[int, Projection],
]


def build_source_topic(kind: str, identifier: str) -> str:
    """Build a stable source label that fits the persisted topic bound."""
    source_kind = kind.strip()
    source_identifier = identifier.strip()
    if f"{source_kind}:" not in _SOURCE_TOPIC_PREFIXES:
        raise ValueError(
            policy("memory", "facade.templates.build_source_topic_text", str).format(
                p0=kind
            )
        )
    if not source_identifier:
        raise ValueError(policy("memory", "facade.copy.build_source_topic_text", str))
    digest = hashlib.sha256(source_identifier.encode("utf-8")).hexdigest()[:16]
    return f"{source_kind}:{digest}"[:24]


def _source_topic(memory: Memory) -> str | None:
    matches = [
        topic for topic in memory.topics if topic.startswith(_SOURCE_TOPIC_PREFIXES)
    ]
    if len(matches) > 1:
        raise ValueError(
            policy("memory", "facade.templates.source_topic_text", str).format(
                p0=memory.id
            )
        )
    if matches and not matches[0].partition(":")[2]:
        raise ValueError(
            policy("memory", "facade.templates.source_topic_text_2", str).format(
                p0=matches[0]
            )
        )
    return matches[0] if matches else None


def _work_title(source_name: str) -> str:
    name = source_name.strip() or policy("memory", "facade.copy.work_title_text", str)
    return name if name.startswith("《") and name.endswith("》") else f"《{name}》"


def _attribute_source_point(
    content: str,
    source_name: str,
    author: str,
    category: str,
) -> str:
    title = _work_title(source_name)
    if category == "fiction":
        return policy(
            "memory", "facade.templates.attribute_source_point_text", str
        ).format(p0=title, p1=content)
    if category == "essay":
        subject = author.strip() or policy(
            "memory", "facade.copy.attribute_source_point_text", str
        )
        return policy(
            "memory", "facade.templates.attribute_source_point_text_2", str
        ).format(p0=subject, p1=title, p2=content)
    if category in {"poetry", "drama", "unknown"}:
        return policy(
            "memory", "facade.templates.attribute_source_point_text_3", str
        ).format(p0=title, p1=content)
    return content


def _parse_source_digest(
    raw: str, source_name: str, author: str
) -> tuple[dict[str, object], list[dict[str, str]]]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(policy("memory", "facade.copy.parse_source_digest_text", str))
    parsed = cast(dict[str, Any], data)
    summary = parsed.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError(
            policy("memory", "facade.copy.parse_source_digest_text_2", str)
        )
    raw_themes = parsed.get("themes", [])
    if not isinstance(raw_themes, list):
        raise ValueError(
            policy("memory", "facade.copy.parse_source_digest_text_3", str)
        )
    themes = _normalize_topics(cast(list[object], raw_themes))
    raw_category = parsed.get("content_category", "unknown")
    category = (
        raw_category
        if isinstance(raw_category, str)
        and raw_category in _SOURCE_CONTENT_CATEGORIES
        else "unknown"
    )
    raw_points = parsed.get("points", [])
    if not isinstance(raw_points, list):
        raise ValueError(
            policy("memory", "facade.copy.parse_source_digest_text_4", str)
        )
    points: list[dict[str, str]] = []
    for raw_point in cast(list[object], raw_points)[
        : policy(
            "memory", "facade.parameters.parse_source_digest_value_chars_or_items", int
        )
    ]:
        if not isinstance(raw_point, dict):
            continue
        point = cast(dict[str, Any], raw_point)
        content = point.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        topic = point.get("topic")
        points.append(
            {
                "topic": topic.strip() if isinstance(topic, str) else "",
                "content": _attribute_source_point(
                    content.strip(), source_name, author, category
                ),
            }
        )
    profile: dict[str, object] = {
        "summary": summary.strip(),
        "themes": themes,
        "content_category": category,
    }
    return profile, points




def _normalize_topics(topics: Sequence[object]) -> list[str]:
    """Normalize bounded topic labels before persistence."""
    result: list[str] = []
    seen: set[str] = set()
    for topic in topics:
        if not isinstance(topic, str):
            continue
        if "\n" in topic or "\r" in topic:
            continue
        value = " ".join(topic.strip().split())[
            : policy(
                "memory", "facade.parameters.normalize_topics_value_chars_or_items", int
            )
        ]
        if value and value not in seen:
            seen.add(value)
            result.append(value)
            if len(result) == policy(
                "memory", "facade.parameters.normalize_topics_value_limit", int
            ):
                break
    return result


def _parse_segment_evaluation(
    raw: str, segment: ConversationSegment
) -> tuple[str, bool, str, str, list[str], str, list[str], list[str]]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(
            policy("memory", "facade.copy.parse_segment_evaluation_text", str)
        )
    parsed = cast(dict[str, Any], data)
    importance = parsed.get("importance", "normal")
    if importance not in {"low", "normal", "high"}:
        importance = "normal"
    long_term = parsed.get("long_term", False)
    if not isinstance(long_term, bool):
        long_term = False
    kind = parsed.get("memory_kind", "conversation")
    if kind not in {"episode", "user_profile", "conversation"}:
        kind = "conversation"
    summary = parsed.get("summary", segment.summary)
    if not isinstance(summary, str) or not summary.strip():
        summary = (
            segment.summary
            or segment.raw_content[
                : policy(
                    "memory",
                    "facade.parameters.parse_segment_evaluation_summary_chars_or_items",
                    int,
                )
            ]
        )
    topics = parsed.get("topics", [])
    if not isinstance(topics, list):
        topics = []
    event_ids: object = parsed.get("evidence_event_ids", [])
    valid_ids = set(segment.raw_event_ids)
    if not isinstance(event_ids, list):
        event_ids = []
    raw_topics = cast(list[object], topics)
    reason = parsed.get("reason", "")
    if not isinstance(reason, str):
        reason = ""
    evidence = [
        item for item in cast(list[object], event_ids)
        if isinstance(item, str) and item in valid_ids and item.endswith(":user")
    ]
    raw_segment_ids: object = parsed.get("evidence_segment_ids", [])
    segment_ids = (
        [item for item in cast(list[object], raw_segment_ids) if isinstance(item, str)]
        if isinstance(raw_segment_ids, list)
        else []
    )
    return (
        importance,
        long_term,
        kind,
        summary.strip()[
            : policy(
                "memory",
                "facade.parameters.parse_segment_evaluation_result_chars_or_items",
                int,
            )
        ],
        _normalize_topics(raw_topics),
        reason.strip()[
            : policy(
                "memory",
                "facade.parameters.parse_segment_evaluation_result_chars_or_items_2",
                int,
            )
        ],
        evidence,
        segment_ids,
    )


def _build_fact_extraction_prompt(
    memory: Memory, source_name: str | None, source_scope: str
) -> str:
    source = source_name or policy(
        "memory", "facade.copy.build_fact_extraction_prompt_text", str
    )
    return policy(
        "memory", "facade.templates.build_fact_extraction_prompt_text", str
    ).format(
        p0=source_scope,
        p1=source,
        p2=format_source_time(memory.created_at),
        p3=memory.kind.value,
        p4=memory.summary,
        p5=memory.content,
    )


def _build_fact_extraction_batch_prompt(
    entries: Sequence[tuple[Memory, str | None]],
) -> str:
    """Build one bounded fact-extraction prompt for several knowledge memories."""
    sections: list[str] = [
        policy(
            "memory",
            "facade.parameters.build_fact_extraction_batch_prompt_sections_text",
            str,
        )
    ]
    for index, (memory, source_name) in enumerate(entries):
        source = source_name or policy(
            "memory", "facade.copy.build_fact_extraction_prompt_text", str
        )
        sections.append(
            policy(
                "memory",
                "facade.templates.build_fact_extraction_batch_prompt_text",
                str,
            ).format(
                p0=index,
                p1=source,
                p2=format_source_time(memory.created_at),
                p3=memory.kind.value,
                p4=memory.summary,
                p5=memory.content,
            )
        )
    return "\n\n".join(sections)


def _merge_fact_candidates(
    fallback: list[FactCandidate], extracted: list[FactCandidate]
) -> list[FactCandidate]:
    result: list[FactCandidate] = []
    seen: set[tuple[str, str, str, float, int]] = set()
    for candidate in [*fallback, *extracted]:
        key = (
            candidate.subject,
            candidate.predicate,
            candidate.object_value,
            candidate.valid_from,
            candidate.polarity,
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(candidate)
        if len(result) >= policy(
            "memory", "facade.parameters.merge_fact_candidates_value_limit", int
        ):
            break
    return result


def _has_negation(text: str) -> bool:
    """新记忆正文是否含否定/转折锚点
    （软信号，非判定：命中则矛盾 prompt 提示重点核对）。纯函数。"""
    return any(w in text for w in _NEGATION_WORDS) or bool(
        _ENGLISH_NEGATION_RE.search(text)
    )


def _semantic_dedup_compatible(new: Memory, old: Memory) -> bool:
    """Reject high-similarity candidates with deterministic factual conflicts."""
    if _source_topic(new) != _source_topic(old):
        return False
    new_text = f"{new.summary}\n{new.content}"
    old_text = f"{old.summary}\n{old.content}"
    if _has_negation(new_text) != _has_negation(old_text):
        return False
    if set(_NUMBER_RE.findall(new_text)) != set(_NUMBER_RE.findall(old_text)):
        return False
    return set(_TIME_ANCHOR_RE.findall(new_text)) == set(
        _TIME_ANCHOR_RE.findall(old_text)
    )


def _content_preview(m: Memory) -> str:
    """候选旧记忆预览：summary + content 前 N 字
    （矛盾判断的判据，而非只给 summary）。"""
    if len(m.content) <= _CONTENT_PREVIEW_CHARS:
        body = m.content
    else:
        body = m.content[:_CONTENT_PREVIEW_CHARS] + "…"
    return f"{m.summary} | {body}"


def _build_contradiction_prompt(memory: Memory, candidates: list[Memory]) -> str:
    """新记忆 + 候选旧记忆（预览）→ 矛盾判断 prompt。纯函数。"""
    lines = [
        policy(
            "memory", "facade.templates.build_contradiction_prompt_text", str
        ).format(p0=format_source_time(memory.created_at)),
        policy(
            "memory", "facade.templates.build_contradiction_prompt_text_3", str
        ).format(p0=memory.content),
        policy("memory", "facade.copy.build_contradiction_prompt_text", str),
    ]
    lines.extend(
        policy(
            "memory", "facade.templates.build_contradiction_prompt_text_2", str
        ).format(p0=m.id, p1=format_source_time(m.created_at), p2=_content_preview(m))
        for m in candidates
    )
    if _has_negation(memory.content):
        lines.append(
            policy("memory", "facade.copy.build_contradiction_prompt_text_2", str)
        )
    return "\n".join(lines)


def _parse_contradiction(raw: str) -> str | None:
    """解析矛盾判断 LLM 的 JSON 产出 → conflicts_with（旧记忆 id 或 None）。

    conflicts_with 类型错（数字/对象）抛 ValueError；缺键视为 None（无矛盾，
    安全默认——漏报优于误报）。
    """
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(
            policy("memory", "facade.templates.parse_contradiction_text", str).format(
                p0=type(data).__name__
            )
        )
    conflicts_with = cast(dict[str, Any], data).get("conflicts_with")
    if conflicts_with is not None and not isinstance(conflicts_with, str):
        raise ValueError(policy("memory", "facade.copy.parse_contradiction_text", str))
    return conflicts_with


def extract_entities(memory: Memory) -> set[str]:
    """Extract coarse entity anchors for write-side memory graph edges."""
    text = "\n".join(
        [
            memory.summary,
            memory.content,
            memory.kind.value,
            *memory.topics,
            *memory.aspect,
        ]
    )
    entities: set[str] = set()
    for pattern in (
        _ENTITY_BOOK_RE,
        _ENTITY_PROPER_RE,
        _ENTITY_ASCII_RE,
        _ENTITY_CJK_RE,
    ):
        for match in pattern.finditer(text):
            raw = match.group(1) if pattern is _ENTITY_BOOK_RE else match.group(0)
            normalized = raw.strip().lower()
            if len(normalized) > 1:
                entities.add(normalized)
    return entities


def _keyword_jaccard(new_tokens: set[str], old_tokens: set[str]) -> float:
    if not new_tokens or not old_tokens:
        return 0.0
    return len(new_tokens & old_tokens) / len(new_tokens | old_tokens)


def _temporal_score(new_created_at: float, old_created_at: float) -> float:
    delta = abs(new_created_at - old_created_at)
    if delta > _TEMPORAL_WINDOW_SECONDS:
        return 0.0
    return 1.0 - delta / _TEMPORAL_WINDOW_SECONDS


def _parse_relation_edges(
    raw: str, allowed_ids: set[str]
) -> list[tuple[str, MemoryEdgeKind, float]]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(
            policy("memory", "facade.templates.parse_relation_edges_text", str).format(
                p0=type(data).__name__
            )
        )
    relations = cast(dict[str, Any], data).get("relations")
    if not isinstance(relations, list):
        return []

    parsed: list[tuple[str, MemoryEdgeKind, float]] = []
    for item in cast(list[object], relations):
        if not isinstance(item, dict):
            continue
        relation = cast(dict[str, Any], item)
        memory_id = relation.get("memory_id")
        if not isinstance(memory_id, str) or memory_id not in allowed_ids:
            continue
        kind_value = relation.get("kind")
        if kind_value == "none":
            continue
        if not isinstance(kind_value, str):
            continue
        try:
            kind = MemoryEdgeKind(kind_value)
        except ValueError:
            continue
        if kind not in _RELATION_EDGE_KINDS:
            continue
        raw_weight = relation.get("weight")
        weight = (
            float(raw_weight)
            if isinstance(raw_weight, int | float)
            else policy(
                "memory", "facade.parameters.parse_relation_edges_weight_factor", float
            )
        )
        parsed.append((memory_id, kind, max(0.0, min(1.0, weight))))
    return parsed


def _memory_relation_prompt(memory: Memory, candidates: list[Memory]) -> str:
    lines = [
        policy("memory", "facade.copy.memory_relation_prompt_text", str),
        policy("memory", "facade.copy.memory_relation_prompt_text_2", str),
        (
            '{"relations":[{"memory_id":"...","kind":"same_topic|'
            "elaborates|contrasts|causes|updates_preference|user_profile_link|"
            'none","weight":0.7}]}'
        ),
        "",
        policy("memory", "facade.templates.memory_relation_prompt_text_3", str).format(
            p0=memory.id
        ),
        policy("memory", "facade.templates.memory_relation_prompt_text", str).format(
            p0=format_source_time(memory.created_at)
        ),
        f"summary={memory.summary}",
        f"kind={memory.kind.value}",
        f"topics={memory.topics}",
        f"content={memory.content}",
        "",
        policy("memory", "facade.copy.memory_relation_prompt_text_3", str),
    ]
    for candidate in candidates:
        lines.extend(
            [
                f"- id={candidate.id}",
                policy(
                    "memory", "facade.templates.memory_relation_prompt_text_2", str
                ).format(p0=format_source_time(candidate.created_at)),
                f"  summary={candidate.summary}",
                f"  kind={candidate.kind.value}",
                f"  topics={candidate.topics}",
                f"  content={candidate.content}",
            ]
        )
    return "\n".join(lines)


def _vector_score(cosine_value: float) -> float:
    return max(0.0, min(1.0, (cosine_value + 1.0) / 2.0))


def _rank_edge_scores(
    scores: dict[str, float],
    by_id: dict[str, Memory],
) -> list[tuple[str, float]]:
    return sorted(
        scores.items(),
        key=lambda item: (-item[1], -by_id[item[0]].created_at, item[0]),
    )


def _edge_key(edge: MemoryEdge) -> tuple[str, str, MemoryEdgeKind]:
    return (edge.from_id, edge.to_id, edge.kind)


def _prune_priority(edge: MemoryEdge) -> tuple[float, float, str, str, str]:
    return (
        edge.weight * _PRUNE_KIND_WEIGHT[edge.kind],
        edge.created_at,
        edge.from_id,
        edge.to_id,
        edge.kind.value,
    )


def _join_list(value: Any) -> str:
    """list[str] → 换行拼接；str → 原样；None/空 → 空串。纯函数。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(str(x) for x in cast(list[object], value))
    return ""


_SUMMARY_MAX_CHARS = policy("memory", "facade._SUMMARY_MAX_CHARS", int)


def _activity_memory_fields(
    activity_type: object, result: object
) -> tuple[str, str, str] | None:
    """活动 result → (content, summary, activity_type)；不支持或空 result → None。

    不调 LLM：直接取活动真实产出，绝不凭空编造。
    """
    if not isinstance(activity_type, str) or not isinstance(result, dict):
        return None
    parsed = cast(dict[str, Any], result)
    if activity_type == "reading":
        content_key, summary_key = "note", "book"
    elif activity_type == "creation":
        content_key, summary_key = "content", "title"
    elif activity_type == "free_exploration":
        content_key, summary_key = "summary", "core_discovery"
    elif activity_type == "browser_survey":
        content_key, summary_key = "summary", "url"
    else:
        return None
    content = _join_list(parsed.get(content_key))
    summary = _join_list(parsed.get(summary_key))
    if not content.strip() or not summary.strip():
        return None
    if len(summary) > _SUMMARY_MAX_CHARS:
        summary = summary[:_SUMMARY_MAX_CHARS] + "…"
    return content, summary, activity_type


def _memory_to_dict(m: Memory) -> dict[str, Any]:
    return {
        "id": m.id,
        "created_at": m.created_at,
        "content": m.content,
        "kind": m.kind.value,
        "topics": m.topics,
        "summary": m.summary,
        "freshness": m.freshness,
        "type": m.type.value,
        "recall_count": m.recall_count,
        "aspect": m.aspect,
        "embedding": m.embedding,
    }


def _memory_to_markdown(m: Memory) -> str:
    return policy("memory", "facade.templates.memory_to_markdown_text", str).format(
        p0=m.summary, p1=m.content, p2=m.kind.value, p3=", ".join(m.topics)
    )


class MemoryFacade:
    """记忆模块门面：对话段与事实管理、记忆入库、检索、生命周期和导出。

    生命周期逻辑（新鲜度衰减、短期→长期升级、容量淘汰）都在这层；
    纯 CRUD 在 MemoryStore、三层检索在 MemoryRetrieval。
    矛盾检测走「embedding 召回门控 + 独立单任务 LLM 调用」，无候选则 0 调用。
    """

    def __init__(
        self,
        store: MemoryStore,
        retrieval: MemoryRetrieval,
        bus: EventBus,
        llm: LlmClient,
        evaluator: Evaluator,
        config: MemoryConfig,
        embed: EmbedFn | None = None,
        fact_store: MemoryFactStore | None = None,
    ) -> None:
        self._store = store
        self._retrieval = retrieval
        self._bus = bus
        self._llm = llm
        self._evaluator = evaluator
        self._config = config
        self._embed = embed  # 与 retrieval 共享同一实例（组合根注入）
        self._fact_store = fact_store
        self._logger = logging.getLogger(__name__)
        self._last_observation: tuple[str, str] | None = None  # 「变化才沉淀」快照
        self._segment_lock = asyncio.Lock()
        self._conversation_retrieval = ConversationRetrieval(store)
        self._conversation_index_lock = asyncio.Lock()
        self._chunk_lock = asyncio.Lock()
        self._chunk_indexes: _ChunkIndexes | None = None
        self._chunk_version: int | None = None
        self.behavior: BehaviorService | None = None

    @asynccontextmanager
    async def _chunk_view(self) -> AsyncGenerator[_ChunkIndexes]:
        """Isolate transaction-local views from the committed resident indexes."""
        if self._store.db.in_transaction:
            # Do not wait for the chunk lock while holding the shared DB lock.
            yield await self._sync_chunk_indexes(transient=True)
            return
        async with self._chunk_lock:
            yield await self._sync_chunk_indexes(transient=False)

    async def _sync_chunk_indexes(self, *, transient: bool) -> _ChunkIndexes:
        """Apply evidence changes, publishing a version only after full success."""
        try:
            indexes = None if transient else self._chunk_indexes
            version, changed, deleted = await self._store.knowledge_chunk_changes(
                None if indexes is None else self._chunk_version,
            )
            if indexes is None:
                projections: dict[int, Projection] = {}
                indexes = (
                    dict[str, ReadingEvidence](),
                    AnnIndex(projection_cache=projections),
                    dict[str, AnnIndex](), dict[str, list[list[str]]](),
                    projections,
                )
            by_id, index, sources, postings, projections = indexes
            for chunk_id in [*deleted, *(chunk.id for chunk in changed)]:
                old = by_id.pop(chunk_id, None)
                if old is None or old.embedding is None:
                    continue
                index.remove(chunk_id)
                source_index = sources[old.source_topic]
                source_index.remove(chunk_id)
                if len(source_index) == 0:
                    del sources[old.source_topic]
                for gram in _text_grams(f"{old.source_name}\n{old.content}"):
                    runs = postings[gram]
                    discard_sorted_run(runs, chunk_id)
                    if not any(runs):
                        del postings[gram]
            for chunk in changed:
                by_id[chunk.id] = chunk
                if chunk.embedding is None:
                    continue
                memory = _chunk_memory(chunk)
                index.add(memory)
                source_index = sources.get(chunk.source_topic)
                if source_index is None:
                    source_index = AnnIndex(projection_cache=projections)
                    sources[chunk.source_topic] = source_index
                source_index.add(memory)
                for gram in _text_grams(f"{chunk.source_name}\n{chunk.content}"):
                    add_sorted_run(postings.setdefault(gram, []), chunk.id)
            if not transient:
                self._chunk_indexes = indexes
                self._chunk_version = version
            return indexes
        except BaseException:
            if not transient:
                self._chunk_indexes = None
                self._chunk_version = None
            raise

    async def append_conversation_turn(
        self, event_id: str, content: str, timestamp: float | None = None
    ) -> None:
        """保存原始对话轮次并宽松地并入当前对话段。"""
        async with self._segment_lock:
            if await self._store.archived_conversation_turn(event_id) is not None:
                return
            latest = await self._store.latest_conversation_segment()
            now = time.time() if timestamp is None else timestamp
            if (
                latest is not None
                and not event_id.endswith(":nyx")
                and not should_continue(latest, content, now)
            ):
                await self._evaluate_conversation_segment(latest)
            await append_turn(
                self._store,
                event_id=event_id,
                content=content,
                timestamp=timestamp,
                embed=self._embed,
                promote_threshold=self._config.promote_threshold,
            )
            await self._maintain_segment_capacity(now)

    async def evaluate_conversation_segment(
        self, segment: ConversationSegment
    ) -> ConversationSegment:
        """在段结束时判定重要度；LLM 失败则保留安全的普通短期默认值。"""
        async with self._segment_lock:
            current = await self._store.get_conversation_segment(segment.id)
            if current is None:
                return segment
            return await self._evaluate_conversation_segment(current)

    async def _evaluate_conversation_segment(
        self, segment: ConversationSegment
    ) -> ConversationSegment:
        if segment.evaluated_at is not None:
            await self._extract_segment_facts(segment)
            return segment
        kind = "conversation"
        corroborating: list[ConversationSegment] = []
        prior = await self._store.list_conversation_segments(
            policy("memory", "facade.evaluation_prior_limit", int)
        )
        prior_text = "\n".join(
            policy(
                "memory", "facade.templates.evaluate_conversation_segment_text_2", str
            ).format(
                p0=item.id,
                p1=format_source_time(item.started_at),
                p2=format_source_time(item.ended_at),
                p3=item.raw_content[
                    : policy("memory", "facade.evaluation_prior_excerpt_chars", int)
                ],
            )
            for item in prior
            if item.id != segment.id
        )
        prompt = policy(
            "memory", "facade.templates.evaluate_conversation_segment_text", str
        ).format(
            p0=segment.id,
            p1=format_source_time(segment.started_at),
            p2=format_source_time(segment.ended_at),
            p3=json.dumps(segment.raw_event_ids, ensure_ascii=False),
            p4=segment.raw_content[
                : policy("memory", "facade.evaluation_segment_chars", int)
            ],
            p5=prior_text[: policy("memory", "facade.evaluation_prior_chars", int)],
        )
        try:
            output = await self._llm.complete(
                [
                    {"role": "system", "content": _SEGMENT_EVALUATION_SYSTEM},
                    {"role": "user", "content": prompt},
                ],
                module="memory",
                output_type="conversation_segment_evaluation",
                correlation_id=segment.id,
                json_mode=True,
            )
            await self._evaluator.evaluate(output)
            (
                importance, long_term, kind, summary, topics, reason, evidence,
                evidence_segment_ids,
            ) = _parse_segment_evaluation(output.content, segment)
            corroborating = [
                item for item in prior
                if item.id != segment.id and item.id in evidence_segment_ids
            ]
            if kind == "user_profile":
                long_term = bool(corroborating and evidence)
            elif kind == "episode":
                long_term = bool(importance == "high" and evidence)
            else:
                long_term = False
            segment.importance = importance
            segment.long_term = long_term or (
                segment.recall_count >= self._config.promote_threshold
            )
            segment.fact_scope = "profile" if kind == "user_profile" else "conversation"
            segment.summary = summary
            if topics:
                segment.topics = topics
            segment.evaluated_at = time.time()
            segment.evaluation_reason = reason
            segment.evidence_event_ids = evidence
        except Exception:
            self._logger.exception(
                policy("memory", "facade.copy.evaluate_conversation_segment_text", str),
                segment.id,
            )
        async with self._store.db.transaction():
            current = await self._store.get_conversation_segment(segment.id)
            if (current is None or current.raw_content != segment.raw_content
                    or current.ended_at != segment.ended_at):
                return current or segment
            # Preserve recall, freshness and archive changes made during the LLM call.
            for name in ("importance", "fact_scope", "summary", "topics",
                         "evaluated_at",
                         "evaluation_reason", "evidence_event_ids"):
                setattr(current, name, getattr(segment, name))
            current.long_term = segment.long_term or (
                current.recall_count >= self._config.promote_threshold
            )
            segment = current
            await self._store.update_conversation_segment(segment)
            if segment.long_term and kind == "user_profile":
                for item in corroborating[
                    : policy(
                        "memory",
                        "facade.parameters.evaluate_conversation_segment_value_chars_or_items",
                        int,
                    )
                ]:
                    await self._store.add_segment_evidence(segment.id, item.id)
        await self._extract_segment_facts(segment)
        return segment

    async def has_annotation_feedback(
        self, reply_event_id: str, comment: str
    ) -> bool:
        """Report only a committed raw feedback receipt, not learning success."""
        return (
            await self._store.find_annotation_feedback(reply_event_id, comment)
        ) is not None

    async def record_annotation_feedback(self, event: Event, consumer_id: str) -> None:
        """Record independently of expression's terminal-reply replay shortcut."""
        annotation = event.content.get("annotation")
        if annotation is None:
            return
        if await self._bus.has_effect(event.id, consumer_id):
            return
        if not isinstance(annotation, dict):
            raise ValueError(
                policy("memory", "facade.copy.record_annotation_feedback_text", str)
            )
        annotation = cast(dict[str, Any], annotation)
        if not all(
            isinstance(annotation.get(key), str) and annotation[key].strip()
            for key in ("reply_event_id", "quote", "comment")
        ):
            raise ValueError(
                policy("memory", "facade.copy.record_annotation_feedback_text", str)
            )
        feedback = internal_event(
            EventType.ANNOTATION_FEEDBACK,
            {**annotation, "user_event_id": event.id}, event.correlation_id,
        )
        created = False
        appended_count = 0
        try:
            async with self._store.db.transaction():
                if not await self._bus.try_mark_effect_in_transaction(
                    event.id, consumer_id
                ):
                    return
                created = await self._store.record_annotation_feedback(feedback)
                if created:
                    persisted_before = self._bus.persisted_count
                    try:
                        await self._bus.append_in_transaction(feedback)
                    finally:
                        appended_count += self._bus.persisted_count - persisted_before
        except BaseException as error:
            try:
                committed = await self._bus.is_durable(feedback.id)
            except Exception:
                raise error
            if not committed:
                self._bus.persisted_count -= appended_count
            raise
        if created:
            await self._bus.announce_committed(feedback)

    async def apply_annotation_feedback(self, event: Event, consumer_id: str) -> None:
        """Mediate user feedback without treating the quoted reply as evidence."""
        if await self._bus.has_effect(event.id, consumer_id):
            return
        candidates: dict[str, list[FactCandidate]] = {"profile": [], "conversation": []}
        correction = False
        correction_topic = "user_correction"
        reply_event: Event | None = None
        try:
            user_event_id = event.content.get("user_event_id")
            reply_event_id = event.content.get("reply_event_id")
            user_event = (await self._bus.get_event(user_event_id)
                          if isinstance(user_event_id, str) else None)
            reply_event = (await self._bus.get_event(reply_event_id)
                           if isinstance(reply_event_id, str) else None)
            output = await self._llm.complete(
                [
                    {
                        "role": "system",
                        "content": _FACT_EXTRACTION_SYSTEM
                        + (
                            policy(
                                "memory",
                                "facade.parameters.apply_annotation_feedback_content_text",
                                str,
                            )
                        ),
                    },
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "quote": event.content["quote"],
                                "quote_at": format_source_time(
                                    reply_event.timestamp if reply_event else None
                                ),
                                "comment": event.content["comment"],
                                "comment_at": format_source_time(
                                    user_event.timestamp if user_event else None
                                ),
                                "feedback_recorded_at": format_source_time(
                                    event.timestamp
                                ),
                            },
                            ensure_ascii=False,
                        ),
                    },
                ],
                module="memory",
                output_type="fact_extraction",
                correlation_id=event.correlation_id,
                json_mode=True,
            )
            try:
                await self._evaluator.evaluate(output)
            except Exception:
                self._logger.exception(
                    policy(
                        "memory", "facade.copy.apply_annotation_feedback_text_4", str
                    ),
                    event.id,
                )
            parsed: Any = json.loads(output.content)
            if not isinstance(parsed, dict):
                raise ValueError(
                    policy("memory", "facade.copy.apply_annotation_feedback_text", str)
                )
            data = cast(dict[str, Any], parsed)
            if (not isinstance(data.get("facts"), list)
                    or type(data.get("is_correction")) is not bool):
                raise ValueError(
                    policy(
                        "memory", "facade.copy.apply_annotation_feedback_text_2", str
                    )
                )
            correction = cast(bool, data["is_correction"])
            raw_topic = data.get("correction_topic")
            if isinstance(raw_topic, str) and raw_topic.strip():
                correction_topic = raw_topic.strip()
            comment = cast(str, event.content["comment"])
            if comment.startswith("【") and "】" in comment:
                explicit_topic = comment[1 : comment.index("】")].strip()
                if explicit_topic:
                    correction_topic = explicit_topic
            raw_items = [
                cast(dict[str, Any], item)
                for item in cast(list[Any], data["facts"])[
                    : policy(
                        "memory",
                        "facade.parameters.apply_annotation_feedback_raw_items_chars_or_items",
                        int,
                    )
                ]
                if isinstance(item, dict)
            ]
            for scope in candidates:
                raw = [
                    item
                    for item in raw_items
                    if item.get("scope") == scope
                    and item.get("asserted") is True
                    and item.get("subject")
                    == policy(
                        "memory", "facade.copy.apply_annotation_feedback_text_5", str
                    )
                    and (
                        scope == "profile"
                        or item.get("predicate")
                        == policy(
                            "memory",
                            "facade.copy.apply_annotation_feedback_text_6",
                            str,
                        )
                    )
                ]
                candidates[scope] = [
                    item
                    for item in parse_fact_extraction(
                        json.dumps({"facts": raw}, ensure_ascii=False),
                        valid_from=event.timestamp,
                        source_scope="quoted",
                    ).facts
                    if item.subject
                    == policy(
                        "memory", "facade.copy.apply_annotation_feedback_text_5", str
                    )
                    and (
                        scope == "profile"
                        or item.predicate
                        == policy(
                            "memory",
                            "facade.copy.apply_annotation_feedback_text_6",
                            str,
                        )
                    )
                ]
        except Exception:
            self._logger.exception(
                policy("memory", "facade.copy.apply_annotation_feedback_text_3", str),
                event.id,
            )
            candidates = {"profile": [], "conversation": []}
            correction = False

        behavior_event: Event | None = None
        skill_context = None
        if correction and self.behavior and reply_event:
            skill_context = await self.behavior.skills.execution_context(
                reply_event.correlation_id
            )
        persisted_before = self._bus.persisted_count
        try:
            async with self._store.db.transaction():
                if not await self._bus.try_mark_effect_in_transaction(
                    event.id, consumer_id
                ):
                    return
                if self._fact_store is not None:
                    for scope, facts in candidates.items():
                        await self._fact_store.apply(facts, None, scope)
                if correction and self.behavior and skill_context:
                    topic = (
                        f"user_correction:{skill_context['skill_snapshot_raw']['name']}:"
                        f"{correction_topic}"
                    )
                    count = await self._store.bump_lesson_signal(
                        topic, "user_correction"
                    )
                    if count >= _LESSON_PROMOTE_THRESHOLD:
                        cid = (reply_event.correlation_id
                               if reply_event else event.correlation_id)
                        behavior_event = await self.behavior.submit(
                            f"correction:{event.id}",
                            skill_context["skill_snapshot_raw"]["name"],
                            {**skill_context, "trigger_type": "user_correction",
                             "assistant_output_raw": (
                                 reply_event.content.get("content", "")
                                 if reply_event else event.content["quote"]
                             ),
                             "user_feedback_raw": event.content["comment"],
                             "quoted_reply_raw": event.content["quote"],
                             "signal_ids": [event.id],
                             "occurred_at": event.timestamp,
                             "evidence_ids": ["feedback", "reply", "skill"]},
                            cid, in_transaction=True,
                        )
                        await self._store.clear_lesson_signal(topic)
        except BaseException:
            if not await self._bus.has_effect(event.id, consumer_id):
                self._bus.persisted_count = persisted_before
            raise
        if behavior_event is not None:
            await self._bus.announce_committed(behavior_event)

    async def record_failure_signal(
        self,
        kind: str,
        topic: str,
        summary: str,
        correlation_id: str | None = None,
        *,
        evidence: list[dict[str, str]] | None = None,
    ) -> None:
        """Submit failures to behavior reflection; learning remains best effort."""
        if self.behavior is None:
            self._logger.warning(
                policy("memory", "facade.copy.record_failure_signal_text", str),
                kind,
                topic,
            )
            return
        correlation_id = correlation_id or str(uuid4())
        try:
            if kind == "user_correction":
                count = await self._store.bump_lesson_signal(topic, kind)
                if count < _LESSON_PROMOTE_THRESHOLD:
                    return
            await self.behavior.record_signal(
                kind, topic, summary, correlation_id, evidence
            )
            if kind == "user_correction":
                await self._store.clear_lesson_signal(topic)
        except Exception:
            self._logger.exception(
                policy("memory", "facade.copy.record_failure_signal_text_2", str),
                kind,
                topic,
            )


    async def prepare_reflection_record(self, content: str, summary: str) -> Memory:
        """准备完整反思记录；向量计算发生在状态提交事务外。"""
        memory = _new_memory(
            content,
            MemoryKind.REFLECTION,
            summary,
            MemoryType.LONG_TERM,
            policy("memory", "facade.copy.prepare_reflection_record_words", list[str]),
        )
        if self._embed is not None:
            memory.embedding = await self._embed(summary)
        return memory

    async def prepare_behavior_experience(
        self, reflection_id: str, content: str, summary: str,
    ) -> Memory:
        memory = _new_memory(
            content,
            MemoryKind.LESSON,
            summary,
            MemoryType.LONG_TERM,
            policy(
                "memory", "facade.copy.prepare_behavior_experience_words", list[str]
            ),
        )
        memory.id = f"experience:{reflection_id}"
        if self._embed is not None:
            memory.embedding = await self._embed(summary)
        return memory

    async def commit_behavior_experience(
        self, memory: Memory, correlation_id: str,
    ) -> None:
        if not self._store.db.in_transaction:
            raise RuntimeError(
                policy("memory", "facade.copy.commit_behavior_experience_text", str)
            )
        event = internal_event(
            EventType.MEMORY_CREATED, {"memory_id": memory.id}, correlation_id
        )
        await self._commit_memory(memory, [], event, time.time(), [], "behavior")

    async def commit_reflection_record(
        self, memory: Memory, correlation_id: str
    ) -> None:
        """与慢变量共用事务，不作语义合并，不从自省推导外部事实。"""
        if not self._store.db.in_transaction:
            raise RuntimeError(
                policy("memory", "facade.copy.commit_reflection_record_text", str)
            )
        event = internal_event(
            EventType.MEMORY_CREATED, {"memory_id": memory.id}, correlation_id
        )
        await self._commit_memory(memory, [], event, time.time(), [], "reflection")

    async def _extract_segment_facts(self, segment: ConversationSegment) -> None:
        if (
            self._fact_store is None or segment.evaluated_at is None
            or segment.facts_extracted_at is not None
        ):
            return
        candidates: list[FactCandidate] = []
        try:
            if (
                policy("memory", "facade.copy.extract_segment_facts_text", str)
                in segment.raw_content
            ):
                output = await self._llm.complete(
                    [
                        {"role": "system", "content": _FACT_EXTRACTION_SYSTEM},
                        {
                            "role": "user",
                            "content": (
                                policy(
                                    "memory",
                                    "facade.templates.extract_segment_facts_text",
                                    str,
                                ).format(
                                    p0=format_source_time(segment.started_at),
                                    p1=format_source_time(segment.ended_at),
                                    p2=segment.raw_content[
                                        : policy(
                                            "memory",
                                            "facade.evaluation_segment_chars",
                                            int,
                                        )
                                    ],
                                )
                            ),
                        },
                    ],
                    module="memory",
                    output_type="fact_extraction",
                    correlation_id=segment.id,
                    json_mode=True,
                )
                await self._evaluator.evaluate(output)
                fact_output: object = json.loads(output.content)
                if not isinstance(fact_output, dict) or not isinstance(
                    cast(dict[str, object], fact_output).get("facts"), list
                ):
                    raise ValueError(
                        policy(
                            "memory", "facade.copy.extract_segment_facts_text_3", str
                        )
                    )
                parsed = parse_fact_extraction(
                    output.content,
                    valid_from=segment.ended_at,
                    source_scope="conversation",
                )
                candidates = parsed.facts
            async with self._store.db.transaction():
                current = await self._store.get_conversation_segment(segment.id)
                if (current is None or current.raw_content != segment.raw_content
                        or current.ended_at != segment.ended_at):
                    return
                await self._fact_store.close_segment_facts(
                    segment.id, segment.ended_at
                )
                profile = [
                    item
                    for item in candidates
                    if segment.fact_scope == "profile"
                    and item.subject
                    == policy(
                        "memory", "facade.copy.apply_annotation_feedback_text_5", str
                    )
                ]
                conversation = [item for item in candidates if item not in profile]
                await self._fact_store.apply(
                    profile, None, "profile", source_segment_id=segment.id
                )
                await self._fact_store.apply(
                    conversation, None, "conversation", source_segment_id=segment.id
                )
                current.facts_extracted_at = time.time()
                await self._store.update_conversation_segment(current)
        except Exception:
            self._logger.exception(
                policy("memory", "facade.copy.extract_segment_facts_text_2", str),
                segment.id,
            )

    async def _maintain_segment_capacity(self, now: float) -> None:
        await self._store.settle_segment_freshness(
            now, self._config.freshness_decay
        )
        await self._store.evict_short_segments(self._config.short_term_capacity)

    async def maintain_conversation_segments(self, now: float | None = None) -> None:
        """独立计时器入口：空闲段判定、事实补写及短期衰减淘汰。"""
        current = time.time() if now is None else now
        await self.maintain_conversation_indexes()
        async with self._segment_lock:
            pending = await self._store.list_pending_conversation_segments(
                current - policy("memory", "segments._MAX_GAP_SECONDS", int),
                include_facts=self._fact_store is not None,
            )
            for segment in pending:
                await self._evaluate_conversation_segment(segment)
            await self._maintain_segment_capacity(current)

    async def maintain_conversation_indexes(
        self,
        *,
        max_chunks: int = policy(
            "memory", "facade.parameters.maintain_conversation_indexes_max_chunks", int
        ),
    ) -> None:
        """Bounded/restartable work, independent of live append's segment lock."""
        async with self._conversation_index_lock:
            await maintain_indexes(self._store, self._embed, max_chunks=max_chunks)
            await self._store.maintain_conversation_index_logs()

    async def conversation_rag_status(self) -> dict[str, object]:
        return await self._store.conversation_index_status(index_version(self._embed))

    async def rebuild_conversation_indexes(self) -> None:
        await self._store.rebuild_conversation_indexes()

    async def conversation_retrieval_traces(
        self,
        limit: int = policy(
            "memory", "facade.parameters.conversation_retrieval_traces_limit", int
        ),
    ) -> list[dict[str, object]]:
        return await self._store.conversation_traces(limit)

    async def delete_conversation_segment(self, segment_id: str) -> bool:
        async with self._segment_lock:
            return await self._store.delete_conversation_segment(segment_id)

    async def revise_conversation_segment(
        self, segment_id: str, raw_content: str, expected_hash: str,
    ) -> ConversationSegment | None:
        async with self._segment_lock:
            return await self._store.revise_conversation_segment(
                segment_id, raw_content, expected_hash,
            )

    async def finalize_conversation_segment(self) -> None:
        """在关闭或长时间空闲时评估当前未结段。"""
        async with self._segment_lock:
            latest = await self._store.latest_conversation_segment()
            if latest is not None:
                await self._evaluate_conversation_segment(latest)

    async def search_conversation_segments(
        self,
        query: str,
        limit: int = policy(
            "memory", "facade.parameters.search_conversation_segments_limit", int
        ),
        *,
        include_archived: bool = False,
        max_excerpt_chars: int = policy(
            "memory",
            "facade.parameters.search_conversation_segments_max_excerpt_chars",
            int,
        ),
    ) -> list[ConversationSegment]:
        return await search_segments(
            self._store, query, limit, self._embed,
            include_archived=include_archived, retrieval=self._conversation_retrieval,
            max_excerpt_chars=max_excerpt_chars,
        )

    async def record_conversation_segment_recall(
        self, segment_id: str, user_event_id: str,
    ) -> None:
        """Only a segment actually rendered in the final reply prompt counts."""
        if not user_event_id:
            raise ValueError(
                policy(
                    "memory", "facade.copy.record_conversation_segment_recall_text", str
                )
            )
        async with self._segment_lock:
            await self._store.record_segment_recall(
                segment_id, user_event_id, self._config.promote_threshold
            )

    async def record_conversation_trace_injection(
        self, trace_id: str, segment_id: str, user_event_id: str,
    ) -> None:
        """Record prompt injection independently from idempotent recall counts."""
        await self._store.mark_conversation_trace_injected(
            trace_id, segment_id, user_event_id,
        )

    async def digest_source_block(
        self,
        text: str,
        source_name: str,
        correlation_id: str,
        *,
        author: str = "",
        source_owner: str = "external",
        profile: dict[str, object] | None = None,
        source_chunk_id: str | None = None,
    ) -> tuple[dict[str, object], list[dict[str, str]]]:
        """Update a rolling source profile and extract attributed knowledge."""
        ingested_at: float | None = None
        if source_chunk_id is not None:
            chunks = await self._store.list_knowledge_chunks(ids=[source_chunk_id])
            if not chunks:
                raise ValueError(
                    policy("memory", "facade.copy.digest_source_block_text_2", str)
                )
            text, source_name = chunks[0].content, chunks[0].source_name
            ingested_at = chunks[0].created_at
        if len(text) > _SOURCE_DIGEST_MAX_CHARS:
            raise ValueError(
                policy("memory", "facade.copy.digest_source_block_text", str)
            )
        previous = profile or {
            "summary": "",
            "themes": [],
            "content_category": "unknown",
        }
        user = json.dumps(
            {
                "source": {
                    "name": source_name,
                    "author": author,
                    "owner": source_owner,
                },
                "source_times": {
                    "published_at": policy(
                        "memory", "facade.copy.digest_source_block_text_3", str
                    ),
                    "ingested_at": format_source_time(ingested_at),
                    "previous_profile_at": policy(
                        "memory", "facade.copy.digest_source_block_text_3", str
                    ),
                },
                "previous_profile": previous,
                "source_text": text,
            },
            ensure_ascii=False,
        )
        output = await self._llm.complete(
            [
                {"role": "system", "content": _SOURCE_DIGEST_SYSTEM},
                {"role": "user", "content": user},
            ],
            module="memory",
            output_type="source_digest",
            correlation_id=correlation_id,
            json_mode=True,
        )
        await self._evaluator.evaluate(output)
        parsed_profile, points = _parse_source_digest(
            output.content, source_name, author
        )
        if source_owner == "user":
            attribution = policy(
                "memory", "facade.templates.user_work_knowledge_text", str
            ).format(p0=source_name)
            for point in points:
                point["content"] = f"{attribution}\n{point['content']}"
        return parsed_profile, points

    async def remember_activity(
        self, event: Event, consumer_id: str | None = None
    ) -> None:
        """活动记忆：把 activity_end.result 落成一条短期记忆。

        只写读书/创作/探索/网页问卷四类有产出的活动；rest/idle_reflection（result 空或
        类型不匹配）跳过。observe_user 走「画像沉淀」分支（见 _sediment_observation）。
        复用通用入库管线：embed → 建边 → 门控矛盾检测 → 淘汰。
        """
        if consumer_id is not None:
            observation_snapshot = self._last_observation
            try:
                if await self._bus.has_effect(event.id, consumer_id):
                    return
                prepared = await self._prepare_activity_memory(event)
                prepared_facts: list[FactCandidate] | None = None
                if prepared is not None:
                    existing = await self._store.find_by_content(
                        prepared.content, prepared.kind
                    )
                    if existing is None:
                        prepared_facts = await self._prepare_fact_candidates(
                            prepared,
                            event.correlation_id,
                            source_scope=(
                                "user_observation"
                                if prepared.kind is MemoryKind.USER_PROFILE
                                else "activity"
                            ),
                        )
                async with self._store.db.transaction():
                    applied = await self._bus.try_mark_effect_in_transaction(
                        event.id, consumer_id
                    )
                    if not applied:
                        self._last_observation = observation_snapshot
                        return
                    result = await self._remember_activity(
                        event,
                        in_transaction=True,
                        defer_best_effort=True,
                        prepared_memory=prepared,
                        prepared_facts=prepared_facts,
                    )
            except BaseException:
                self._last_observation = observation_snapshot
                raise
            if result is not None and result.created:
                if result.created_event is not None:
                    try:
                        await self._bus.announce_committed(result.created_event)
                    except Exception:
                        self._logger.exception(
                            policy("memory", "facade.copy.remember_activity_text", str),
                            event.correlation_id,
                        )
                await self._run_best_effort_tail(
                    result.memory, result.candidates, event.correlation_id
                )
            return
        await self._remember_activity(event, in_transaction=False)

    async def _prepare_activity_memory(self, event: Event) -> Memory | None:
        if event.content.get("type") == "observe_user":
            result = event.content.get("result")
            if not isinstance(result, dict):
                return None
            parsed = cast(dict[str, Any], result)
            presence = parsed.get("presence")
            if not isinstance(presence, str) or not presence:
                return None
            window_title = parsed.get("window_title")
            if not isinstance(window_title, str):
                window_title = ""
            snapshot = (presence, window_title)
            if snapshot == self._last_observation:
                return None
            self._last_observation = snapshot
            content = policy(
                "memory", "facade.templates.prepare_activity_memory_text", str
            ).format(p0=presence)
            if window_title:
                content += policy(
                    "memory", "facade.templates.prepare_activity_memory_text_2", str
                ).format(p0=window_title)
            summary = str(
                parsed.get("summary")
                or policy(
                    "memory", "facade.templates.prepare_activity_memory_text_3", str
                ).format(p0=presence)
            )
            memory = _new_memory(
                content,
                MemoryKind.USER_PROFILE,
                summary,
                MemoryType.LONG_TERM,
                aspect=["presence", "window_title"],
            )
        else:
            mapped = _activity_memory_fields(
                event.content.get("type"), event.content.get("result")
            )
            if mapped is None:
                return None
            content, summary, activity_type = mapped
            memory = _new_memory(
                content,
                MemoryKind.ACTIVITY,
                summary,
                MemoryType.SHORT_TERM,
                [activity_type],
            )
        if self._embed is not None:
            try:
                memory.embedding = await self._embed(memory.content)
            except Exception:
                self._logger.exception(
                    policy("memory", "facade.copy.prepare_activity_memory_text", str),
                    memory.id,
                )
        return memory


    async def _remember_activity(
        self,
        event: Event,
        *,
        in_transaction: bool,
        defer_best_effort: bool = False,
        prepared_memory: Memory | None = None,
        prepared_facts: list[FactCandidate] | None = None,
    ) -> _PersistResult | None:
        if prepared_memory is not None:
            return await self._persist_memory(
                prepared_memory,
                event.correlation_id,
                in_transaction=in_transaction,
                defer_best_effort=defer_best_effort,
                embedding_prepared=True,
                fact_candidates=prepared_facts,
                source_scope="activity",
            )
        if event.content.get("type") == "observe_user":
            return await self._sediment_observation(
                event,
                in_transaction=in_transaction,
                defer_best_effort=defer_best_effort,
            )
        mapped = _activity_memory_fields(
            event.content.get("type"), event.content.get("result")
        )
        if mapped is None:
            return
        content, summary, _activity_type = mapped
        memory = _new_memory(
            content,
            MemoryKind.ACTIVITY,
            summary,
            MemoryType.SHORT_TERM,
            [_activity_type],
        )
        return await self._persist_memory(
            memory,
            event.correlation_id,
            in_transaction=in_transaction,
            defer_best_effort=defer_best_effort,
            source_scope="activity",
        )

    async def _sediment_observation(
        self,
        event: Event,
        *,
        in_transaction: bool = False,
        defer_best_effort: bool = False,
    ) -> _PersistResult | None:
        """观察活动 → 用户画像沉淀：「presence/window_title 相对上次变化」才写。

        观察 result 非空 presence 视为有效观察（旧 shape 或缺 presence 跳过）；
        同快照重复上报不沉淀（防膨胀）。产出一条 user_profile 长期记忆。
        """
        result = event.content.get("result")
        if not isinstance(result, dict):
            return None
        parsed = cast(dict[str, Any], result)
        presence = parsed.get("presence")
        if not isinstance(presence, str) or not presence:
            return None
        window_title = parsed.get("window_title")
        if not isinstance(window_title, str):
            window_title = ""
        snapshot = (presence, window_title)
        if snapshot == self._last_observation:
            return None
        self._last_observation = snapshot
        content = policy(
            "memory", "facade.templates.sediment_observation_text", str
        ).format(p0=presence)
        if window_title:
            content += policy(
                "memory", "facade.templates.sediment_observation_text_2", str
            ).format(p0=window_title)
        summary = str(
            parsed.get("summary")
            or policy(
                "memory", "facade.templates.sediment_observation_text_3", str
            ).format(p0=presence)
        )
        return await self._remember_user_profile(
            content,
            summary,
            ["presence", "window_title"],
            event.correlation_id,
            in_transaction=in_transaction,
            defer_best_effort=defer_best_effort,
            source_scope="user_observation",
        )

    async def remember_user_profile(
        self,
        content: str,
        summary: str,
        aspects: list[str],
        correlation_id: str,
    ) -> None:
        """用户画像记忆：把观察到的用户状态落成一条长期 user_profile 记忆。

        content/summary/aspects 由调用方确定性拼好，贴「禁编造」；
        复用同一入库尾段（embed → 建边 → 门控矛盾检测 → 淘汰）。type=LONG_TERM
        使其豁免短期淘汰（_decay_and_evict 只淘汰短期），画像不随时间冲掉。
        """
        await self._remember_user_profile(
            content, summary, aspects, correlation_id, in_transaction=False
        )

    async def _remember_user_profile(
        self,
        content: str,
        summary: str,
        aspects: list[str],
        correlation_id: str,
        *,
        in_transaction: bool,
        defer_best_effort: bool = False,
        source_scope: str = "user_observation",
    ) -> _PersistResult:
        memory = _new_memory(
            content,
            MemoryKind.USER_PROFILE,
            summary,
            MemoryType.LONG_TERM,
            aspect=aspects,
        )
        return await self._persist_memory(
            memory,
            correlation_id,
            in_transaction=in_transaction,
            defer_best_effort=defer_best_effort,
            source_scope=source_scope,
        )

    async def remember_knowledge(
        self,
        items: list[dict[str, str]],
        correlation_id: str,
        source_name: str | None = None,
        *,
        source_chunk_id: str | None = None,
        created_counts: dict[str, int] | None = None,
    ) -> dict[str, int]:
        """读书提取的客观知识点入长期记忆（kind=knowledge，正文确定性拼好）。

        items 每项 {topic, content}；content 空则跳过。复用 _persist_memory
        入库尾段（embed → 建边 → 门控矛盾检测 → 淘汰）。type=LONG_TERM 使其
        豁免短期淘汰，知识点不随时间冲掉，供创作时检索参考（list_memories）。
        created_counts 可累计已提交项，供调用方在中途失败时仍准确汇报新增数。
        """
        entries: list[tuple[Memory, str | None]] = []
        for item in items:
            content = (item.get("content") or "").strip()
            topic = (item.get("topic") or "").strip()
            if not content:
                continue
            memory = _new_memory(
                content,
                MemoryKind.KNOWLEDGE,
                topic or content[:_SUMMARY_MAX_CHARS],
                MemoryType.LONG_TERM,
                [
                    value
                    for value in (item.get("source_topic"), topic)
                    if value
                ],
            )
            entries.append(
                (
                    memory,
                    item.get("source_name") or source_name or topic or None,
                )
            )

        if not entries:
            return {"created_memories": 0, "created_facts": 0}
        counts = {"created_memories": 0, "created_facts": 0}
        batch_facts: list[list[FactCandidate]] | None = None
        if self._fact_store is not None and len(entries) > 1:
            batch_facts = await self._prepare_fact_candidates_batch(
                entries, correlation_id
            )
        for index, (memory, memory_source_name) in enumerate(entries):
            result = await self._persist_memory(
                memory,
                correlation_id,
                fact_candidates=(
                    batch_facts[index] if batch_facts is not None else None
                ),
                source_name=memory_source_name,
                source_scope="knowledge",
                source_chunk_id=source_chunk_id,
            )
            for key, count in (
                ("created_memories", int(result.created)),
                ("created_facts", result.created_facts),
            ):
                counts[key] += count
                if created_counts is not None:
                    created_counts[key] = created_counts.get(key, 0) + count
        return counts

    async def remember_research_knowledge(
        self, receipt_id: str, items: list[dict[str, str]],
        correlation_id: str, source_chunk_id: str | None,
    ) -> dict[str, int]:
        """Prepare outside the transaction; commit facts and receipt together."""
        async with self._store.db.lock:
            cursor = await self._store.db.conn.execute(
                "SELECT result FROM research_knowledge_receipt WHERE id=?",
                (receipt_id,),
            )
            prior = await cursor.fetchone()
        if prior is not None:
            return cast(dict[str, int], json.loads(prior["result"]))
        entries: list[tuple[Memory, list[FactCandidate]]] = []
        for item in items:
            content = item.get("content", "").strip()
            if not content:
                continue
            topic = item.get("topic", "")
            memory = _new_memory(
                content, MemoryKind.KNOWLEDGE,
                topic or content[:_SUMMARY_MAX_CHARS], MemoryType.LONG_TERM,
                [value for value in (item.get("source_topic"), topic) if value],
            )
            if self._embed is not None:
                memory.embedding = await self._embed(content)
            facts = await self._prepare_fact_candidates(
                memory, correlation_id, source_name=item.get("source_name"),
                source_scope="knowledge",
            ) if self._fact_store is not None else []
            entries.append((memory, facts))
        counts = {"created_memories": 0, "created_facts": 0}
        events: list[Event] = []
        async with self._store.db.transaction():
            cursor = await self._store.db.conn.execute(
                "SELECT result FROM research_knowledge_receipt WHERE id=?",
                (receipt_id,),
            )
            prior = await cursor.fetchone()
            if prior is not None:
                return cast(dict[str, int], json.loads(prior["result"]))
            for memory, facts in entries:
                event = internal_event(
                    EventType.MEMORY_CREATED, {"memory_id": memory.id},
                    correlation_id,
                )
                result = await self._commit_memory(
                    memory, [], event, time.time(), facts, "knowledge",
                    source_chunk_id,
                )
                counts["created_memories"] += int(result.created)
                counts["created_facts"] += result.created_facts
                if result.created_event is not None:
                    events.append(result.created_event)
            await self._store.db.conn.execute(
                "INSERT INTO research_knowledge_receipt(id,result) VALUES (?,?)",
                (receipt_id, json.dumps(counts)),
            )
        for event in events:
            await self._bus.announce_committed(event)
        return counts

    async def remember_reading(
        self,
        content: str,
        summary: str,
        correlation_id: str,
        source_name: str | None = None,
        *,
        source_topic: str | None = None,
        in_transaction: bool = False,
    ) -> Memory:
        """读书记忆：章末/整本整合产物落成一条长期 reading 记忆。

        content/summary 由阅读整合流程拼好，这里只入库；
        复用同一入库尾段（embed → 建边 → 门控矛盾检测 → 淘汰）。
        type=LONG_TERM 使其豁免短期淘汰，读书记忆不随时间冲掉。
        """
        memory = _new_memory(
            content,
            MemoryKind.READING,
            summary,
            MemoryType.LONG_TERM,
            [source_topic] if source_topic else [],
        )
        result = await self._persist_memory(
            memory,
            correlation_id,
            source_name=source_name or summary,
            source_scope="reading",
            in_transaction=in_transaction,
            defer_best_effort=in_transaction,
        )
        return result.memory

    async def _persist_memory(
        self,
        memory: Memory,
        correlation_id: str,
        *,
        in_transaction: bool = False,
        defer_best_effort: bool = False,
        embedding_prepared: bool = False,
        fact_candidates: list[FactCandidate] | None = None,
        source_name: str | None = None,
        source_scope: str = "conversation",
        source_chunk_id: str | None = None,
    ) -> _PersistResult:
        """已构建 Memory 的共用入库尾段，带两层去重：

        1) 精确去重：content 完全相同（哈希命中）→ 合并强化旧记忆，不新建；
        2) 语义去重：embedding 余弦 top-1 ≥ 阈值 → 合并强化最相似旧记忆，不新建。

        命中返回已存在的持久化记忆，否则补 embed 后把 memory、事实候选和
        MEMORY_CREATED 放进核心事务，再逐项执行建边、矛盾检测、衰减/淘汰等
        best-effort 尾段。活动/画像/知识记忆复用。"""
        now = time.time()
        existing = await self._store.find_by_content(
            memory.content, memory.kind, _source_topic(memory)
        )
        if existing is not None:
            await self._store.strengthen(existing.id, now)
            return _PersistResult(await self._persisted_or(existing), [], False)
        if (
            self._embed is not None
            and memory.embedding is None
            and not embedding_prepared
        ):
            try:
                memory.embedding = await self._embed(memory.content)
            except Exception:
                self._logger.exception(
                    policy("memory", "facade.copy.prepare_activity_memory_text", str),
                    memory.id,
                )
        candidates: list[PersistSemanticHit] = []
        if memory.embedding is not None:
            memories = await self._store.list_memories()
            index = AnnIndex.build(memories)
            by_id = {candidate.id: candidate for candidate in memories}
            source_topic = _source_topic(memory)
            same_kind_ids = {
                candidate.id
                for candidate in memories
                if candidate.kind is memory.kind
                and memory.kind not in {MemoryKind.LESSON, MemoryKind.REFLECTION}
                and _source_topic(candidate) == source_topic
                and (
                    memory.kind is not MemoryKind.LESSON
                    or candidate.summary == memory.summary
                )
            }
            dedup_candidates = self._persist_semantic_candidates(
                memory.embedding,
                index,
                by_id,
                allowed_ids=same_kind_ids,
            )
            if dedup_candidates:
                threshold = (
                    _EPISODE_DEDUP_SIM_THRESHOLD
                    if memory.kind is MemoryKind.EPISODE
                    else _DEDUP_SIM_THRESHOLD
                )
                candidate = dedup_candidates[0]
                close_enough = (
                    memory.kind is not MemoryKind.EPISODE
                    or abs(memory.created_at - candidate.memory.created_at)
                    <= _EPISODE_DEDUP_WINDOW_SECONDS
                )
                if (
                    candidate.cosine >= threshold
                    and close_enough
                    and _semantic_dedup_compatible(memory, candidate.memory)
                ):
                    await self._store.strengthen(candidate.memory.id, now)
                    return _PersistResult(
                        await self._persisted_or(candidate.memory),
                        dedup_candidates,
                        False,
                    )
            candidates = self._persist_semantic_candidates(
                memory.embedding, index, by_id
            )
        if (
            fact_candidates is None
            and self._fact_store is not None
            and not in_transaction
        ):
            fact_candidates = await self._prepare_fact_candidates(
                memory,
                correlation_id,
                source_name=source_name,
                source_scope=source_scope,
            )
        event = internal_event(
            EventType.MEMORY_CREATED, {"memory_id": memory.id}, correlation_id
        )
        if in_transaction:
            result = await self._commit_memory(
                memory,
                candidates,
                event,
                now,
                fact_candidates,
                source_scope,
                source_chunk_id,
            )
        else:
            appended_count = 0
            try:
                async with self._store.db.transaction():
                    persisted_before = self._bus.persisted_count
                    try:
                        result = await self._commit_memory(
                            memory,
                            candidates,
                            event,
                            now,
                            fact_candidates,
                            source_scope,
                            source_chunk_id,
                        )
                    finally:
                        appended_count = self._bus.persisted_count - persisted_before
            except BaseException as error:
                try:
                    committed = await self._bus.is_durable(event.id)
                except Exception:
                    raise error
                if not committed:
                    self._bus.persisted_count -= appended_count
                raise
            if result.created_event is not None:
                try:
                    await self._bus.announce_committed(result.created_event)
                except Exception:
                    self._logger.exception(
                        policy("memory", "facade.copy.persist_memory_text", str),
                        result.memory.id,
                    )
        if result.created and not defer_best_effort:
            await self._run_best_effort_tail(
                result.memory, result.candidates, correlation_id
            )
        return result

    async def _commit_memory(
        self,
        memory: Memory,
        candidates: list[PersistSemanticHit],
        event: Event,
        now: float,
        fact_candidates: list[FactCandidate] | None,
        source_scope: str,
        source_chunk_id: str | None = None,
    ) -> _PersistResult:
        """Commit one memory and its creation event in the caller's transaction."""
        existing = await self._store.find_by_content(
            memory.content, memory.kind, _source_topic(memory)
        )
        if existing is not None:
            await self._store.strengthen(existing.id, now)
            return _PersistResult(await self._persisted_or(existing), [], False)
        await self._store.add(memory)
        created_facts = 0
        if self._fact_store is not None:
            try:
                created_facts = await self._fact_store.apply(
                    fact_candidates
                    if fact_candidates is not None
                    else extract_fact_candidates(memory, source_scope=source_scope),
                    memory.id,
                    "profile" if source_scope == "user_observation" else (
                        "knowledge"
                        if source_scope in {"knowledge", "reading", "activity"}
                        else "conversation"
                    ),
                    source_chunk_id=source_chunk_id,
                )
            except Exception:
                self._logger.exception(
                    policy("memory", "facade.copy.commit_memory_text", str), memory.id
                )
        await self._bus.append_in_transaction(event)
        return _PersistResult(memory, candidates, True, event, created_facts)

    async def _prepare_fact_candidates(
        self,
        memory: Memory | None,
        correlation_id: str,
        *,
        source_name: str | None = None,
        source_scope: str = "conversation",
    ) -> list[FactCandidate]:
        """Best-effort extraction outside durable memory transactions."""
        if memory is None or self._fact_store is None:
            return []
        if source_scope == "user_observation":
            return []
        fallback = extract_fact_candidates(memory, source_scope=source_scope)
        try:
            output = await self._llm.complete(
                [
                    {"role": "system", "content": _FACT_EXTRACTION_SYSTEM},
                    {
                        "role": "user",
                        "content": _build_fact_extraction_prompt(
                            memory, source_name, source_scope
                        ),
                    },
                ],
                module="memory",
                output_type="fact_extraction",
                correlation_id=correlation_id,
                json_mode=True,
            )
            await self._evaluator.evaluate(output)
            parsed = parse_fact_extraction(
                output.content,
                valid_from=memory.created_at,
                source_scope=source_scope,
            )
            extracted = [
                candidate
                for candidate in parsed.facts
                if not (
                    source_scope in {"knowledge", "reading", "activity"}
                    and candidate.subject
                    in policy(
                        "memory",
                        "facade.copy.prepare_fact_candidates_batch_words",
                        set[str],
                    )
                )
                and not (
                    source_scope == "conversation"
                    and candidate.subject
                    == policy(
                        "memory", "facade.copy.apply_annotation_feedback_text_5", str
                    )
                    and policy(
                        "memory", "facade.copy.apply_annotation_feedback_text_5", str
                    )
                    not in f"{memory.summary}\n{memory.content}"
                )
            ]
            return _merge_fact_candidates(fallback, extracted)
        except Exception:
            self._logger.exception(
                policy("memory", "facade.copy.prepare_fact_candidates_text", str),
                memory.id,
                correlation_id,
            )
            return fallback

    async def _prepare_fact_candidates_batch(
        self,
        entries: Sequence[tuple[Memory, str | None]],
        correlation_id: str,
    ) -> list[list[FactCandidate]]:
        """Extract facts for several knowledge memories with one LLM call."""
        fallbacks = [
            extract_fact_candidates(memory, source_scope="knowledge")
            for memory, _source_name in entries
        ]
        if not entries or self._fact_store is None:
            return fallbacks
        try:
            output = await self._llm.complete(
                [
                    {"role": "system", "content": _FACT_EXTRACTION_SYSTEM},
                    {
                        "role": "user",
                        "content": _build_fact_extraction_batch_prompt(entries),
                    },
                ],
                module="memory",
                output_type="fact_extraction",
                correlation_id=correlation_id,
                json_mode=True,
            )
            await self._evaluator.evaluate(output)
            data = json.loads(output.content)
            if not isinstance(data, dict):
                return fallbacks
            parsed_data = cast(dict[str, Any], data)
            raw_entities = parsed_data.get("entities", [])
            raw_facts = parsed_data.get("facts", [])
            if not isinstance(raw_facts, list):
                return fallbacks
            raw_fact_items = [
                cast(dict[str, Any], item)
                for item in cast(list[Any], raw_facts)
                if isinstance(item, dict)
            ]
            results: list[list[FactCandidate]] = []
            for index, (memory, _source_name) in enumerate(entries):
                scoped_facts: list[dict[str, Any]] = [
                    item for item in raw_fact_items if item.get("memory_index") == index
                ]
                payload = {"entities": raw_entities, "facts": scoped_facts}
                parsed = parse_fact_extraction(
                    json.dumps(payload, ensure_ascii=False),
                    valid_from=memory.created_at,
                    source_scope="knowledge",
                )
                extracted = [
                    candidate
                    for candidate in parsed.facts
                    if candidate.subject
                    not in policy(
                        "memory",
                        "facade.copy.prepare_fact_candidates_batch_words",
                        set[str],
                    )
                ]
                results.append(_merge_fact_candidates(fallbacks[index], extracted))
            return results
        except Exception:
            self._logger.exception(
                policy("memory", "facade.copy.prepare_fact_candidates_batch_text", str),
                correlation_id,
            )
            return fallbacks

    async def _run_best_effort_tail(
        self,
        memory: Memory,
        candidates: list[PersistSemanticHit],
        correlation_id: str,
    ) -> None:
        now = time.time()
        try:
            await self._build_edges(memory, candidates, now, correlation_id)
        except Exception:
            self._logger.exception(
                policy("memory", "facade.copy.run_best_effort_tail_text", str),
                memory.id,
            )
        try:
            await self._detect_contradiction(memory, candidates, correlation_id)
        except Exception:
            self._logger.exception(
                policy("memory", "facade.copy.run_best_effort_tail_text_2", str),
                memory.id,
            )
        try:
            await self._decay_and_evict(now)
        except Exception:
            self._logger.exception(
                policy("memory", "facade.copy.run_best_effort_tail_text_3", str),
                memory.id,
            )

    async def search(
        self, query: str, kind: MemoryKind | None = None
    ) -> list[Memory]:
        return await self._retrieval.search(query, kind=kind)

    async def search_behavior_experiences(
        self, query: str, target_skill: str,
    ) -> list[Memory]:
        """Recall only live experiences with a proven skill owner, before ranking."""
        if self.behavior is None:
            return []
        ids = await self.behavior.store.experience_ids(target_skill)
        if not ids:
            return []
        return await self._retrieval.search(
            query, kind=MemoryKind.LESSON, allowed_ids=ids,
        )

    async def search_source(
        self,
        query: str,
        source_topic: str,
        limit: int = policy("memory", "facade.parameters.search_source_limit", int),
    ) -> list[Memory]:
        return await self._retrieval.search(
            query,
            direct_limit=limit,
            association_limit=0,
            required_topic=source_topic,
        )

    async def search_facts(
        self, query: str, scope: str | None = None
    ) -> list[MemoryFact]:
        """召回查询命中实体关联的当前有效事实；失败时返回空集。"""
        if self._fact_store is None:
            return []
        try:
            return await self._fact_store.search(query, scope=scope)
        except Exception:
            self._logger.exception(
                policy("memory", "facade.copy.search_facts_text", str)
            )
            return []

    async def recent_facts(
        self,
        limit: int = policy("memory", "facade.parameters.recent_facts_limit", int),
        scope: str | None = None,
    ) -> list[MemoryFact]:
        if self._fact_store is None:
            return []
        try:
            return await self._fact_store.recent(limit, scope=scope)
        except Exception:
            self._logger.exception(
                policy("memory", "facade.copy.recent_facts_text", str)
            )
            return []

    async def record_recall(self, memory_id: str, user_event_id: str) -> None:
        """按用户事件幂等记录一次真实「想起」并处理短期升级。"""
        if not user_event_id:
            raise ValueError(
                policy(
                    "memory", "facade.copy.record_conversation_segment_recall_text", str
                )
            )
        event: Event | None = None
        appended_count = 0
        try:
            async with self._store.db.transaction():
                promoted = await self._store.record_recall(
                    memory_id, user_event_id, self._config.promote_threshold
                )
                if promoted:
                    event = internal_event(
                        EventType.MEMORY_PROMOTED,
                        {"memory_id": memory_id},
                        user_event_id,
                    )
                    persisted_before = self._bus.persisted_count
                    try:
                        await self._bus.append_in_transaction(event)
                    finally:
                        appended_count += (
                            self._bus.persisted_count - persisted_before
                        )
        except BaseException as error:
            if event is not None:
                try:
                    committed = await self._bus.is_durable(event.id)
                except Exception:
                    raise error
                if not committed:
                    self._bus.persisted_count -= appended_count
            raise
        if event is not None:
            await self._bus.announce_committed(event)

    async def list_memories(
        self,
        kind: MemoryKind | None = None,
        type: MemoryType | None = None,
        limit: int | None = None,
        *, include_embedding: bool = True,
    ) -> list[Memory]:
        return await self._store.list_memories(
            kind, type, limit, include_embedding=include_embedding
        )

    async def browse_conversations(
        self,
        query: str = "",
        *,
        limit: int = policy(
            "memory", "facade.parameters.browse_conversations_limit", int
        ),
        offset: int = 0,
        long_term: bool | None = None,
    ) -> list[ConversationSegment]:
        return await self._store.browse_conversations(
            query, limit=limit, offset=offset, long_term=long_term
        )

    async def count_new(self, kind: MemoryKind | None, since: float) -> int:
        """计数「首次创建晚于 since 的 kind 记忆」（轻量，不物化整行/embedding）。"""
        correction_ids = (
            await self.behavior.store.experience_ids(user_corrections_only=True)
            if kind is None and self.behavior is not None else None
        )
        return await self._store.count_new(
            kind, since, include_lesson_ids=correction_ids,
        )

    async def inner_reflection_memories(self) -> list[Memory]:
        """用户主动纠正可供自我理解；自动告警与研究策略不作内在证据。"""
        correction_ids: set[str] = (
            await self.behavior.store.experience_ids(user_corrections_only=True)
            if self.behavior is not None else set()
        )
        return [
            memory for memory in await self._store.list_memories()
            if memory.kind is not MemoryKind.REFLECTION
            and (memory.kind is not MemoryKind.LESSON or memory.id in correction_ids)
        ]

    async def record_reading_evidence(
        self, source_topic: str, source_name: str, content: str, block_key: str,
        *, book_id: str | None = None, location: str | None = None,
        created_ids: set[str] | None = None,
        allow_semantic_match: bool = True,
    ) -> str | None:
        """Record a source block with exact and optional semantic deduplication."""
        if not content.strip():
            return None
        if not source_topic or len(content) > _SOURCE_DIGEST_MAX_CHARS:
            raise ValueError(
                policy("memory", "facade.copy.record_reading_evidence_text", str)
            )
        async with self._chunk_view() as (by_id, _, source_indexes, _postings, _):
            existing_id = await self._store.find_knowledge_chunk(source_topic, content)
            if existing_id is not None:
                return existing_id
            embedding: list[float] | None = None
            if self._embed is not None:
                try:
                    embedding = await self._embed(content)
                except Exception:
                    self._logger.exception(
                        policy(
                            "memory", "facade.copy.record_reading_evidence_text_2", str
                        ),
                        source_topic,
                    )
            if embedding is not None and allow_semantic_match:
                index = source_indexes.get(source_topic)
                candidates = (
                    index.query(embedding, _PERSIST_SEMANTIC_CANDIDATE_K)
                    if index is not None else []
                )
                if candidates and candidates[0].cosine >= _DEDUP_SIM_THRESHOLD:
                    candidate = by_id[candidates[0].memory_id]
                    incoming = _new_memory(
                        content, MemoryKind.KNOWLEDGE, source_name, MemoryType.LONG_TERM
                    )
                    if _semantic_dedup_compatible(incoming, _chunk_memory(candidate)):
                        return candidate.id
            return await self._store.record_reading_evidence(
                source_topic, source_name, content, block_key, book_id=book_id,
                location=location, embedding=embedding, created_ids=created_ids,
            )

    async def ingest_source(
        self, text: str, source_topic: str, source_name: str, correlation_id: str,
        *, location: str | None = None,
        committed_chunks: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Persist source text first and report actual inserts and partial failures."""
        result: dict[str, Any] = {
            "created_memories": 0, "created_facts": 0, "chunks": [],
        }
        chunks: list[dict[str, Any]] = []
        errors: list[str] = []
        profile: dict[str, object] | None = None
        for offset in range(0, len(text), _SOURCE_DIGEST_MAX_CHARS):
            block = text[offset:offset + _SOURCE_DIGEST_MAX_CHARS]
            counts: dict[str, int] = {}
            created_ids: set[str] = set()
            try:
                chunk_id = await self.record_reading_evidence(
                    source_topic, source_name, block, str(offset), location=location,
                    created_ids=created_ids,
                )
                if chunk_id is None:
                    continue
                if committed_chunks is not None and all(
                    item["chunk_id"] != chunk_id for item in committed_chunks
                ):
                    committed_chunks.append({
                        "chunk_id": chunk_id, "source_topic": source_topic,
                        "dedup": "new" if chunk_id in created_ids else "hit",
                    })
                stored = await self._store.list_knowledge_chunks(ids=[chunk_id])
                if not stored:
                    raise ValueError(
                        policy("memory", "facade.copy.ingest_source_text", str)
                    )
                chunk = stored[0]
                if all(item["chunk_id"] != chunk_id for item in chunks):
                    chunks.append(
                        {
                            "chunk_id": chunk.id,
                            "source_topic": chunk.source_topic,
                            "source_name": chunk.source_name,
                            "location": chunk.location,
                            "content": chunk.content[
                                : policy(
                                    "memory",
                                    "facade.parameters.ingest_source_content_chars_or_items",
                                    int,
                                )
                            ],
                            "dedup": "new" if chunk_id in created_ids else "hit",
                        }
                    )
                # If semantic dedup selected an earlier snapshot, extract that snapshot.
                profile, items = await self.digest_source_block(
                    chunk.content, chunk.source_name, correlation_id, profile=profile,
                    source_chunk_id=chunk_id,
                )
                for item in items:
                    item["source_topic"] = chunk.source_topic
                    item["source_name"] = chunk.source_name
                await self.remember_knowledge(
                    items, correlation_id, chunk.source_name,
                    source_chunk_id=chunk_id, created_counts=counts,
                )
            except Exception:
                self._logger.exception(
                    policy("memory", "facade.copy.ingest_source_text_2", str),
                    source_topic,
                    offset,
                )
                errors.append(
                    policy("memory", "facade.templates.ingest_source_text", str).format(
                        p0=source_name, p1=offset // _SOURCE_DIGEST_MAX_CHARS + 1
                    )
                )
            finally:
                for key in ("created_memories", "created_facts"):
                    result[key] += counts.get(key, 0)
        result["chunks"] = chunks
        if errors:
            result["errors"] = errors
        return result

    async def search_knowledge(
        self,
        query: str,
        top_k: int = policy("memory", "facade.parameters.search_knowledge_top_k", int),
    ) -> dict[str, Any]:
        """Combine knowledge facts, their explicit sources and relevant raw chunks."""
        if not query.strip():
            return {"facts": [], "chunks": []}
        limit = max(
            1,
            min(
                top_k, policy("memory", "facade.parameters.search_knowledge_top_k", int)
            ),
        )
        facts = (await self.search_facts(query, scope="knowledge"))[:limit]
        vector: list[float] | None = None
        if self._embed is not None:
            try:
                vector = await self._embed(query)
            except Exception:
                self._logger.exception(
                    policy("memory", "facade.copy.search_knowledge_text", str)
                )
        scores: dict[str, float] = {}
        tokens = extract_keywords(query)
        async with self._chunk_view() as (by_id, index, _sources, postings, _):
            candidate_ids: set[str] = set()
            for token in tokens:
                grams = _text_grams(token)
                empty_runs: list[list[str]] = []
                posting = min(
                    (postings.get(gram, []) for gram in grams),
                    key=lambda runs: sum(len(run) for run in runs),
                    default=empty_runs,
                )
                candidate_ids.update(
                    islice(
                        heapq.merge(*posting),
                        policy("memory", "facade.knowledge_candidate_limit", int),
                    )
                )
            for chunk_id in candidate_ids:
                chunk = by_id[chunk_id]
                haystack = f"{chunk.source_name}\n{chunk.content}".lower()
                hits = sum(token.lower() in haystack for token in tokens)
                keyword_score = hits / max(1, len(tokens))
                if keyword_score >= _MIN_RECALL_KEYWORD_SCORE:
                    scores[chunk.id] = keyword_score
            if vector is not None:
                for candidate in index.query(
                    vector, _PERSIST_SEMANTIC_CANDIDATE_K,
                ):
                    if candidate.cosine >= _MIN_RECALL_COSINE:
                        scores[candidate.memory_id] = max(
                            scores.get(candidate.memory_id, 0), candidate.cosine
                        )
            selected = list(dict.fromkeys(
                [fact.source_chunk_id for fact in facts if fact.source_chunk_id]
                + sorted(
                    scores, key=lambda chunk_id: (-scores[chunk_id], chunk_id),
                )[:limit]
            ))
            output: list[dict[str, Any]] = []
            for chunk_id in selected:
                chunk = by_id.get(chunk_id)
                if chunk is None:
                    continue
                payload = {
                    "chunk_id": chunk.id,
                    "source_topic": chunk.source_topic,
                    "source_name": chunk.source_name,
                    "location": chunk.location,
                    "content": chunk.content[
                        : policy(
                            "memory",
                            "facade.parameters.search_knowledge_content_chars_or_items",
                            int,
                        )
                    ],
                }
                if len(json.dumps([*output, payload], ensure_ascii=False)) <= policy(
                    "memory", "facade.parameters.search_knowledge_value_limit", int
                ):
                    output.append(payload)
        return {"facts": [{
            "subject": fact.subject, "predicate": fact.predicate,
            "object_value": fact.object_value, "source_chunk_id": fact.source_chunk_id,
        } for fact in facts], "chunks": output}

    async def pending_reading_evidence(
        self,
        limit: int = policy(
            "memory", "facade.parameters.pending_reading_evidence_limit", int
        ),
    ) -> list[ReadingEvidence]:
        """Read the oldest unconsumed source blocks for inner-document reflection."""
        return await self._store.pending_reading_evidence(limit)

    async def consume_reading_evidence(self, ids: list[str]) -> None:
        """Consume only the prepared blocks in the shared reflection transaction."""
        await self._store.consume_reading_evidence(ids)

    async def _persisted_or(self, fallback: Memory) -> Memory:
        persisted = await self._store.get(fallback.id)
        return persisted if persisted is not None else fallback

    async def export(self, fmt: str) -> str:
        """记忆导出：json = JSON 数组字符串，
        md = 每记忆一个「## 总结 + 正文 + 标签」段。"""
        memories = await self._store.list_memories()
        if fmt == "json":
            return json.dumps(
                [_memory_to_dict(m) for m in memories], ensure_ascii=False, indent=2
            )
        if fmt == "md":
            return "\n\n".join(_memory_to_markdown(m) for m in memories)
        raise ValueError(
            policy("memory", "facade.templates.export_text", str).format(p0=fmt)
        )

    async def _detect_contradiction(
        self,
        memory: Memory,
        candidates: list[PersistSemanticHit],
        correlation_id: str,
        *,
        in_transaction: bool = False,
    ) -> None:
        """门控矛盾检测：召回 top-K 相似候选，相似度过阈值的才发独立 LLM 判断；
        无候选或全低于阈值 → 0 调用跳过。命中矛盾 → 发布 reflection。"""
        contradiction_candidates = [
            hit.memory
            for hit in candidates[:_CONTRADICTION_CANDIDATE_K]
            if hit.cosine >= _CONTRADICTION_SIM_THRESHOLD
        ]
        if not contradiction_candidates:
            return
        allowed_ids = {candidate.id for candidate in contradiction_candidates}
        try:
            output = await self._llm.complete(
                [
                    {"role": "system", "content": _CONTRADICTION_SYSTEM},
                    {
                        "role": "user",
                        "content": _build_contradiction_prompt(
                            memory, contradiction_candidates
                        ),
                    },
                ],
                module="memory",
                output_type="contradiction",
                correlation_id=correlation_id,
                json_mode=True,
            )
            await self._evaluator.evaluate(output)
            conflicts_with = _parse_contradiction(output.content)
        except Exception:
            # 矛盾检测是 best-effort：记忆已合法入库，判矛盾失败
            # （传输超时/5xx、JSON 结构非法）不反噬记忆创建主流程，
            # 只跳过本次 reflection（漏报优于误报，同 _parse_contradiction 默认）。
            self._logger.exception(
                policy("memory", "facade.copy.detect_contradiction_text", str),
                memory.id,
                correlation_id,
            )
            return
        if conflicts_with is not None and conflicts_with not in allowed_ids:
            self._logger.warning(
                policy(
                    "memory", "facade.parameters.detect_contradiction_value_text", str
                ),
                conflicts_with,
                memory.id,
                correlation_id,
            )
            return
        if conflicts_with is not None:
            conflicting = next(
                candidate
                for candidate in contradiction_candidates
                if candidate.id == conflicts_with
            )
            event = internal_event(
                EventType.REFLECTION,
                {
                    "reason": "memory_contradiction",
                    "memory_id": memory.id,
                    "conflicts_with": conflicts_with,
                    "evidence": [
                        {"memory_id": memory.id, "summary": memory.summary},
                        {
                            "memory_id": conflicting.id,
                            "summary": conflicting.summary,
                        },
                    ],
                    "summary": (
                        policy(
                            "memory", "facade.templates.detect_contradiction_text", str
                        ).format(p0=memory.id, p1=conflicts_with)
                    ),
                },
                correlation_id,
            )
            if in_transaction:
                await self._bus.append_in_transaction(event)
            else:
                await self._bus.publish(event)

    def _persist_semantic_candidates(
        self,
        embedding: list[float],
        index: AnnIndex,
        by_id: dict[str, Memory],
        *,
        allowed_ids: set[str] | None = None,
    ) -> list[PersistSemanticHit]:
        return [
            PersistSemanticHit(by_id[candidate.memory_id], candidate.cosine)
            for candidate in index.query(
                embedding,
                candidate_k=_PERSIST_SEMANTIC_CANDIDATE_K,
                allowed_ids=allowed_ids,
            )
            if candidate.memory_id in by_id
        ]

    async def _build_edges(
        self,
        memory: Memory,
        persist_semantic_hits: list[PersistSemanticHit],
        now: float,
        correlation_id: str,
    ) -> None:
        """Build typed graph edges from semantic/entity/keyword/time/LLM signals."""
        old_memories = [
            old for old in await self._store.list_memories() if old.id != memory.id
        ]
        by_id = {old.id: old for old in old_memories}
        if not by_id:
            return

        semantic_scores = await self._semantic_edge_scores(
            memory, persist_semantic_hits, by_id
        )
        entity_scores = self._entity_edge_scores(memory, persist_semantic_hits, by_id)
        keyword_scores = await self._keyword_edge_scores(memory, by_id)
        temporal_scores = self._temporal_edge_scores(memory, by_id)

        edge_scores: dict[MemoryEdgeKind, dict[str, float]] = {
            MemoryEdgeKind.SEMANTIC: semantic_scores,
            MemoryEdgeKind.ENTITY: entity_scores,
            MemoryEdgeKind.KEYWORD: keyword_scores,
            MemoryEdgeKind.TEMPORAL: temporal_scores,
        }
        relation_candidates = self._relation_candidates(
            semantic_scores, entity_scores, keyword_scores, temporal_scores, by_id
        )
        for old_id, kind, weight in await self._relation_edges(
            memory, relation_candidates, correlation_id
        ):
            edge_scores.setdefault(kind, {})[old_id] = weight

        touched = {memory.id}
        for kind, scores in edge_scores.items():
            ranked_scores = _rank_edge_scores(scores, by_id)[:_EDGE_PER_KIND_LIMIT]
            for old_id, weight in ranked_scores:
                await self._store.upsert_edge(memory.id, old_id, kind, weight, now)
                touched.add(old_id)
        await self._prune_degrees(touched)

    async def _semantic_edge_scores(
        self,
        memory: Memory,
        persist_semantic_hits: list[PersistSemanticHit],
        by_id: dict[str, Memory],
    ) -> dict[str, float]:
        hits = persist_semantic_hits[:_EDGE_SEMANTIC_CANDIDATE_K]
        if not hits and self._embed is not None:
            try:
                embedding = await self._embed(f"{memory.summary}\n{memory.content}")
            except Exception:
                self._logger.exception(
                    policy("memory", "facade.copy.semantic_edge_scores_text", str),
                    memory.id,
                )
                embedding = None
            if embedding is not None:
                memories = list(by_id.values())
                index = AnnIndex.build(memories)
                indexed_by_id = {old.id: old for old in memories}
                hits = [
                    PersistSemanticHit(
                        indexed_by_id[candidate.memory_id], candidate.cosine
                    )
                    for candidate in index.query(
                        embedding, candidate_k=_EDGE_SEMANTIC_CANDIDATE_K
                    )
                    if candidate.memory_id in indexed_by_id
                ]

        scores: dict[str, float] = {}
        for hit in hits:
            old = by_id.get(hit.memory.id)
            if old is None or old.embedding is None:
                continue
            score = _vector_score(hit.cosine)
            if score >= policy(
                "memory", "facade.parameters.semantic_edge_scores_value_factor", float
            ):
                scores[old.id] = max(scores.get(old.id, 0.0), score)
        return scores

    def _entity_edge_scores(
        self,
        memory: Memory,
        persist_semantic_hits: list[PersistSemanticHit],
        by_id: dict[str, Memory],
    ) -> dict[str, float]:
        new_entities = extract_entities(memory)
        if not new_entities:
            return {}
        pool = [
            hit.memory
            for hit in persist_semantic_hits[:_EDGE_ENTITY_CANDIDATE_K]
            if hit.memory.id in by_id
        ]
        if not pool:
            pool = sorted(by_id.values(), key=lambda old: (-old.created_at, old.id))[
                :_EDGE_ENTITY_CANDIDATE_K
            ]

        scores: dict[str, float] = {}
        for old in pool:
            old_entities = extract_entities(old)
            shared = len(new_entities & old_entities)
            score = shared / max(len(new_entities), len(old_entities), 1)
            if score >= _ENTITY_THRESHOLD:
                scores[old.id] = score
        return scores

    async def _keyword_edge_scores(
        self, memory: Memory, by_id: dict[str, Memory]
    ) -> dict[str, float]:
        new_tokens_list = extract_keywords(f"{memory.summary}\n{memory.content}")
        new_tokens = set(new_tokens_list)
        if not new_tokens:
            return {}
        keyword_hits = await self._store.search_keywords(
            new_tokens_list, limit=_EDGE_KEYWORD_CANDIDATE_K
        )
        scores: dict[str, float] = {}
        for old_id in keyword_hits:
            old = by_id.get(old_id)
            if old is None:
                continue
            old_tokens = set(extract_keywords(f"{old.summary}\n{old.content}"))
            score = _keyword_jaccard(new_tokens, old_tokens)
            if score >= _KEYWORD_THRESHOLD:
                scores[old_id] = score
        return scores

    def _temporal_edge_scores(
        self, memory: Memory, by_id: dict[str, Memory]
    ) -> dict[str, float]:
        candidates = sorted(
            by_id.values(),
            key=lambda old: (abs(old.created_at - memory.created_at), old.id),
        )[:_EDGE_TEMPORAL_CANDIDATE_K]
        scores: dict[str, float] = {}
        for old in candidates:
            score = _temporal_score(memory.created_at, old.created_at)
            if score > 0.0:
                scores[old.id] = score
        return scores

    def _relation_candidates(
        self,
        semantic_scores: dict[str, float],
        entity_scores: dict[str, float],
        keyword_scores: dict[str, float],
        temporal_scores: dict[str, float],
        by_id: dict[str, Memory],
    ) -> list[Memory]:
        scores: dict[str, float] = {}
        for old_id in (
            set(semantic_scores)
            | set(entity_scores)
            | set(keyword_scores)
            | set(temporal_scores)
        ):
            scores[old_id] = max(
                semantic_scores.get(old_id, 0.0),
                policy(
                    "memory",
                    "facade.parameters.relation_candidates_scores_old_id_factor",
                    float,
                )
                * entity_scores.get(old_id, 0.0),
                policy(
                    "memory",
                    "facade.parameters.relation_candidates_scores_old_id_factor_2",
                    float,
                )
                * keyword_scores.get(old_id, 0.0),
                policy(
                    "memory",
                    "facade.parameters.relation_candidates_scores_old_id_factor_3",
                    float,
                )
                * temporal_scores.get(old_id, 0.0),
            )
        ranked = sorted(
            scores,
            key=lambda old_id: (-scores[old_id], -by_id[old_id].created_at, old_id),
        )
        return [by_id[old_id] for old_id in ranked[:_EDGE_LLM_CANDIDATE_K]]

    async def _relation_edges(
        self,
        memory: Memory,
        candidates: list[Memory],
        correlation_id: str,
    ) -> list[tuple[str, MemoryEdgeKind, float]]:
        if not candidates:
            return []
        allowed_ids = {candidate.id for candidate in candidates}
        try:
            output = await self._llm.complete(
                [
                    {
                        "role": "system",
                        "content": policy(
                            "memory", "facade.copy.relation_edges_text_2", str
                        ),
                    },
                    {
                        "role": "user",
                        "content": _memory_relation_prompt(memory, candidates),
                    },
                ],
                module="memory",
                output_type="memory_relation",
                correlation_id=correlation_id,
                json_mode=True,
            )
            return _parse_relation_edges(output.content, allowed_ids)
        except Exception:
            self._logger.exception(
                policy("memory", "facade.copy.relation_edges_text", str),
                memory.id,
                correlation_id,
            )
            return []

    async def _prune_degrees(self, touched: set[str]) -> None:
        if not touched:
            return
        while True:
            degrees = await self._store.list_edge_degrees(sorted(touched))
            delete_keys: set[tuple[str, str, MemoryEdgeKind]] = set()
            for edges in degrees.values():
                by_kind: dict[MemoryEdgeKind, list[MemoryEdge]] = {}
                for edge in edges:
                    by_kind.setdefault(edge.kind, []).append(edge)
                for kind_edges in by_kind.values():
                    if len(kind_edges) <= _EDGE_PER_KIND_LIMIT:
                        continue
                    overflow = sorted(kind_edges, key=_prune_priority)[
                        : len(kind_edges) - _EDGE_PER_KIND_LIMIT
                    ]
                    delete_keys.update(_edge_key(edge) for edge in overflow)

                remaining = [
                    edge for edge in edges if _edge_key(edge) not in delete_keys
                ]
                if len(remaining) > _EDGE_TOTAL_LIMIT:
                    overflow = sorted(remaining, key=_prune_priority)[
                        : len(remaining) - _EDGE_TOTAL_LIMIT
                    ]
                    delete_keys.update(_edge_key(edge) for edge in overflow)
            if not delete_keys:
                return
            await self._store.delete_edges(
                sorted(delete_keys, key=lambda key: (key[0], key[1], key[2].value))
            )

    async def _decay_and_evict(self, now: float) -> None:
        """新鲜度统一衰减（回写）+ 短期容量淘汰（满则挤掉最新鲜度最低的）。"""
        await self._store.settle_freshness(now, self._config.freshness_decay)
        memories = await self._store.list_memories()
        short_term = [m for m in memories if m.type is MemoryType.SHORT_TERM]
        if len(short_term) > self._config.short_term_capacity:
            short_term.sort(key=lambda m: (m.freshness, m.created_at, m.id))
            overflow = len(short_term) - self._config.short_term_capacity
            overflow_ids = [m.id for m in short_term[:overflow]]
            await self._store.delete_many(overflow_ids)
