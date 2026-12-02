import json
from collections.abc import Sequence
from typing import Any, cast

from nyx.activity.store import ActivityStore
from nyx.enums import ActivityStatus, ActivityType
from nyx.inner_life.document import render_document
from nyx.policy import policy
from nyx.reading.store import ReadingStore
from nyx.types import Activity, CurrentState, Memory

KNOWLEDGE_REF_CHARS = policy(
    "activity", "creation.KNOWLEDGE_REF_CHARS", int
)  # 创作知识参考单条截断字符数（decision，可推翻）
CREATION_FORMS = policy("activity", "creation.forms", dict[str, dict[str, str]])


def creation_form(form_id: str) -> dict[str, str]:
    form = CREATION_FORMS.get(form_id)
    if form is None:
        raise ValueError(
            policy("activity", "creation.copy.invalid_form_text", str).format(
                p0=form_id
            )
        )
    return form


def creation_selection_matches(
    text: str, start: int, end: int, selected_text: str
) -> bool:
    """Validate browser UTF-16 offsets against the immutable creation body."""
    if start < 0 or end <= start:
        return False
    encoded = text.encode("utf-16-le")
    if end * 2 > len(encoded):
        return False
    try:
        selected = encoded[start * 2 : end * 2].decode("utf-16-le")
    except UnicodeDecodeError:
        return False
    return selected == selected_text


def completed_work(activity: Activity | None) -> dict[str, Any] | None:
    if (
        activity is None
        or activity.type is not ActivityType.CREATION
        or activity.status is not ActivityStatus.COMPLETED
    ):
        return None
    result = activity.progress.get("result")
    if not isinstance(result, dict):
        return None
    work = cast(dict[str, Any], result)
    if not all(
        isinstance(work.get(key), str) and work[key].strip()
        for key in ("title", "content")
    ):
        return None
    return work


async def recent_works(store: ActivityStore) -> list[Activity]:
    return await store.list_results(
        policy("activity", "creation.parameters.recent_work_limit", int),
        activity_type=ActivityType.CREATION,
    )


def describe_works(
    works: Sequence[Activity], *, include_excerpts: bool = False
) -> list[dict[str, str]]:
    limit = policy("activity", "creation.parameters.work_excerpt_chars", int)
    summaries: list[dict[str, str]] = []
    for activity in works:
        work = completed_work(activity)
        if work is None:
            continue
        content = str(work["content"])
        summary = (
            work.get("synopsis")
            or work.get("theme")
            or activity.progress.get("description")
            or content[:limit]
        )
        entry = {
            "id": activity.id,
            "title": str(work["title"]),
            "synopsis": str(summary),
        }
        if mode := work.get("mode"):
            entry["mode"] = str(mode)
        if parent_id := work.get("parent_id"):
            entry["parent_id"] = str(parent_id)
        if include_excerpts:
            entry["opening"] = content[:limit]
            if len(content) > limit:
                entry["ending"] = content[max(limit, len(content) - limit) :]
        summaries.append(entry)
    return summaries


async def recent_reading(store: ReadingStore) -> list[dict[str, str]]:
    return await store.recent_reading_excerpts(
        policy("activity", "creation.parameters.recent_reading_limit", int),
        policy("activity", "creation.parameters.reading_excerpt_chars", int),
    )


def parse_creation_plan(
    data: dict[str, Any],
    works: Sequence[dict[str, str]],
    reading: Sequence[dict[str, str]],
    *,
    fixed_theme: str | None = None,
    fixed_form: str | None = None,
) -> dict[str, Any]:
    theme = data.get("theme")
    form = data.get("form")
    if not isinstance(theme, str) or not theme.strip():
        raise ValueError(
            policy("activity", "creation.copy.invalid_plan_theme_text", str)
        )
    if len(theme.strip()) > policy(
        "activity", "creation.parameters.plan_theme_max_chars", int
    ):
        raise ValueError(
            policy("activity", "creation.copy.invalid_plan_theme_text", str)
        )
    if not isinstance(form, str):
        raise ValueError(
            policy("activity", "creation.copy.invalid_form_text", str).format(p0=form)
        )
    mode = data.get("mode")
    parent_id = data.get("parent_id")
    reading_id = data.get("reading_id")
    parent = next((work for work in works if work["id"] == parent_id), None)
    source = next((item for item in reading if item["id"] == reading_id), None)
    outline, development = data.get("outline"), data.get("development")
    detail_limit = policy("activity", "creation.parameters.plan_detail_max_chars", int)
    if (
        mode not in ("new", "continue", "revise")
        or (mode == "new" and parent_id is not None)
        or (mode != "new" and parent is None)
        or (reading_id is not None and source is None)
        or (fixed_theme is not None and theme.strip() != fixed_theme)
        or (fixed_form is not None and form != fixed_form)
        or not isinstance(outline, str)
        or not isinstance(development, str)
        or not 0 < len(outline.strip()) <= detail_limit
        or not 0 < len(development.strip()) <= detail_limit
    ):
        raise ValueError(
            policy("activity", "creation.copy.invalid_plan_detail_text", str)
        )
    return {
        "mode": mode,
        "theme": theme.strip(),
        "form": form,
        "form_label": creation_form(form)["label"],
        "outline": outline.strip(),
        "development": development.strip(),
        "parent_id": parent_id,
        "parent_title": parent["title"] if parent is not None else None,
        "reading_source": source,
    }


