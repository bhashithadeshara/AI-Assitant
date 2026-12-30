"""Build the knowledge index and (if PINECONE_API_KEY is set) push it to Pinecone.

Creates the serverless `dotproduct` index on first run, embeds chunks with
Pinecone inference, attaches BM25 sparse vectors, and upserts one namespace
per department.

    python scripts/ingest.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.logging_setup import configure_logging  # noqa: E402
from app.retrieval.knowledge_base import get_knowledge_base  # noqa: E402


async def main() -> None:
    configure_logging()
    stats = await get_knowledge_base().build(push_remote=True)
    print(stats)
    if not stats["remote"]:
        print("PINECONE_API_KEY not set: built the local hybrid index only.")


if __name__ == "__main__":
    asyncio.run(main())
