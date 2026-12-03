"""Photos attached to an admitted chat input and visible on its timeline."""

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from nyx.db import Database
from nyx.llm.vision import VisionClient
from nyx.memory.conversation_chunks import text_tokens
from nyx.memory.facts import format_source_time
from nyx.policy import policy


class InvalidPhoto(ValueError):
    def __init__(self, *, too_large: bool = False) -> None:
        self.too_large = too_large


@dataclass(frozen=True)
class PhotoUpload:
    image: bytes
    thumbnail: bytes
    media_type: str
    digest: str


@dataclass(frozen=True)
class ChatPhoto:
    id: str
    timestamp: float
    caption: str
    description: str


def decode_photo(data: bytes) -> PhotoUpload:
    if len(data) > policy("vision", "chat.max_bytes", int):
        raise InvalidPhoto(too_large=True)
    try:
        with Image.open(BytesIO(data)) as source:
            if source.format not in policy("vision", "chat.formats", list[str]):
                raise InvalidPhoto()
            if source.width * source.height > policy("vision", "chat.max_pixels", int):
                raise InvalidPhoto(too_large=True)
            if getattr(source, "is_animated", False):
                raise InvalidPhoto()
            image = ImageOps.exif_transpose(source)
            edge = policy("vision", "chat.max_edge", int)
            image.thumbnail((edge, edge))
            transparent = "A" in image.getbands() or "transparency" in image.info
            image = image.convert("RGBA" if transparent else "RGB")
            image.info.clear()
            format_name = "PNG" if transparent else "JPEG"
            media_type = "image/png" if transparent else "image/jpeg"
            output = BytesIO()
            image.save(output, format=format_name)
            encoded = output.getvalue()
            thumbnail_edge = policy("vision", "chat.thumbnail_edge", int)
            image.thumbnail((thumbnail_edge, thumbnail_edge))
            preview = BytesIO()
            image.save(preview, format=format_name)
            thumbnail = preview.getvalue()
            if len(encoded) > policy("vision", "chat.max_bytes", int):
                raise InvalidPhoto(too_large=True)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        raise InvalidPhoto(too_large=True) from error
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as error:
        if isinstance(error, InvalidPhoto):
            raise
        raise InvalidPhoto() from error
    return PhotoUpload(encoded, thumbnail, media_type, hashlib.sha256(data).hexdigest())


async def describe_photo(
    client: VisionClient, upload: PhotoUpload, caption: str
) -> str:
    prompt = policy("vision", "chat.prompt", str)
    if caption:
        prompt += "\n\n" + policy("vision", "chat.caption", str).format(message=caption)
    async with asyncio.timeout(policy("vision", "chat.timeout_seconds", int)):
        description = (
            await client.describe_image(upload.image, upload.media_type, prompt)
        ).strip()
    if not description:
        raise ValueError(policy("vision", "chat.errors.unavailable", str))
    return description[: policy("vision", "chat.description_characters", int)]


