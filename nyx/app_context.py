"""应用组件装配与运行期上下文。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, cast

from nyx.activity.facade import ActivityFacade
from nyx.activity.screen import ScreenObserver
from nyx.behavior.service import BehaviorService
from nyx.bootstrap import (
    load_ask,
    load_canon,
    load_prompt_files,
)
from nyx.character_cards import BUILTIN_CARD, load_card
from nyx.config import Config
from nyx.db import Database, connect, resolve_db_path
from nyx.desire.facade import DesireFacade
from nyx.enums import EventType, Source
from nyx.eval.evaluator import Evaluator
from nyx.eval.store import EvalStore
from nyx.events.bus import EventBus
from nyx.expression.facade import ExpressionFacade
from nyx.initiative import Initiative
from nyx.inner_life.facade import InnerLifeFacade
from nyx.llm.client import LlmClient
from nyx.memory.facade import MemoryFacade
from nyx.memory.retrieval import build_embed
from nyx.plugins import build_plugins, default_plugins, start_plugins
from nyx.policy import policy
from nyx.reading.facade import ReadingFacade
from nyx.research.service import ResearchService
from nyx.sandbox import Sandbox
from nyx.tools.file_io import build_file_io_tool
from nyx.tools.local_search import build_local_search_tool
from nyx.tools.registry import ToolRegistry
from nyx.tools.tool_call_store import ToolCallStore
from nyx.tools.web_fetch import build_web_fetch_tool
from nyx.tools.web_search import build_web_search_tool
from nyx.transports import TransportAdapter
from nyx.transports.onebot import OneBotAdapter
from nyx.types import Event

_PRESENCE_FIELDS = (
    "last_presence",
    "presence_initialized",
    "presence_changed_at",
    "presence_observed_at",
    "presence_received_at",
    "away_started_at",
    "last_returned_at",
    "last_away_duration_seconds",
    "pending_return",
    "claimed_return",
)
_DESKTOP_LEASE_SECONDS = policy("runtime", "app_context._DESKTOP_LEASE_SECONDS", float)


@dataclass
class _App:
    """组合根装配产物：组件引用与运行期状态。"""

    bus: EventBus
    inner_life: InnerLifeFacade
    desire: DesireFacade
    memory: MemoryFacade
    activity: ActivityFacade
    expression: ExpressionFacade
    reading: ReadingFacade
    evaluator: Evaluator
    eval_store: EvalStore
    config: Config
    initiative: Initiative | None = None
    last_chat_at: float = 0.0
    last_presence: str = "online"
    last_window_title: str = ""
    last_screen_summary: str = ""
    presence_initialized: bool = False
    presence_changed_at: float = 0.0
    presence_observed_at: float = 0.0
    presence_received_at: float = 0.0
    away_started_at: float | None = None
    last_returned_at: float | None = None
    last_away_duration_seconds: float | None = None
    pending_return: dict[str, float] | None = None
    claimed_return: dict[str, float] | None = None
    presence_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    screen_observer: ScreenObserver | None = None
    database: Database | None = None
    behavior: BehaviorService | None = None
    research: ResearchService | None = None
    character_id: str = "nyx"
    host: _Host | None = field(default=None, repr=False)
    tick_task: asyncio.Task[None] | None = field(default=None, repr=False)
    memory_task: asyncio.Task[None] | None = field(default=None, repr=False)
    transport: TransportAdapter | None = field(default=None, repr=False)
    transport_task: asyncio.Task[None] | None = field(default=None, repr=False)
    desktop_seen_at: float = 0.0
    desktop_generation: int = 0

    def observation_enabled(self) -> bool:
        """Only a live native desktop enables observation, never QQ or web chat."""
        if self.host is not None:
            return self.host.desktop_observation_enabled()
        return (
            self.desktop_seen_at > 0.0
            and time.monotonic() - self.desktop_seen_at < _DESKTOP_LEASE_SECONDS
        )

    def clear_desktop_observation(self) -> None:
        """Discard transient desktop context without rewriting accepted history."""
        self.last_presence = "online"
        self.last_window_title = self.last_screen_summary = ""
        self.presence_initialized = False
        self.presence_changed_at = self.presence_observed_at = 0.0
        self.presence_received_at = 0.0
        self.away_started_at = self.last_returned_at = None
        self.last_away_duration_seconds = None
        self.pending_return = self.claimed_return = None

    def desktop_heartbeat(self) -> None:
        """Renew a standalone desktop lease after a sample is accepted."""
        if not self.observation_enabled():
            self.desktop_generation += 1
            self.last_screen_summary = ""
        self.desktop_seen_at = time.monotonic()

    def can_initiate(self) -> bool:
        """Standalone runtimes and the ready formal instance may initiate."""
        return self.host is None or (
            not self.host.closing and self.host.record["status"] == "RUNNING"
        )

    async def apply_presence(self, sequence: int, payload: dict[str, Any]) -> None:
        """Atomically commit a host fact, checkpoint and its role-local event."""
        event = Event(
            id=f"presence:{self.character_id}:{sequence}",
            timestamp=payload["sampled_at"],
            source=Source.EXTERNAL,
            type=EventType.OBSERVATION_STATE,
            content=dict(payload),
            correlation_id=f"presence:{sequence}",
        )
        event.content.setdefault("window_title", "")
        await self.publish_observation(
            event, payload["idle_seconds"], sequence=sequence
        )

    async def publish_observation(
        self,
        event: Event,
        idle_seconds: float,
        *,
        sequence: int = 0,
    ) -> bool:
        """Persist an observation before committing its in-memory snapshot."""
        presence = event.content.get("presence")
        window_title = event.content.get("window_title")
        if not isinstance(presence, str) or not isinstance(window_title, str):
            raise ValueError(
                policy("runtime", "app_context.copy.publish_observation_text", str)
            )
        sampled_at = float(event.content.get("sampled_at", event.timestamp))
        async with self.presence_lock:
            if sequence and self.database is not None:
                async with self.database.lock:
                    cursor = await self.database.conn.execute(
                        "SELECT sequence, snapshot FROM presence_checkpoint WHERE "
                        "id='self'"
                    )
                    row = await cursor.fetchone()
                if row is not None and row["sequence"] >= sequence:
                    return False
            before = {key: getattr(self, key) for key in _PRESENCE_FIELDS}
            observed_now = time.time()
            admitted = event.content.get("_presence_accepted") if sequence else None
            if admitted is None and sampled_at > observed_now:
                return False
            clock_reset = (
                bool(event.content.get("_clock_reset"))
                if admitted is not None
                else observed_now < self.presence_received_at
            )
            if admitted is False or (
                admitted is None
                and not clock_reset
                and self.presence_initialized
                and sampled_at <= self.presence_observed_at
            ):
                if sequence and self.database is not None:
                    async with self.database.transaction() as conn:
                        await conn.execute(
                            "INSERT INTO presence_checkpoint VALUES ('self', ?, ?) "
                            "ON CONFLICT(id) DO UPDATE SET "
                            "sequence=excluded.sequence, snapshot=excluded.snapshot",
                            (sequence, json.dumps(before)),
                        )
                return False
            previous = (
                self.last_presence
                if self.presence_initialized and not clock_reset
                else None
            )
            transition: str | None
            away_duration: float | None = None
            if previous is None:
                transition = "initial"
            elif previous == presence:
                transition = None
            elif previous == "away" and presence == "online":
                transition = "returned"
                away_duration = max(
                    0.0,
                    sampled_at
                    - (
                        self.away_started_at
                        if self.away_started_at is not None
                        else self.presence_changed_at
                    ),
                )
            elif presence == "away":
                transition = "became_away"
            elif presence == "busy":
                transition = "became_busy"
            else:
                transition = None

            event.content.update(
                {
                    "idle_seconds": idle_seconds,
                    "sampled_at": sampled_at,
                    "previous_presence": previous,
                    "transition": transition,
                    "away_duration_seconds": away_duration,
                }
            )
            snapshot = dict(before)
            changed = previous is None or previous != presence
            snapshot["presence_initialized"] = True
            snapshot["presence_observed_at"] = sampled_at
            snapshot["presence_received_at"] = max(
                event.timestamp,
                sampled_at,
                0.0 if clock_reset else snapshot["presence_received_at"],
            )
            snapshot["last_presence"] = presence
            snapshot["last_window_title"] = window_title
            if changed:
                snapshot["presence_changed_at"] = sampled_at
            if clock_reset or (presence == "away" and changed):
                snapshot["pending_return"] = None
                snapshot["claimed_return"] = None
            if clock_reset:
                snapshot["last_returned_at"] = None
                snapshot["last_away_duration_seconds"] = None
                snapshot["away_started_at"] = None
            if presence == "away" and changed:
                snapshot["away_started_at"] = max(0.0, sampled_at - idle_seconds)
            elif previous == "away" and presence != "away":
                snapshot["away_started_at"] = None
            if transition == "returned" and away_duration is not None:
                returned = {
                    "returned_at": sampled_at,
                    "away_duration_seconds": away_duration,
                }
                snapshot["last_returned_at"] = sampled_at
                snapshot["last_away_duration_seconds"] = away_duration
                snapshot["pending_return"] = returned
            cancelled: asyncio.CancelledError | None = None
            appended = False
            try:
                if sequence and self.database is not None:
                    async with self.database.transaction() as conn:
                        existed = await self.bus.is_durable(event.id)
                        await self.bus.append_in_transaction(event)
                        appended = not existed
                        await conn.execute(
                            "INSERT INTO presence_checkpoint VALUES ('self', ?, ?) "
                            "ON CONFLICT(id) DO UPDATE SET "
                            "sequence=excluded.sequence, snapshot=excluded.snapshot",
                            (sequence, json.dumps(snapshot)),
                        )
                else:
                    await self.bus.publish(event)
            except BaseException as error:
                committed = await self.bus.is_durable(event.id)
                if not committed:
                    if appended:
                        self.bus.persisted_count -= 1
                    raise
                if isinstance(error, asyncio.CancelledError):
                    cancelled = error
                else:
                    raise
            for key, value in snapshot.items():
                setattr(self, key, value)
            private_current = self.can_initiate() and (
                self.host is None
                or (
                    event.content.get("character_id") == self.character_id
                    and event.content.get("selection_revision") == self.host.revision
                )
            )
            self.last_window_title = window_title if private_current else ""
            if sequence:
                await self.bus.announce_committed(event)
            if cancelled is not None:
                raise cancelled
            return True

    async def record_user_online(self, timestamp: float) -> None:
        """Treat a durable user message as immediate, idempotent online evidence."""
        async with self.presence_lock:
            if not math.isfinite(timestamp) or timestamp < 0 or timestamp > time.time():
                return
            if self.presence_initialized and timestamp <= self.presence_observed_at:
                return
            self.presence_observed_at = timestamp
            self.presence_received_at = max(self.presence_received_at, timestamp)
            if not self.presence_initialized:
                self.presence_initialized = True
                self.last_presence = "online"
                self.presence_changed_at = timestamp
                return
            if self.last_presence != "away":
                if self.last_presence != "online":
                    self.last_presence = "online"
                    self.presence_changed_at = timestamp
                return
            away_duration = max(
                0.0,
                timestamp
                - (
                    self.away_started_at
                    if self.away_started_at is not None
                    else self.presence_changed_at
                ),
            )
            self.last_presence = "online"
            self.presence_changed_at = timestamp
            self.away_started_at = None
            self.last_returned_at = timestamp
            self.last_away_duration_seconds = away_duration
            self.pending_return = {
                "returned_at": timestamp,
                "away_duration_seconds": away_duration,
            }

    def claim_return_context(self) -> dict[str, float] | None:
        """Reserve the pending return fact for one expression attempt."""
        if self.claimed_return is not None or self.pending_return is None:
            return None
        claim = self.pending_return
        self.pending_return = None
        self.claimed_return = claim
        return claim

    def finish_return_context(self, claim: dict[str, float] | None) -> None:
        """Consume a matching return claim after successful expression."""
        if claim is not None and self.claimed_return is claim:
            self.claimed_return = None

    def release_return_context(self, claim: dict[str, float] | None) -> None:
        """Release a failed claim without overwriting a newer return fact."""
        if claim is None or self.claimed_return is not claim:
            return
        self.claimed_return = None
        if self.pending_return is None:
            self.pending_return = claim


def build_tools(
    config: Config,
    *,
    workspace: Path = Path("workspace"),
    blocked: list[Path] | tuple[Path, ...] = (),
    ingest: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
    store: ToolCallStore | None = None,
    confined: bool = False,
) -> ToolRegistry:
    """Register file access and the search capabilities available in this runtime."""
    tools = ToolRegistry(store)
    if not confined:
        tools.register(build_local_search_tool(blocked=blocked))
    tools.register(build_file_io_tool(workspace, blocked=blocked, confined=confined))
    if config.exploration.web_enabled and not confined:
        tools.register(build_web_search_tool())
        tools.register(build_web_fetch_tool(ingest=ingest))
    return tools


async def build_app_context(
    config: Config,
    *,
    canon_files: tuple[str, ...],
    ask_files: tuple[str, ...],
    host: _Host | None = None,
    character: dict[str, Any] | None = None,
    sandbox_dir: Path | None = None,
) -> _App:
    """Build stores and facades in dependency order, then seed local state."""
    db_path = str(sandbox_dir / "nyx.db") if sandbox_dir else (
        character["db_path"] if character else None
    )
    db: Database = await connect(
        db_path,
        schema=f"character_{character['id']}" if character else "public",
    )
    try:
        llm = host.llm.fork() if host else LlmClient.from_config(config.llm)
        bus = EventBus(db)
        embed = None if sandbox_dir else (
            host.embed if host else build_embed(config.embedding.model)
        )
        eval_store = EvalStore(db)
        prompt_dir = Path(
            os.environ.get("NYX_CANON_DIR", Path(__file__).parent / "prompts")
        )
        card = (
            host.card if host else load_card(BUILTIN_CARD)
        )
        capabilities: dict[str, object] = {
            "db": db,
            "bus": bus,
            "llm": llm,
            "embed": embed,
            "eval_store": eval_store,
            "config": config,
            "card": card,
            "prompt_dir": prompt_dir,
            "canon": card.canon if character else load_canon(prompt_dir, canon_files),
            "ask": card.ask if character else load_ask(prompt_dir, ask_files),
            "knowledge_boundary": load_prompt_files(
                prompt_dir, ("knowledge-boundary.md",)
            ),
            "build_tools": partial(
                build_tools,
                config,
                workspace=(
                    sandbox_dir / "workspace" if sandbox_dir else
                    Path(character["workspace"]) if character else Path("workspace")
                ),
                confined=sandbox_dir is not None,
                store=ToolCallStore(db),
                blocked=(
                    host.blocked_paths() if host else ()
                ),
            ),
        }
        plugins = default_plugins()
        await build_plugins(plugins, capabilities)
        app = _App(
            bus,
            cast(InnerLifeFacade, capabilities["inner_life"]),
            cast(DesireFacade, capabilities["desire"]),
            cast(MemoryFacade, capabilities["memory"]),
            cast(ActivityFacade, capabilities["activity"]),
            cast(ExpressionFacade, capabilities["expression"]),
            cast(ReadingFacade, capabilities["reading"]),
            cast(Evaluator, capabilities["evaluator"]),
            eval_store,
            config,
            database=db,
            initiative=cast(Initiative, capabilities["initiative"]),
            behavior=cast(BehaviorService, capabilities["behavior"]),
            research=cast(ResearchService, capabilities["research"]),
            host=host,
            character_id=card.manifest.id,
        )
        capabilities.update({
            "observation_reader": partial(_read_observation, app),
            "observation_enabled": app.observation_enabled,
            "claim_return": app.claim_return_context,
            "finish_return": app.finish_return_context,
            "release_return": app.release_return_context,
        })
        llm.can_initiate = app.can_initiate
        if config.onebot.enabled:
            if config.onebot.character_id == app.character_id:
                app.transport = OneBotAdapter(app)
                await app.transport.outbox.initialize()
            else:
                logging.getLogger(__name__).warning(
                    policy("onebot", "onebot.copy.legacy_character", str)
                )
        await start_plugins(plugins, capabilities)
        return app
    except BaseException:
        await db.close()
        raise


async def _read_observation(app: _App) -> dict[str, str]:
    if not app.observation_enabled():
        return {"presence": "online", "window_title": "", "screen_summary": ""}
    return {
        "presence": app.last_presence,
        "window_title": app.last_window_title,
        "screen_summary": app.last_screen_summary,
    }


_HOST_MIGRATIONS: list[tuple[int, list[str]]] = [
    (
        1,
        [
            "CREATE TABLE characters (id TEXT PRIMARY KEY, record TEXT NOT NULL)",
            "CREATE TABLE selection (id TEXT PRIMARY KEY, character_id TEXT "
            "NOT NULL, revision INTEGER NOT NULL)",
            "CREATE TABLE presence_samples (sequence INTEGER PRIMARY KEY "
            "AUTOINCREMENT, sample_id TEXT UNIQUE NOT NULL, payload TEXT NOT "
            "NULL)",
            "CREATE TABLE presence_delivery (sequence INTEGER NOT NULL "
            "REFERENCES presence_samples(sequence), character_id TEXT NOT "
            "NULL, attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT "
            "NULL DEFAULT 0, error TEXT, status TEXT NOT NULL DEFAULT "
            "'pending', PRIMARY KEY(sequence, character_id))",
        ],
    ),
    (
        2,
        [
            "CREATE TABLE presence_current (id TEXT PRIMARY KEY, sequence "
            "INTEGER NOT NULL, payload TEXT NOT NULL, received_at REAL NOT "
            "NULL)",
            "INSERT INTO presence_current SELECT 'self', sequence, payload, "
            "json_extract(payload, '$.sampled_at') FROM presence_samples "
            "ORDER BY json_extract(payload, '$.sampled_at') DESC, sequence "
            "DESC LIMIT 1",
        ],
    ),
    (
        2,
        [
            "CREATE TABLE pairing_code (id TEXT PRIMARY KEY, code_hash TEXT UNIQUE "
            "NOT NULL, name TEXT NOT NULL, expires_at REAL NOT NULL)",
            "CREATE TABLE device_token (id TEXT PRIMARY KEY, token_hash TEXT UNIQUE "
            "NOT NULL, name TEXT NOT NULL, created_at REAL NOT NULL, revoked_at REAL)",
        ],
    ),
]


def _save_paths(record: dict[str, Any], *, include_workspace: bool) -> list[Path]:
    paths = [Path(record["db_path"] + suffix) for suffix in ("", "-wal", "-shm")]
    if include_workspace:
        paths.extend((Path(record["card_path"]), Path(record["workspace"])))
    return paths


class _Host:
    """Own the formal Nyx, paired devices, desktop observation, and sandbox."""

    def __init__(self, config: Config, root: Path, db: Database) -> None:
        self.config, self.root, self.database = config, root.resolve(), db
        self.sandbox = Sandbox(config)
        self.sandbox_visible = False
        self.card = load_card(BUILTIN_CARD)
        self.record: dict[str, Any] = {}
        self.app: _App | None = None
        self.revision = 0
        self.llm = LlmClient.from_config(config.llm)
        self.embed = build_embed(config.embedding.model)
        self.lock = asyncio.Lock()
        self.presence_lock = asyncio.Lock()
        self.lifecycle: asyncio.Task[None] | None = None
        self.requests: set[asyncio.Task[Any]] = set()
        self.closing = False
        self.legacy_paths: list[Path] = []
        self.presence_task: asyncio.Task[bool] | None = None
        self.desktop_seen_at = 0.0
        self.desktop_generation = 0

    def desktop_connected(self) -> bool:
        """A desktop lease is process-local and is never restored from a save."""
        return (
            self.desktop_seen_at > 0.0
            and time.monotonic() - self.desktop_seen_at < _DESKTOP_LEASE_SECONDS
        )

    def desktop_observation_enabled(self) -> bool:
        return self.desktop_connected() and not self.sandbox_visible

    async def set_sandbox_visibility(self, visible: bool) -> None:
        async with self.lock:
            if self.sandbox_visible != visible:
                self.sandbox_visible = visible
                self.desktop_generation += 1

    def expire_desktop(self) -> None:
        if self.desktop_seen_at and not self.desktop_connected():
            self.desktop_seen_at = 0.0
            self.desktop_generation += 1
            if self.app is not None:
                self.app.clear_desktop_observation()

    def desktop_heartbeat(self) -> None:
        self.expire_desktop()
        if not self.desktop_connected():
            self.desktop_generation += 1
            if self.app is not None:
                self.app.clear_desktop_observation()
        self.desktop_seen_at = time.monotonic()

    @classmethod
    async def open(cls, config: Config, root: Path) -> _Host:
        """Open the existing host and restore only the built-in Nyx save."""
        db = await connect(
            str(root / "data/characters/host.db"),
            migrations=_HOST_MIGRATIONS,
            schema="host",
        )
        host: _Host | None = None
        try:
            host = cls(config, root, db)
            identity = host.card.manifest.id
            async with db.transaction() as conn:
                rows = await (
                    await conn.execute("SELECT id, record FROM characters")
                ).fetchall()
                selection = await (
                    await conn.execute("SELECT revision FROM selection WHERE id='self'")
                ).fetchone()
                # Keep the existing version field so stale clients cannot write
                # after the upgrade or a host restart.
                host.revision = int(selection["revision"]) + 1 if selection else 0
                await conn.execute(
                    "INSERT INTO selection VALUES ('self', ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET character_id=excluded.character_id, "
                    "revision=excluded.revision",
                    (identity, host.revision),
                )
            for row in rows:
                record = json.loads(row["record"])
                if row["id"] == identity:
                    host.record = record
                else:
                    host.legacy_paths.extend(
                        _save_paths(record, include_workspace=True)
                    )
            if not host.record:
                legacy = Path(resolve_db_path())
                if not legacy.is_absolute():
                    legacy = root / (
                        "nyx.db"
                        if not os.environ.get("NYX_DB") and (root / "nyx.db").is_file()
                        else legacy
                    )
                host.record = {
                    "id": identity,
                    "db_path": str(legacy.resolve()),
                    "workspace": str((root / "workspace").resolve()),
                }
            # Old registry rows retain their archived state; Nyx can be recovered
            # even if previous versions stopped or archived her runtime.
            host.record.update(
                name=host.card.manifest.name, card_path=str(BUILTIN_CARD.resolve()),
            )
            await host.start()
            return host
        except BaseException:
            if host is not None and host.app is not None:
                database = host.app.database
                if database is not None:
                    await database.close()
            await db.close()
            raise

    async def save_record(self, record: dict[str, Any]) -> None:
        """Commit Nyx's lifecycle state before exposing it to callers."""
        snapshot = dict(record)
        async with self.database.transaction() as conn:
            await conn.execute(
                "INSERT INTO characters VALUES (?, ?) ON CONFLICT(id) DO UPDATE "
                "SET record=excluded.record",
                (record["id"], json.dumps(snapshot)),
            )
        self.record = snapshot

    @staticmethod
    def _credential_hash(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    async def create_pairing_code(self, name: str) -> tuple[str, float]:
        """Create a short-lived pairing code without storing its plaintext."""
        now = time.time()
        expires_at = now + policy(
            "runtime",
            "app_context.parameters.create_pairing_code_expires_at_factor",
            float,
        )
        code = secrets.token_urlsafe(16)
        async with self.database.transaction() as conn:
            await conn.execute("DELETE FROM pairing_code WHERE expires_at <= ?", (now,))
            await conn.execute(
                "INSERT INTO pairing_code VALUES (?, ?, ?, ?)",
                (str(uuid.uuid4()), self._credential_hash(code), name, expires_at),
            )
        return code, expires_at

    async def redeem_pairing_code(self, code: str, name: str) -> tuple[str, str] | None:
        """Atomically consume a pairing code and issue a device token."""
        now = time.time()
        token = secrets.token_urlsafe(32)
        device_id = str(uuid.uuid4())
        async with self.database.transaction() as conn:
            await conn.execute("DELETE FROM pairing_code WHERE expires_at <= ?", (now,))
            row = await (
                await conn.execute(
                    "SELECT id FROM pairing_code WHERE code_hash=? AND expires_at > ?",
                    (self._credential_hash(code), now),
                )
            ).fetchone()
            if row is None:
                return None
            deleted = await conn.execute(
                "DELETE FROM pairing_code WHERE id=?", (row["id"],)
            )
            if deleted.rowcount != 1:
                return None
            await conn.execute(
                "INSERT INTO device_token VALUES (?, ?, ?, ?, NULL)",
                (device_id, self._credential_hash(token), name, now),
            )
        return device_id, token

    async def authenticate_device(self, token: str) -> bool:
        """Check a non-revoked device token by its stored digest."""
        async with self.database.lock:
            row = await (
                await self.database.conn.execute(
                    "SELECT id FROM device_token WHERE token_hash=? "
                    "AND revoked_at IS NULL",
                    (self._credential_hash(token),),
                )
            ).fetchone()
        return row is not None

    async def list_devices(self) -> list[dict[str, Any]]:
        async with self.database.lock:
            rows = await (
                await self.database.conn.execute(
                    "SELECT id, name, created_at, revoked_at FROM device_token "
                    "ORDER BY created_at, id"
                )
            ).fetchall()
        return [dict(row) for row in rows]

    async def revoke_device(self, device_id: str) -> bool:
        async with self.database.transaction() as conn:
            cursor = await conn.execute(
                "UPDATE device_token SET revoked_at=COALESCE(revoked_at, ?) WHERE id=?",
                (time.time(), device_id),
            )
        return cursor.rowcount == 1

    def blocked_paths(self) -> list[Path]:
        """Keep formal saves, retired cards, and retired workspaces private."""
        characters_root = self.root / "data/characters"
        return [
            *(characters_root / ("host.db" + suffix)
              for suffix in ("", "-wal", "-shm")),
            *_save_paths(self.record, include_workspace=False),
            *self.legacy_paths,
            *(entry for entry in characters_root.glob("*")
              if entry.is_dir() and entry.name != self.record["id"]),
        ]

    async def start(self) -> None:
        """Construct the formal runtime before starting its supervised loops."""
        record = dict(self.record)
        identity = str(record["id"])
        record.update(status="STARTING", error=None)
        await self.save_record(record)
        app: _App | None = None
        try:
            app = await build_app_context(
                self.config, canon_files=(), ask_files=(), host=self, character=record,
            )
            from nyx.subscriptions import subscribe

            subscribe(app)
            self.app = app
            async with self.database.lock:
                latest = await (
                    await self.database.conn.execute(
                        "SELECT sequence, payload FROM presence_current WHERE "
                        "id='self'"
                    )
                ).fetchone()
            if latest:
                assert app.database is not None
                async with app.database.lock:
                    checkpoint = await (
                        await app.database.conn.execute(
                            "SELECT snapshot FROM presence_checkpoint WHERE "
                            "id='self'"
                        )
                    ).fetchone()
                if record.get("reset_presence", False):
                    baseline = record.get("presence_baseline")
                    snapshot = {key: getattr(app, key) for key in _PRESENCE_FIELDS}
                    if baseline:
                        payload = baseline["payload"]
                        sampled_at = payload["sampled_at"]
                        snapshot.update(
                            last_presence=payload["presence"],
                            presence_initialized=True,
                            presence_changed_at=sampled_at,
                            presence_observed_at=sampled_at,
                            presence_received_at=sampled_at,
                            away_started_at=(
                                max(0.0, sampled_at - payload["idle_seconds"])
                                if payload["presence"] == "away"
                                else None
                            ),
                        )
                    async with app.database.transaction() as conn:
                        await conn.execute("DELETE FROM presence_checkpoint")
                        if baseline:
                            # A baseline is not a new historical observation.
                            # Never rewrite a returned event using its stable ID.
                            await conn.execute(
                                "INSERT INTO presence_checkpoint VALUES "
                                "('self', ?, ?)",
                                (baseline["sequence"], json.dumps(snapshot)),
                            )
                    record.pop("reset_presence", None)
                    record.pop("presence_baseline", None)
                    checkpoint = None
                    if baseline:
                        checkpoint = {"snapshot": json.dumps(snapshot)}
                if checkpoint:
                    for key, value in json.loads(checkpoint["snapshot"]).items():
                        setattr(app, key, value)
                    app.last_window_title = ""
                    app.pending_return = app.claimed_return = None
                else:
                    async with self.database.lock:
                        pending = await (
                            await self.database.conn.execute(
                                "SELECT 1 FROM presence_delivery WHERE "
                                "character_id=? AND "
                                "status='pending' LIMIT 1",
                                (identity,),
                            )
                        ).fetchone()
                    if pending is None:
                        payload = json.loads(latest["payload"])
                        payload["window_title"] = ""
                        await app.apply_presence(latest["sequence"], payload)
                await self.save_record(record)
                await self.flush_presence(force=True, starting=True)
            record.update(status="RUNNING", error=None)
            await self.save_record(record)
        except BaseException as error:
            self.app = None
            if app is not None and app.database is not None:
                await app.database.close()
            record.update(status="FAILED", error=str(error))
            await self.save_record(record)
            logging.getLogger(__name__).exception(
                policy("runtime", "app_context.copy.start_text_3", str), identity
            )
            if not isinstance(error, Exception):
                raise

    def activate(self) -> None:
        from nyx.runtime import run_character

        if self.app is not None and self.lifecycle is None:
            self.lifecycle = asyncio.create_task(run_character(self, self.app))

    async def observe(self, payload: dict[str, Any], *, desktop: bool = False) -> int:
        """Persist one ordered sample and its delivery to Nyx."""
        async with self.lock:
            if desktop and self.sandbox_visible:
                return 0
            payload = dict(payload)
            payload.setdefault("window_title", "")
            payload.setdefault("sampled_at", time.time())
            async with self.database.transaction() as conn:
                existing = await (
                    await conn.execute(
                        "SELECT sequence FROM presence_samples WHERE sample_id=?",
                        (payload["sample_id"],),
                    )
                ).fetchone()
                if existing:
                    if desktop:
                        self.desktop_heartbeat()
                    return existing["sequence"]
                current = await (
                    await conn.execute(
                        "SELECT payload, received_at FROM presence_current WHERE "
                        "id='self'"
                    )
                ).fetchone()
                received_at = time.time()
                clock_reset = (
                    current is not None and received_at < current["received_at"]
                )
                accepted = payload["sampled_at"] <= received_at and (
                    current is None
                    or clock_reset
                    or payload["sampled_at"]
                    > json.loads(current["payload"])["sampled_at"]
                )
                payload.update(_presence_accepted=accepted, _clock_reset=clock_reset)
                cursor = await conn.execute(
                    "INSERT INTO presence_samples(sample_id, payload) VALUES (?, ?) "
                    "RETURNING sequence",
                    (payload["sample_id"], json.dumps(payload)),
                )
                inserted = await cursor.fetchone()
                assert inserted is not None
                sequence = inserted["sequence"]
                assert sequence is not None
                if accepted:
                    public = dict(payload, window_title="")
                    await conn.execute(
                        "INSERT INTO presence_current VALUES ('self', ?, ?, ?) "
                        "ON CONFLICT(id) DO UPDATE SET sequence=excluded.sequence, "
                        "payload=excluded.payload, received_at=excluded.received_at",
                        (sequence, json.dumps(public), received_at),
                    )
                if self.record["status"] in ("STARTING", "RUNNING", "FAILED"):
                    await conn.execute(
                        "INSERT INTO presence_delivery(sequence, character_id) "
                        "VALUES (?, ?)",
                        (sequence, self.record["id"]),
                    )
            if desktop:
                self.desktop_heartbeat()
            return sequence

    async def flush_presence(
        self,
        *,
        force: bool = False,
        starting: bool = False,
    ) -> bool:
        """Deliver observations FIFO with durable backoff."""
        app = self.app
        identity = self.record["id"]
        allowed = ("RUNNING", "STARTING") if starting else ("RUNNING",)
        if app is None or self.record["status"] not in allowed:
            return False
        async with self.presence_lock:
            if self.record["status"] not in allowed:
                return False
            while True:
                async with self.database.lock:
                    row = await (
                        await self.database.conn.execute(
                            "SELECT d.*, s.payload FROM presence_delivery d JOIN "
                            "presence_samples s USING(sequence) "
                            "WHERE character_id=? AND status='pending' ORDER BY "
                            "sequence "
                            "LIMIT 1",
                            (identity,),
                        )
                    ).fetchone()
                if row is None:
                    return True
                if not force and row["retry_at"] > time.time():
                    return False
                payload = json.loads(row["payload"])
                if (
                    payload.get("character_id") != identity
                    or payload.get("selection_revision") != self.revision
                ):
                    payload["window_title"] = ""
                try:
                    await app.apply_presence(row["sequence"], payload)
                    async with self.database.transaction() as conn:
                        await conn.execute(
                            "UPDATE presence_delivery SET status='succeeded', "
                            "error=NULL "
                            "WHERE sequence=? AND character_id=?",
                            (row["sequence"], identity),
                        )
                except Exception as error:
                    attempts = int(row["attempts"]) + 1
                    delay = policy(
                        "events", "bus._DELIVERY_RETRY_DELAYS", tuple[float, ...]
                    )[
                        min(
                            attempts - 1,
                            len(
                                policy(
                                    "events",
                                    "bus._DELIVERY_RETRY_DELAYS",
                                    tuple[float, ...],
                                )
                            )
                            - 1,
                        )
                    ]
                    async with self.database.transaction() as conn:
                        await conn.execute(
                            "UPDATE presence_delivery SET attempts=?, retry_at=?, "
                            "error=? "
                            "WHERE sequence=? AND character_id=?",
                            (
                                attempts,
                                time.time() + delay,
                                str(error),
                                row["sequence"],
                                identity,
                            ),
                        )
                    logging.getLogger(__name__).warning(
                        policy("runtime", "app_context.copy.flush_presence_text", str),
                        identity,
                        attempts,
                        error,
                    )
                    return False

    async def online_before_chat(self, sample_id: str) -> None:
        if not self.desktop_connected():
            return
        await self.observe(
            {
                "sample_id": sample_id,
                "presence": "online",
                "idle_seconds": 0,
                "sampled_at": time.time(),
            }
        )
        if not await self.flush_presence(force=True):
            raise RuntimeError(
                policy("runtime", "app_context.copy.online_before_chat_text", str)
            )

    async def close(self) -> None:
        """Stop every writer before closing the formal save."""
        self.closing = True
        try:
            await self.sandbox.close()
        except OSError:
            logging.getLogger(__name__).warning(
                policy("eval", "sandbox.copy.cleanup_failed", str)
            )
        if self.presence_task is not None:
            self.presence_task.cancel()
            await asyncio.gather(self.presence_task, return_exceptions=True)
        app = self.app
        if app is not None:
            from nyx.runtime import stop_character

            while not await stop_character(self, app):
                await asyncio.sleep(
                    policy(
                        "runtime", "app_context.parameters.close_value_factor", float
                    )
                )
            async with self.presence_lock:
                await app.bus.stop()
                try:
                    await asyncio.wait_for(
                        app.memory.finalize_conversation_segment(),
                        timeout=policy(
                            "runtime", "app_context.parameters.finalize_timeout", int
                        ),
                    )
                except Exception:
                    logging.getLogger(__name__).exception(
                        policy("runtime", "app_context.copy.finalize_error", str),
                        app.character_id,
                    )
                assert app.database is not None
                await app.database.close()
                self.app = None
        await self.database.close()
