"""Smoke-test a running API: login, stream a question, handle an approval, send feedback.

    python scripts/api_smoke.py --base http://localhost:8000 --user admin "Create an incident for card-auth-service SEV2: elevated declines"
"""
from __future__ import annotations

import argparse
import json

import httpx

PASSWORDS = {"viewer": "viewer123", "analyst": "analyst123", "admin": "admin123"}


def stream(client: httpx.Client, path: str, body: dict) -> list[dict]:
    events = []
    with client.stream("POST", path, json=body, timeout=300) as response:
        if response.status_code != 200:
            print("HTTP", response.status_code, response.read().decode())
            return events
        for line in response.iter_lines():
            if line.startswith("data: "):
                event = json.loads(line[6:])
                events.append(event)
                if event["type"] not in {"token", "node"}:
                    print(f"  [{event['type']}] {json.dumps({k: v for k, v in event.items() if k not in ('type', 'ts')}, default=str)[:200]}")
    return events


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("question")
    parser.add_argument("--base", default="http://localhost:8000")
    parser.add_argument("--user", default="analyst")
    parser.add_argument("--approve", action="store_true")
    args = parser.parse_args()

    client = httpx.Client(base_url=args.base)
    token = client.post("/auth/login", json={"username": args.user, "password": PASSWORDS[args.user]}).json()["access_token"]
    client.headers["authorization"] = f"Bearer {token}"
    print("health:", client.get("/health").json())

    events = stream(client, "/chat/stream", {"question": args.question, "session_id": "smoke"})
    pending = next((e for e in events if e["type"] == "approval_required"), None)
    if pending:
        events = stream(client, "/chat/resume", {"turn_id": pending["turn_id"], "session_id": "smoke", "approved": args.approve})
    final = next((e for e in events if e["type"] == "final"), None)
    if final:
        print("\nANSWER:\n" + final["answer"])
        print("feedback:", client.post("/feedback", json={"turn_id": final["turn_id"], "score": 1}).json())


if __name__ == "__main__":
    main()
