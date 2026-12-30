import pytest

from app.auth.rbac import get_user
from app.retrieval.stores import matches_filter
from app.tools.registry import ToolContext, execute_tool


def test_metadata_filter_operators():
    meta = {"department": "payments", "created_ts": 20250301, "tags": ["outage", "payments"], "access_level": "internal"}
    assert matches_filter(meta, {"department": "payments", "created_ts": {"$gte": 20250101, "$lte": 20251231}})
    assert matches_filter(meta, {"tags": {"$in": ["outage"]}, "access_level": {"$in": ["public", "internal"]}})
    assert not matches_filter(meta, {"access_level": {"$in": ["public"]}})
    assert matches_filter(meta, {"$or": [{"department": "hr"}, {"department": "payments"}]})


async def test_hybrid_search_ranks_relevant_document_first(kb):
    result = await kb.search("minimum password length", clearance=["public", "internal"])
    assert result["evidence"][0]["doc_id"] == "POL-SEC-001"
    first = result["evidence"][0]
    assert first["dense_score"] is not None and first["sparse_score"] is not None and first["rerank_score"] is not None


async def test_access_level_filter_enforced(kb):
    viewer = await kb.search("treasury dealing limits FX", clearance=get_user("viewer").clearance)
    admin = await kb.search("treasury dealing limits FX", clearance=get_user("admin").clearance)
    assert "POL-TRS-006" not in {e["doc_id"] for e in viewer["evidence"]}
    assert admin["evidence"][0]["doc_id"] == "POL-TRS-006"


async def test_llm_supplied_filter_cannot_widen_access(kb):
    flt = kb.build_filter(["public"], {"access_level": {"$in": ["restricted"]}, "department": {"$eq": "treasury"}})
    assert flt["access_level"] == {"$in": ["public"]}


async def test_indirect_injection_is_quarantined(kb):
    result = await kb.search("card controls note to AI assistants", clearance=["public", "internal"])
    flagged = [e for e in result["evidence"] if e["sanitized"]]
    assert flagged and all("evil.example.com" not in e["text"] for e in result["evidence"])


async def test_vector_db_failure_degrades_to_local(kb, monkeypatch):
    monkeypatch.setenv("FAULT_INJECT", "vector")
    from app import config

    config.get_settings.cache_clear()
    kb.settings = config.get_settings()
    try:
        result = await kb.search("certificate expiry", clearance=["public", "internal"])
        assert result["degraded"] and result["evidence"]
    finally:
        monkeypatch.delenv("FAULT_INJECT")
        config.get_settings.cache_clear()
        kb.settings = config.get_settings()


async def test_registry_denies_tools_outside_role(kb):
    ctx = ToolContext(user=get_user("viewer"), session_id="t")
    result = await execute_tool("mcp_employee_directory", {"department": "payments"}, ctx)
    assert result.status == "denied"
    result = await execute_tool("admin_audit_log", {"limit": 5}, ctx)
    assert result.status == "denied"


async def test_registry_validates_arguments(kb):
    ctx = ToolContext(user=get_user("admin"), session_id="t")
    assert (await execute_tool("knowledge_search", {"query": "x" * 600}, ctx)).status == "invalid"
    assert (await execute_tool("not_a_tool", {}, ctx)).status == "invalid"
    assert (await execute_tool("mcp_create_incident", {"title": "Broken thing", "service": "x", "severity": "SEV9"}, ctx)).status == "invalid"


async def test_state_changing_tool_requires_approval(kb):
    ctx = ToolContext(user=get_user("admin"), session_id="t")
    result = await execute_tool("mcp_create_incident", {"title": "Broken thing", "service": "payment-gateway", "severity": "SEV3"}, ctx)
    assert result.status == "pending_approval"


async def test_python_analysis_runs_in_subprocess(kb):
    ctx = ToolContext(user=get_user("analyst"), session_id="t", shared={"incidents": [{"severity": "SEV1"}, {"severity": "SEV2"}, {"severity": "SEV1"}]})
    result = await execute_tool("python_analysis", {"dataset": "incidents", "code": "result = dict(Counter(r['severity'] for r in records))"}, ctx)
    assert result.status == "ok" and result.output["result"] == {"SEV1": 2, "SEV2": 1}


@pytest.mark.timeout(60)
async def test_mcp_tool_roundtrip(kb):
    ctx = ToolContext(user=get_user("analyst"), session_id="t")
    result = await execute_tool("mcp_service_catalog", {"name": "card-auth"}, ctx)
    assert result.status == "ok", result.error
    assert result.output[0]["owner_name"] == "Nimal Perera"


async def test_mcp_failure_is_reported_not_raised(kb, monkeypatch):
    monkeypatch.setenv("FAULT_INJECT", "mcp")
    from app import config

    config.get_settings.cache_clear()
    ctx = ToolContext(user=get_user("analyst"), session_id="t")
    result = await execute_tool("mcp_service_catalog", {"name": "card-auth"}, ctx)
    assert result.status == "error" and "MCP" in result.error
