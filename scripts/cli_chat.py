"""Run one or more questions through the agent graph from the terminal (no API/UI).

    python scripts/cli_chat.py --user analyst "Summarize all outage reports related to payment failures during the last year"
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.agents.runner import resume_turn, run_turn  # noqa: E402
from app.auth.rbac import get_user  # noqa: E402
from app.logging_setup import configure_logging  # noqa: E402
from app.observability import configure_langsmith  # noqa: E402
from app.retrieval.knowledge_base import get_knowledge_base  # noqa: E402


def show(event: dict, verbose: bool) -> None:
    kind = event["type"]
    if kind == "token":
        return
    if kind == "final":
        print("\n=== ANSWER ===\n" + event["answer"])
        print("\ncitations:", [c["chunk_id"] for c in event["citations"]], "| degraded:", event["degraded"], "| validation:", event["validation"].get("issues"))
    elif verbose or kind in {"node", "plan", "tool_call", "rlm", "validation", "approval_required", "guardrail"}:
        brief = {k: v for k, v in event.items() if k not in ("ts", "code", "overview")}
        print(f"  [{kind}] {json.dumps(brief, default=str)[:220]}")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("questions", nargs="+")
    parser.add_argument("--user", default="analyst")
    parser.add_argument("--approve", action="store_true", help="auto-approve human-in-the-loop requests")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    configure_logging()
    configure_langsmith()
    await get_knowledge_base().build()
    user = get_user(args.user)
    session = "cli-session"
    for q in args.questions:
        print(f"\n>>> [{user.role}] {q}")
        pending = None
        async for event in run_turn(q, user, session):
            show(event, args.verbose)
            if event["type"] == "approval_required":
                pending = event["turn_id"]
        if pending:
            print(f"  -> {'approving' if args.approve else 'rejecting'} {pending}")
            async for event in resume_turn(pending, args.approve, user, session):
                show(event, args.verbose)


if __name__ == "__main__":
    asyncio.run(main())
