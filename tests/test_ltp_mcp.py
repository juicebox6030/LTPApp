from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from backend.routes import mcp


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(mcp.router)
    app.dependency_overrides[mcp.get_db] = lambda: None
    monkeypatch.delenv("LTP_MCP_DRAFT_WRITES", raising=False)
    return TestClient(app)


def call(client, method, params=None, headers=None):
    return client.post("/mcp", json={"jsonrpc":"2.0","id":1,"method":method,"params":params or {}}, headers=headers)


def test_disabled_by_default(client, monkeypatch):
    monkeypatch.delenv("LTP_MCP_ENABLED", raising=False)
    assert call(client, "tools/list").status_code == 404


def test_no_draft_tool_when_unscoped_and_deny_cross_origin(client, monkeypatch):
    async def actor(*_):
        return SimpleNamespace(id=1, email="example@example.com"), False
    monkeypatch.setattr(mcp, "actor", actor)
    monkeypatch.setenv("LTP_MCP_DRAFT_WRITES", "1")
    monkeypatch.setenv("LTP_MCP_APP_ORIGIN", "https://ltp.example.com")
    assert call(client, "initialize", {"protocolVersion":"2025-06-18"}).json()["result"]["protocolVersion"] == "2025-06-18"
    names = {t["name"] for t in call(client, "tools/list").json()["result"]["tools"]}
    assert names == {"ltp_identity", "ltp_find_contact", "ltp_find_labor_service"}
    assert call(client, "tools/list", headers={"Origin":"https://untrusted.example"}).status_code == 403
    result = call(client, "tools/call", {"name":"ltp_save_labor_invoice_draft"}).json()["result"]
    assert result["isError"]


def test_invoice_payload_cannot_add_equipment_or_sent_state():
    args = mcp.Draft(contact_id=1, title="Lighting", request_id=uuid4(), lines=[
        {"service_id":2,"description":"Five-hour package","unit_cents":62500,"rate_type":"half"},
        {"service_id":2,"description":"Extra hour","unit_cents":6250},
    ])
    result = mcp.draft_payload(args,"test-marker","2026-12-15")
    assert result["status"] == "draft"
    items = result["sections"][0]["items"]
    assert [x["type"] for x in items] == ["service","service"]
    assert sum(x["adjustedPrice"] * x["qty"] for x in items) == 687.50
    with pytest.raises(mcp.ValidationError):
        mcp.Draft(contact_id=1,title="Lighting",request_id=uuid4(),lines=args.lines,status="sent")