class ChatPhotos:
    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _photo(row: Any) -> ChatPhoto:
        return ChatPhoto(
            row["id"], row["timestamp"], row["caption"], row["description"]
        )

    @staticmethod
    def _scope(branch_id: str | None) -> tuple[str, tuple[str, ...]]:
        if branch_id is None:
            return "p.is_main=1", ()
        return (
            "EXISTS (SELECT 1 FROM chat_photo_branch b "
            "WHERE b.branch_id=? AND b.photo_id=p.id)",
            (branch_id,),
        )

    async def digest(self, identity: str) -> str | None:
        """Read while joining the caller's transaction."""
        cursor = await self.db.conn.execute(
            "SELECT digest FROM chat_photo WHERE id=?",
            (identity,),
        )
        row = await cursor.fetchone()
        return None if row is None else str(row["digest"])

    async def insert(
        self, photo: ChatPhoto, upload: PhotoUpload, *, main: bool
    ) -> None:
        """Persist under the same transaction as the owning message."""
        await self.db.conn.execute(
            "INSERT INTO chat_photo "
            "(id, timestamp, caption, description, is_main, digest, "
            "media_type, image, thumbnail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                photo.id,
                photo.timestamp,
                photo.caption,
                photo.description,
                int(main),
                upload.digest,
                upload.media_type,
                upload.image,
                upload.thumbnail,
            ),
        )

    async def page(
        self,
        branch_id: str | None,
        before: str | None,
    ) -> tuple[list[ChatPhoto], bool]:
        scope, parameters = self._scope(branch_id)
        select = (
            "SELECT p.id, p.timestamp, p.caption, p.description "
            "FROM chat_photo p WHERE "
        )
        limit = policy("vision", "chat.page_size", int)
        async with self.db.lock:
            if before is not None:
                cursor = await self.db.conn.execute(
                    f"{select} {scope} AND p.id=?",
                    (*parameters, before),
                )
                anchor = await cursor.fetchone()
                if anchor is None:
                    raise KeyError(before)
                scope += " AND (p.timestamp < ? OR (p.timestamp = ? AND p.id < ?))"
                parameters = (
                    *parameters,
                    anchor["timestamp"],
                    anchor["timestamp"],
                    before,
                )
            cursor = await self.db.conn.execute(
                f"{select} {scope} ORDER BY p.timestamp DESC, p.id DESC LIMIT ?",
                (*parameters, limit + 1),
            )
            rows = list(await cursor.fetchall())
        return [self._photo(row) for row in rows[:limit]], len(rows) > limit

    async def image(
        self,
        branch_id: str | None,
        identity: str,
        *,
        thumbnail: bool,
    ) -> tuple[str, bytes]:
        scope, parameters = self._scope(branch_id)
        column = "thumbnail" if thumbnail else "image"
        async with self.db.lock:
            cursor = await self.db.conn.execute(
                f"SELECT p.media_type, p.{column} AS image FROM chat_photo p "
                f"WHERE {scope} AND p.id=?",
                (*parameters, identity),
            )
            row = await cursor.fetchone()
        if row is None:
            raise KeyError(identity)
        return str(row["media_type"]), bytes(row["image"])

    async def context(
        self,
        message: str,
        *,
        branch_id: str | None = None,
        current_ids: list[str] | None = None,
        current_photo: ChatPhoto | None = None,
        received_at: float | None = None,
    ) -> str:
        recall = policy("vision", "chat.recall_pattern", re.Pattern[str]).search(
            message
        )
        if not recall and not current_ids and current_photo is None:
            return ""
        scope, parameters = self._scope(branch_id)
        current: list[ChatPhoto] = [current_photo] if current_photo is not None else []
        historical: list[ChatPhoto] = []
        if recall or current_ids:
            if recall and received_at is not None:
                scope += " AND p.timestamp <= ?"
                parameters = (*parameters, received_at)
            if not recall and current_ids:
                scope += " AND p.id IN (" + ", ".join("?" for _ in current_ids) + ")"
                parameters = (*parameters, *current_ids)
            async with self.db.lock:
                cursor = await self.db.conn.execute(
                    "SELECT p.id, p.timestamp, p.caption, p.description "
                    f"FROM chat_photo p WHERE {scope} "
                    "ORDER BY p.timestamp DESC, p.id DESC",
                    parameters,
                )
                for row in await cursor.fetchall():
                    photo = self._photo(row)
                    if current_ids and photo.id in current_ids:
                        current.append(photo)
                    else:
                        historical.append(photo)
        if historical:
            latest, *older = historical
            terms = set(text_tokens(message))
            older.sort(
                key=lambda photo: len(
                    terms.intersection(
                        text_tokens(f"{photo.caption} {photo.description}")
                    )
                ),
                reverse=True,
            )
            limit = policy("vision", "chat.recall_limit", int)
            historical = [latest, *older[: limit - 1]]
        sections: list[str] = []
        groups = (
            (current, policy("vision", "chat.current_heading", str)),
            (historical, policy("vision", "chat.history_heading", str)),
        )
        for photos, heading in groups:
            if photos:
                items = [
                    {
                        "time": format_source_time(photo.timestamp),
                        "caption": photo.caption,
                        "observation": photo.description,
                    }
                    for photo in photos
                ]
                sections.append(heading + "\n" + json.dumps(items, ensure_ascii=False))
        if sections:
            sections.append(policy("vision", "chat.evidence_guidance", str))
        return "\n\n".join(sections)
