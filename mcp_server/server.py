"""A small MCP server exposing dummy enterprise data.

Tools: employee directory, service catalog, incident records, and a write
tool (`create_incident`) which the assistant only calls after human approval.

Run standalone:   python -m mcp_server.server        (stdio transport)
The assistant launches it as a subprocess over stdio (see app/tools/mcp_client.py).
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from mcp.server.mcpserver import MCPServer

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "enterprise.json"
CREATED_PATH = Path(__file__).resolve().parent.parent / "data" / "runtime" / "mcp_created_incidents.json"

mcp = MCPServer("enterprise-data")


def _data() -> dict:
    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    if CREATED_PATH.exists():
        data["incidents"] += json.loads(CREATED_PATH.read_text(encoding="utf-8"))
    return data


@mcp.tool()
def search_employees(query: str = "", department: str = "", on_call_only: bool = False) -> list[dict]:
    """Search the employee directory by name/title text, department, or on-call status."""
    q = query.lower()
    return [
        e for e in _data()["employees"]
        if (not q or q in e["name"].lower() or q in e["title"].lower())
        and (not department or e["department"] == department)
        and (not on_call_only or e["on_call"])
    ]


@mcp.tool()
def get_service(name: str = "", department: str = "") -> list[dict]:
    """Look up services in the service catalog (owner, tier, dependencies, SLO)."""
    data = _data()
    owners = {e["id"]: e["name"] for e in data["employees"]}
    out = []
    for s in data["services"]:
        if (not name or name.lower() in s["name"]) and (not department or s["department"] == department):
            out.append({**s, "owner_name": owners.get(s["owner"])})
    return out


@mcp.tool()
def list_incidents(service: str = "", since: str = "", severity: str = "", root_cause_category: str = "") -> list[dict]:
    """List incident records, optionally filtered by service, ISO date (since), severity, or root cause category."""
    return [
        i for i in _data()["incidents"]
        if (not service or i["service"] == service)
        and (not since or i["date"] >= since)
        and (not severity or i["severity"] == severity)
        and (not root_cause_category or root_cause_category.lower() in i["root_cause_category"].lower())
    ]


@mcp.tool()
def create_incident(title: str, service: str, severity: str) -> dict:
    """Create a new incident record. State-changing: the assistant requires human approval before calling this."""
    if severity not in {"SEV1", "SEV2", "SEV3"}:
        raise ValueError("severity must be SEV1, SEV2 or SEV3")
    created = json.loads(CREATED_PATH.read_text(encoding="utf-8")) if CREATED_PATH.exists() else []
    record = {
        "id": f"INC-NEW-{len(created) + 1:03d}", "date": date.today().isoformat(), "title": title[:200],
        "service": service, "severity": severity, "root_cause_category": "Under investigation", "status": "open",
    }
    created.append(record)
    CREATED_PATH.parent.mkdir(parents=True, exist_ok=True)
    CREATED_PATH.write_text(json.dumps(created, indent=2), encoding="utf-8")
    return record


if __name__ == "__main__":
    mcp.run()
