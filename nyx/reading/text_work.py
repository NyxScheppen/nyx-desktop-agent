"""Parse user-authored text and Markdown into reading paragraphs."""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass
from pathlib import Path

from nyx.policy import policy
from nyx.reading.segmenter import Segment, segment_html


@dataclass(frozen=True)
class TextWork:
    title: str
    segments: list[Segment]
    content_hash: str


def parse_text_work(filename: str, data: bytes) -> TextWork:
    """Decode text, keeping Markdown source and paragraph breaks."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError(
            policy("reading", "text_work.copy.invalid_encoding", str)
        ) from error

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip() or "\0" in normalized:
        raise ValueError(policy("reading", "text_work.copy.invalid_content", str))
    title = Path(filename).stem.strip() or policy(
        "reading", "text_work.copy.missing_title", str
    )
    markup = "".join(
        "<pre>" + html.escape(paragraph) + "</pre>"
        for paragraph in re.split(r"\n[ \t]*\n", normalized)
        if paragraph.strip()
    )
    segments = segment_html(markup, document=filename, title=title)
    digest = hashlib.sha256(b"user-work:" + normalized.encode("utf-8")).hexdigest()
    return TextWork(title, segments, digest)