def parse_creation_review(data: dict[str, Any]) -> tuple[bool, str, str]:
    accepted, reason, synopsis = (
        data.get("accepted"),
        data.get("reason"),
        data.get("synopsis"),
    )
    if (
        not isinstance(accepted, bool)
        or not isinstance(reason, str)
        or not reason.strip()
        or (accepted and (not isinstance(synopsis, str) or not synopsis.strip()))
    ):
        raise ValueError(policy("activity", "creation.copy.invalid_review_text", str))
    limit = policy("activity", "creation.parameters.review_synopsis_max_chars", int)
    return (
        accepted,
        reason.strip(),
        synopsis.strip()[:limit] if isinstance(synopsis, str) and accepted else "",
    )


def normalized_body(content: str) -> str:
    """Compare whole bodies independently of whitespace, punctuation and casing."""
    return "".join(char for char in content.casefold() if char.isalnum())


def creation_subject(activity: Activity) -> str:
    """创作活动的检索主题：goal.topic 优先，回退欲望描述。"""
    goal = activity.progress.get("goal")
    if isinstance(goal, dict):
        topic = cast(dict[str, Any], goal).get("topic")
        if isinstance(topic, str) and topic.strip():
            return topic.strip()
    description = activity.progress.get("description")
    if isinstance(description, str):
        return description.strip()
    return ""


def build_creation_context(
    activity: Activity,
    style: str,
    references: list[Memory],
    observation: dict[str, str],
    *,
    plan: dict[str, Any],
    parent: dict[str, Any] | None,
    annotations: Sequence[tuple[str, str, str]] = (),
) -> str:
    """创作参考上下文：风格 + 主题 + 知识库参考 + 当前屏幕灵感。"""
    topic = str(plan["theme"])
    parts = [
        policy(
            "activity", "creation.templates.build_creation_context_text_2", str
        ).format(p0=style)
    ]
    if topic:
        parts.append(
            policy(
                "activity", "creation.templates.build_creation_context_text_3", str
            ).format(p0=topic)
        )
    parts.append(
        policy(
            "activity", "creation.templates.creation_writing_context_text", str
        ).format(
            p0=json.dumps(
                {
                    "intent": creation_subject(activity),
                    **plan,
                    "parent_content": parent["content"] if parent is not None else None,
                },
                ensure_ascii=False,
            )
        )
    )
    source = plan["reading_source"]
    if source is not None and source["origin"] == "user":
        parts.append(
            policy(
                "activity", "creation.templates.creation_reading_user_text", str
            ).format(p0=source["title"])
        )
    if references:
        refs: list[str] = []
        for memory in references[
            : policy(
                "activity",
                "creation.parameters.build_creation_context_refs_chars_or_items",
                int,
            )
        ]:
            label = policy(
                "activity", "creation.templates.creation_reference_source_text", str
            )
            refs.append(
                f"- {label} · {memory.summary}：{memory.content[:KNOWLEDGE_REF_CHARS]}"
            )
        parts.append(
            policy(
                "activity", "creation.templates.build_creation_context_text", str
            ).format(p0="\n".join(refs))
        )
    if annotations:
        parts.append(
            policy(
                "activity", "creation.templates.creation_annotation_context_text", str
            ).format(
                p0=json.dumps(
                    [
                        {"title": title, "nyx_quote": quote, "user_comment": comment}
                        for title, quote, comment in annotations
                    ],
                    ensure_ascii=False,
                )
            )
        )
    window = observation.get("window_title", "").strip()
    screen = observation.get("screen_summary", "").strip()
    if window or screen:
        insp = "；".join(x for x in (window, screen) if x)
        parts.append(
            policy(
                "activity", "creation.templates.build_creation_context_text_4", str
            ).format(p0=insp)
        )
    return "\n\n".join(parts)


def _build_creation_base(canon: str, state: CurrentState) -> str:
    desires = "、".join(d.description for d in state.active_desires) or policy(
        "activity", "creation.copy.build_creation_system_text", str
    )
    mood = policy(
        "activity", "creation.templates.build_creation_system_text", str
    ).format(
        p0=state.emotion.value,
        p1=state.valence,
        p2=state.arousal,
        p3=state.energy,
        p4=desires,
    )
    return policy(
        "activity", "creation.templates.build_creation_system_text_2", str
    ).format(p0=canon, p1=render_document(state.inner_document), p2=mood, p3="")


def build_creation_plan_system(canon: str, state: CurrentState) -> str:
    return (
        _build_creation_base(canon, state)
        + "\n\n"
        + policy("activity", "creation.parameters.build_creation_plan_system_text", str)
    )


def build_creation_system(
    canon: str,
    state: CurrentState,
    skill_fragment: str,
) -> str:
    """创作 system prompt：原型资料 + 当前内在文档 + skill + 创作要求。"""
    voice = policy(
        "activity", "creation.parameters.build_creation_system_voice_text", str
    )
    return "\n\n".join((_build_creation_base(canon, state), skill_fragment, voice))


def build_creation_plan_context(
    activity: Activity,
    works: list[dict[str, str]],
    reading: list[dict[str, str]],
    *,
    fixed_theme: str | None = None,
    fixed_form: str | None = None,
) -> str:
    intent = creation_subject(activity)
    forms = "、".join(
        f"{form_id}（{form['label']}）" for form_id, form in CREATION_FORMS.items()
    )
    return policy(
        "activity", "creation.templates.build_creation_plan_context_text", str
    ).format(
        p0=intent,
        p1=forms,
        p2=json.dumps(
            {
                "recent_nyx_works": works,
                "recent_reading": reading,
                "fixed_theme": fixed_theme,
                "fixed_form": fixed_form,
            },
            ensure_ascii=False,
        ),
    )
