"""Verify keyword search batching, ranking and SQL-side candidate filtering."""

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from nyx.db import connect  # noqa: E402
from nyx.enums import MemoryKind, MemoryType  # noqa: E402
from nyx.memory.store import MemoryStore  # noqa: E402
from nyx.types import Memory  # noqa: E402


async def main() -> None:
    database = await connect(":memory:")
    try:
        store = MemoryStore(database)
        memories = [
            Memory(
                "ranked", 3, "gamma", MemoryKind.KNOWLEDGE, "alpha beta", 0.3,
                MemoryType.LONG_TERM, topics=["science"],
            ),
            Memory(
                "second", 2, "beta", MemoryKind.KNOWLEDGE, "alpha", 0.2,
                MemoryType.LONG_TERM, topics=["science"],
            ),
            Memory(
                "excluded", 4, "alpha beta gamma", MemoryKind.KNOWLEDGE,
                "alpha beta gamma", 1.0, MemoryType.LONG_TERM,
                topics=["science"],
            ),
            Memory(
                "wrong-topic", 5, "alpha beta gamma", MemoryKind.KNOWLEDGE,
                "alpha beta gamma", 1.0, MemoryType.LONG_TERM,
                topics=["other"],
            ),
        ]
        for memory in memories:
            await store.add(memory)

        statements: list[str] = []
        await database.conn.set_trace_callback(statements.append)
        hits = await store.search_keywords(
            ["alpha", "beta", "gamma", "alpha"],
            limit=2,
            required_topic="science",
            kind=MemoryKind.KNOWLEDGE,
            allowed_ids={"ranked", "second", "wrong-topic"},
        )
        searches = [
            statement
            for statement in statements
            if statement.lstrip().startswith("WITH candidates AS")
        ]
        assert len(searches) == 1, searches
        assert list(hits) == ["ranked", "second"], hits
        assert hits["ranked"].summary_tokens == ["alpha", "beta"]
        assert hits["ranked"].content_tokens == ["gamma"]
        assert hits["second"].summary_tokens == ["alpha"]
        assert hits["second"].content_tokens == ["beta"]
        print("PASS: keyword retrieval scans once and preserves ranking and filters")
    finally:
        await database.close()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())