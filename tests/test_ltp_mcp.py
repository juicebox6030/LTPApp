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


def test_homelab_grant_lifecycle(client, monkeypatch):
    from cryptography.fernet import Fernet
    import json
    import time

    origin = "https://ltp.example.com"
    user = SimpleNamespace(id=17, email="admin@example.com", role="admin")
    async def current_user():
        return user
    class Database:
        async def get(self, model, value):
            assert model is mcp.models.User and value == user.id
            return user
    client.app.dependency_overrides[mcp.require_session] = current_user
    client.app.dependency_overrides[mcp.get_db] = Database
    cookie_key = Fernet.generate_key().decode()
    key = Fernet.generate_key()
    for name, value in {
        "LTP_MCP_ENABLED": "1",
        "LTP_MCP_ALLOWED_EMAILS": user.email,
        "LTP_MCP_APP_ORIGIN": origin,
        "LTP_MCP_TOKEN_KEY": cookie_key,
        "LTP_MCP_HOMELAB_KEY": key.decode(),
        "LTP_MCP_DRAFT_WRITES": "1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("LTP_MCP_HOMELAB_ENABLED", raising=False)
    enrollment = "/api/mcp/homelab-token"
    assert client.post(enrollment, headers={"Origin": origin}).status_code == 404
    monkeypatch.setenv("LTP_MCP_HOMELAB_ENABLED", "1")
    assert client.post(enrollment, headers={"Origin": "https://else.example"}).status_code == 403
    response = client.post(enrollment, headers={"Origin": origin})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    grant = response.json()
    assert grant["scope"] == "read-only"
    assert "Set-Cookie" not in response.headers
    headers = {"Authorization": "Bearer " + grant["token"]}

    assert call(client, "tools/list").status_code == 401
    assert call(client, "tools/list", headers=headers).status_code == 200
    names = {t["name"] for t in call(client, "tools/list", headers=headers).json()["result"]["tools"]}
    assert names == {"ltp_identity", "ltp_find_contact", "ltp_find_labor_service"}
    rejected = call(client, "tools/call", {"name": "ltp_save_labor_invoice_draft"}, headers=headers)
    assert rejected.json()["result"]["isError"]

    monkeypatch.setenv("LTP_MCP_HOMELAB_REVOKED_IDS", grant["grant_id"])
    assert call(client, "tools/list", headers=headers).status_code == 401
    monkeypatch.delenv("LTP_MCP_HOMELAB_REVOKED_IDS")
    user.role = "staff"
    assert call(client, "tools/list", headers=headers).status_code == 401
    assert client.post(enrollment, headers={"Origin": origin}).status_code == 403
    user.role = "admin"
    monkeypatch.setenv("LTP_MCP_ALLOWED_EMAILS", "different@example.com")
    assert call(client, "tools/list", headers=headers).status_code == 401
    monkeypatch.setenv("LTP_MCP_ALLOWED_EMAILS", user.email)
    monkeypatch.setenv("LTP_MCP_APP_ORIGIN", "https://another.example.com")
    assert call(client, "tools/list", headers=headers).status_code == 401
    monkeypatch.setenv("LTP_MCP_APP_ORIGIN", origin)

    cipher = Fernet(key)
    claims = cipher.decrypt(grant["token"].split(".", 1)[1].encode())
    assert json.loads(claims)["aud"] == origin + "/mcp"
    expired = "ltph1." + cipher.encrypt_at_time(
        claims, int(time.time()) - mcp.HOMELAB_TTL - 60
    ).decode()
    assert call(client, "tools/list", headers={"Authorization": "Bearer " + expired}).status_code == 401
