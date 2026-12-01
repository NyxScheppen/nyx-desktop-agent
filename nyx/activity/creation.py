import json
from collections.abc import Sequence
from typing import Any, cast

from nyx.enums import ActivityType, MemoryKind
from nyx.inner_life.document import render_document
from nyx.policy import policy
from nyx.types import Activity, CurrentState, Memory

KNOWLEDGE_REF_CHARS = policy(
    "activity", "creation.KNOWLEDGE_REF_CHARS", int
)  # 创作知识参考单条截断字符数（decision，可推翻）
CREATION_FORMS = policy(
    "activity", "creation.forms", dict[str, dict[str, str]]
)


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


def parse_creation_plan(data: dict[str, Any]) -> tuple[str, str]:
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
            policy("activity", "creation.copy.invalid_form_text", str).format(
                p0=form
            )
        )
    creation_form(form)
    return theme.strip(), form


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
    topic: str | None = None,
    annotations: Sequence[tuple[str, str, str]] = (),
) -> str:
    """创作参考上下文：风格 + 主题 + 知识库参考 + 当前屏幕灵感。"""
    topic = (
        topic.strip()
        if isinstance(topic, str) and topic.strip()
        else creation_subject(activity)
    )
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
    if references:
        refs: list[str] = []
        for memory in references[:policy(
            "activity",
            "creation.parameters.build_creation_context_refs_chars_or_items",
            int,
        )]:
            if (
                memory.kind is MemoryKind.ACTIVITY
                and ActivityType.CREATION.value in memory.topics
            ):
                label = policy(
                    "activity",
                    "creation.templates.creation_reference_nyx_work_text",
                    str,
                )
            else:
                label = policy(
                    "activity",
                    "creation.templates.creation_reference_source_text",
                    str,
                )
            refs.append(
                f"- {label} · {memory.summary}："
                f"{memory.content[:KNOWLEDGE_REF_CHARS]}"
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
            ).format(p0=json.dumps([
                {"title": title, "nyx_quote": quote, "user_comment": comment}
                for title, quote, comment in annotations
            ], ensure_ascii=False))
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
        + policy(
            "activity", "creation.parameters.build_creation_plan_system_text", str
        )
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


def build_creation_plan_context(activity: Activity) -> str:
    intent = creation_subject(activity)
    forms = "、".join(
        f"{form_id}（{form['label']}）" for form_id, form in CREATION_FORMS.items()
    )
    return policy(
        "activity", "creation.templates.build_creation_plan_context_text", str
    ).format(p0=intent, p1=forms)
