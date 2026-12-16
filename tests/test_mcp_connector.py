"""Claude connector — OAuth sign-in (backend/mcp_auth.py) + the read tools of
/mcp (backend/mcp_server.py). The edit tools: tests/test_mcp_writes.py.

Covers:
  - the master switch: every public connector route 404s while
    LTP_MCP_ENABLED is unset
  - discovery metadata, and the 401 challenge that points claude.ai at it
  - Dynamic Client Registration refuses any redirect URI but the allowlist
  - consent: no session → Google sign-in with a return path; a member is
    refused; an admin sees the page (scriptless CSP whose form-action admits
    the claude.ai callback) and Approve returns code + state; Deny returns
    access_denied; a missing/replayed consent nonce is refused
  - token exchange: PKCE enforced, a code works once, refresh rotates, a
    replayed refresh token revokes the whole connection
  - revocation from Settings, and demoting the approving admin, both cut
    access on the next call
  - tools: totals match the PDF math, invoice balance/overdue, schedule window
    and filters, crew requests — and the redaction list (no share tokens, no
    crew request tokens, no respondent IP / user agent)
  - reading crew requests does NOT run the heal-on-read the Labor tab does
  - `next` after Google sign-in is honoured only for /oauth/authorize
"""
import base64
import hashlib
import os
import sys
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet

os.environ.setdefault("LTP_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ.setdefault("LTP_OAUTH_REDIRECT_URI", "https://ltp.example.com/auth/callback")
os.environ.setdefault("LTP_SESSION_SECRET", "test-session-secret-" + "x" * 40)
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_test_mcp.db")

_here = os.path.dirname(os.path.abspath(__file__))
_root = os.path.dirname(_here)
if _root not in sys.path:
    sys.path.insert(0, _root)

from backend import models  # noqa: E402
from backend.auth_deps import hash_session_token  # noqa: E402

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
CODEX_CALLBACK = "http://127.0.0.1:17654/callback"

ADMIN_TOK = "mcp-admin-session-token-" + "a" * 20
MEMBER_TOK = "mcp-member-session-token-" + "m" * 20
DEMOTE_TOK = "mcp-demote-session-token-" + "d" * 20

CO = 16001
CLIENT_PERSON = 16101
CREW_A = 16102
CREW_B = 16103
SVC = 16201
PROJ = 16301
PROJ_FAR = 16302
QUOTE = 16401
INV_OPEN = 16501
INV_PAID = 16502
REQ_OK = 16601
REQ_ORPHAN = 16602

TODAY = date.today()
D1 = (TODAY + timedelta(days=3)).isoformat()
D2 = (TODAY + timedelta(days=4)).isoformat()
FAR = (TODAY + timedelta(days=90)).isoformat()

_client = None
_seeded = False


def _setup():
    global _client, _seeded
    if _client is None:
        from fastapi.testclient import TestClient
        from backend.main import app
        # https so the Secure session cookie (consent nonce) round-trips.
        _client = TestClient(app, base_url="https://testserver")
        _client.__enter__()
    if not _seeded:
        import asyncio
        from backend.database import async_session

        async def seed():
            async with async_session() as db:
                now = datetime.now(timezone.utc)
                admin = models.User(google_sub="mcp-admin", email="mcp-admin@biz.com", name="MCP Admin", role="admin")
                member = models.User(google_sub="mcp-member", email="mcp-member@biz.com", name="MCP Member", role="member")
                demote = models.User(google_sub="mcp-demote", email="mcp-demote@biz.com", name="MCP Demote", role="admin")
                db.add_all([admin, member, demote])
                await db.flush()
                for tok, u in ((ADMIN_TOK, admin), (MEMBER_TOK, member), (DEMOTE_TOK, demote)):
                    db.add(models.Session(id=hash_session_token(tok), user_id=u.id,
                                          expires_at=now + timedelta(days=7)))
                db.add(models.Company(id=CO, name="Allen ISD Fine Arts", is_client=True))
                db.add(models.Contact(id=CLIENT_PERSON, first_name="Russell", last_name="Client", company_ids=[CO]))
                db.add(models.Contact(id=CREW_A, first_name="Julian", last_name="Crew", is_crew=True,
                                      email="julian@crew.com"))
                db.add(models.Contact(id=CREW_B, first_name="Dexter", last_name="Crew", is_crew=True))
                db.add(models.Service(id=SVC, role="L1", description="Lead Lighting Tech"))
                # Flush parents before children: with no relationship() between
                # these models the unit of work won't order inserts by foreign
                # key, and the combined suite runs with FK checks on.
                await db.flush()
                db.add(models.Project(id=PROJ, name="Allen Choir Concert", company_id=CO, status="upcoming",
                                      start_date=D1, end_date=D2, venue="Allen PAC",
                                      schedule=[
                                          {"id": "mcp-s1", "title": "Load In", "date": D1, "time": "08:00",
                                           "endTime": "16:00", "positions": [
                                               {"id": "mcp-p1", "serviceId": SVC, "crewId": CREW_A, "status": "confirmed"},
                                               {"id": "mcp-p2", "role": "Stagehand", "crewId": None, "status": "open"},
                                           ]},
                                          {"id": "mcp-s2", "title": "Show", "date": D2, "time": "17:00",
                                           "endTime": "22:00", "positions": [
                                               {"id": "mcp-p3", "serviceId": SVC, "crewId": CREW_B, "status": "requested"},
                                           ]},
                                      ],
                                      fixed_positions=[{"id": "mcp-f1", "role": "LD", "crewId": CREW_A,
                                                        "status": "confirmed", "fee": 900, "note": "Design"}]))
                db.add(models.Project(id=PROJ_FAR, name="Spring Gala", company_id=CO, status="upcoming",
                                      start_date=FAR, end_date=FAR, schedule=[
                                          {"id": "mcp-s9", "title": "Show", "date": FAR, "positions": [
                                              {"id": "mcp-p9", "serviceId": SVC, "crewId": CREW_A, "status": "open"}]}]))
                await db.flush()
                db.add(models.Quote(
                    id=QUOTE, client_type="company", company_id=CO, project_id=PROJ, status="sent",
                    sent_date=TODAY.isoformat(), share_token="mcp-quote-share-token-secret",
                    global_discount={"type": "percent", "value": 10},
                    sections=[{"label": "Lighting", "items": [
                        {"name": "Moving light", "qty": 4, "unitPrice": 100, "cost": 20},
                        {"name": "Console", "qty": 1, "unitPrice": 300, "adjustedPrice": 250},
                        {"type": "note", "text": "Power by venue"},
                    ]}],
                    activity=[{"id": "a1", "date": TODAY.isoformat(), "type": "client_viewed",
                               "message": "Client opened the quote", "ip": "203.0.113.9", "ua": "Mozilla/5.0"}]))
                db.add(models.Invoice(
                    id=INV_OPEN, client_type="company", company_id=CO, project_id=PROJ, status="sent",
                    invoice_date="2026-01-05", due_date=(TODAY - timedelta(days=5)).isoformat(),
                    share_token="mcp-invoice-share-token-secret", qb_tax_total=8.25, qb_balance=58.25,
                    sections=[{"label": "Labor", "items": [{"name": "L1 day", "qty": 1, "unitPrice": 100}]}],
                    payments=[{"id": 1, "date": TODAY.isoformat(), "amount": 50, "method": "check",
                               "reference": "1042"}]))
                db.add(models.Invoice(
                    id=INV_PAID, client_type="company", company_id=CO, project_id=PROJ_FAR, status="paid",
                    invoice_date="2026-01-06", due_date="2026-01-20", share_token="mcp-invoice-share-token-2",
                    sections=[{"label": "Labor", "items": [{"name": "L1 day", "qty": 1, "unitPrice": 200}]}],
                    payments=[{"id": 1, "date": "2026-01-10", "amount": 200, "method": "ach"}]))
                db.add(models.CrewRequest(id=REQ_OK, token="mcp-crew-request-token-secret-1", project_id=PROJ,
                                          contact_id=CREW_B, position_ids=["mcp-p3"], status="pending",
                                          respondent_ip="198.51.100.7", respondent_ua="iPhone"))
                # Points at a position that no longer exists: the producer list
                # endpoint would auto-withdraw it. The connector must not.
                db.add(models.CrewRequest(id=REQ_ORPHAN, token="mcp-crew-request-token-secret-2", project_id=PROJ,
                                          contact_id=CREW_A, position_ids=["mcp-gone"], status="pending"))
                await db.commit()

        asyncio.run(seed())
        _seeded = True
    return _client


@pytest.fixture
def client(monkeypatch):
    from backend import rate_limit
    monkeypatch.setattr(rate_limit, "_state", rate_limit._RateLimitState())
    monkeypatch.setenv("LTP_MCP_ENABLED", "1")
    monkeypatch.delenv("LTP_MCP_REDIRECT_URIS", raising=False)
    c = _setup()
    c.cookies.clear()
    yield c
    c.cookies.clear()


def _origin():
    from backend import mcp_auth
    return mcp_auth.origin()


def _pkce():
    verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _register(c):
    r = c.post("/oauth/register", json={"client_name": "Claude", "redirect_uris": [CALLBACK]})
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def _authz_params(client_id, challenge, state="st-123"):
    return {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
            "scope": "ltp.read", "resource": _origin() + "/mcp"}


def _consent(c, client_id, challenge, session_tok=ADMIN_TOK, decision="approve"):
    c.cookies.set("ltp_session", session_tok)
    params = _authz_params(client_id, challenge)
    page = c.get("/oauth/authorize", params=params, follow_redirects=False)
    assert page.status_code == 200, page.text
    nonce = page.text.split('name="consent_nonce" value="')[1].split('"')[0]
    return c.post("/oauth/authorize", data={**params, "consent_nonce": nonce, "decision": decision},
                  follow_redirects=False)


def _connect(c, session_tok=ADMIN_TOK):
    """Full flow → token response dict."""
    client_id = _register(c)
    verifier, challenge = _pkce()
    r = _consent(c, client_id, challenge, session_tok)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    c.cookies.clear()
    tok = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": q["code"][0],
                                       "redirect_uri": CALLBACK, "client_id": client_id,
                                       "code_verifier": verifier})
    assert tok.status_code == 200, tok.text
    return {**tok.json(), "client_id": client_id}


def _rpc(c, token, method, params=None, msg_id=1):
    body = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        body["params"] = params
    return c.post("/mcp", json=body, headers={"Authorization": f"Bearer {token}"})


def _call(c, token, name, args=None):
    r = _rpc(c, token, "tools/call", {"name": name, "arguments": args or {}})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert res["isError"] is False, res
    return res["structuredContent"]


# ── Switch + discovery ──────────────────────────────────────────────────────

def test_everything_404s_when_switched_off(client, monkeypatch):
    monkeypatch.delenv("LTP_MCP_ENABLED")
    for method, path in (("get", "/.well-known/oauth-protected-resource"),
                         ("get", "/.well-known/oauth-authorization-server"),
                         ("get", "/oauth/authorize"), ("post", "/oauth/register"),
                         ("post", "/oauth/token"), ("post", "/mcp"), ("get", "/mcp")):
        r = getattr(client, method)(path)
        assert r.status_code == 404, (path, r.status_code)


def test_discovery_metadata(client):
    o = _origin()
    pr = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert pr["resource"] == o + "/mcp" and pr["authorization_servers"] == [o]
    asm = client.get("/.well-known/oauth-authorization-server").json()
    assert asm["issuer"] == o
    assert asm["authorization_response_iss_parameter_supported"] is True
    assert asm["token_endpoint"] == o + "/oauth/token"
    assert asm["code_challenge_methods_supported"] == ["S256"]
    assert asm["token_endpoint_auth_methods_supported"] == ["none"]


def test_mcp_without_token_challenges_with_metadata_url(client):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert r.status_code == 401
    assert 'resource_metadata="' + _origin() + '/.well-known/oauth-protected-resource/mcp"' \
        in r.headers["www-authenticate"]
    r = _rpc(client, "ltpa_not-a-real-token", "tools/list")
    assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]
    assert client.get("/mcp").status_code == 405


# ── Registration + consent ──────────────────────────────────────────────────

def test_registration_refuses_foreign_redirect(client):
    r = client.post("/oauth/register", json={"redirect_uris": ["https://evil.example/cb"]})
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"
    r = client.post("/oauth/register", json={"redirect_uris": [CALLBACK, "https://evil.example/cb"]})
    assert r.status_code == 400


@pytest.mark.parametrize("uri", [
    "http://127.0.0.1:17655/callback",
    "http://localhost:17654/callback",
    CODEX_CALLBACK + "/other",
    CODEX_CALLBACK + "?other=1",
])
def test_codex_rejects_mismatched_callbacks(client, uri):
    registration = client.post("/oauth/register", json={"redirect_uris": [CODEX_CALLBACK, uri]})
    assert registration.status_code == 400
    assert registration.json()["error"] == "invalid_redirect_uri"

    registration = client.post("/oauth/register", json={"redirect_uris": [CODEX_CALLBACK]})
    assert registration.status_code == 201
    _, challenge = _pkce()
    params = {**_authz_params(registration.json()["client_id"], challenge), "redirect_uri": uri}
    response = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert response.status_code == 400
    assert "location" not in response.headers


def test_codex_approves_and_exchanges_code_for_exact_callback(client):
    registration = client.post("/oauth/register", json={
        "client_name": "Codex", "redirect_uris": [CODEX_CALLBACK], "token_endpoint_auth_method": "none",
    })
    assert registration.status_code == 201
    assert registration.json()["redirect_uris"] == [CODEX_CALLBACK]
    client_id = registration.json()["client_id"]
    verifier, challenge = _pkce()
    params = {**_authz_params(client_id, challenge), "redirect_uri": CODEX_CALLBACK}
    client.cookies.set("ltp_session", ADMIN_TOK)
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200
    assert "form-action 'self' http://127.0.0.1:17654" in page.headers["content-security-policy"]
    nonce = page.text.split('name="consent_nonce" value="')[1].split('"')[0]
    approved = client.post("/oauth/authorize", data={**params, "consent_nonce": nonce, "decision": "approve"},
                           follow_redirects=False)
    assert approved.status_code == 302
    callback, query = approved.headers["location"].split("?", 1)
    assert callback == CODEX_CALLBACK
    returned = parse_qs(query)
    assert returned["iss"] == [_origin()]
    assert returned["state"] == [params["state"]]

    token_params = {"grant_type": "authorization_code", "code": returned["code"][0],
                    "client_id": client_id, "code_verifier": verifier}
    wrong = client.post("/oauth/token", data={**token_params, "redirect_uri": CALLBACK})
    assert wrong.status_code == 400 and wrong.json()["error"] == "invalid_grant"
    token = client.post("/oauth/token", data={**token_params, "redirect_uri": CODEX_CALLBACK})
    assert token.status_code == 200
    assert token.json()["scope"] == "ltp.read"


def test_consent_requires_signin_then_admin(client):
    client_id = _register(client)
    _, challenge = _pkce()
    params = _authz_params(client_id, challenge)
    r = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert r.status_code == 302
    loc = urlparse(r.headers["location"])
    assert loc.path == "/auth/login"
    assert parse_qs(loc.query)["next"][0].startswith("/oauth/authorize?")

    client.cookies.set("ltp_session", MEMBER_TOK)
    r = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert r.status_code == 403

    client.cookies.set("ltp_session", ADMIN_TOK)
    r = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert "form-action 'self' https://claude.ai" in csp and "script-src" not in csp
    assert "Connect to LTPApp?" in r.text
    assert "<strong>Claude</strong> is asking to connect" in r.text


def test_consent_rejects_unknown_redirect_without_bouncing(client):
    client_id = _register(client)
    _, challenge = _pkce()
    client.cookies.set("ltp_session", ADMIN_TOK)
    params = {**_authz_params(client_id, challenge), "redirect_uri": "https://evil.example/cb"}
    r = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert r.status_code == 400 and "location" not in r.headers


def test_consent_requires_pkce(client):
    client_id = _register(client)
    client.cookies.set("ltp_session", ADMIN_TOK)
    params = {**_authz_params(client_id, "x"), "code_challenge_method": "plain"}
    r = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["error"] == ["invalid_request"] and q["iss"] == [_origin()]


def test_deny_and_nonce(client):
    client_id = _register(client)
    _, challenge = _pkce()
    r = _consent(client, client_id, challenge, decision="deny")
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["error"] == ["access_denied"] and q["state"] == ["st-123"]
    assert q["iss"] == [_origin()]

    params = _authz_params(client_id, challenge)
    r = client.post("/oauth/authorize", data={**params, "consent_nonce": "forged", "decision": "approve"},
                    follow_redirects=False)
    assert r.status_code == 400


# ── Tokens ──────────────────────────────────────────────────────────────────

def test_code_pkce_and_single_use(client):
    client_id = _register(client)
    verifier, challenge = _pkce()
    r = _consent(client, client_id, challenge)
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["state"] == ["st-123"]
    code = q["code"][0]
    client.cookies.clear()
    base = {"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK, "client_id": client_id}
    bad = client.post("/oauth/token", data={**base, "code_verifier": "wrong-verifier"})
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"
    good = client.post("/oauth/token", data={**base, "code_verifier": verifier})
    assert good.status_code == 200
    body = good.json()
    assert body["token_type"] == "Bearer" and body["scope"] == "ltp.read"
    assert body["access_token"].startswith("ltpa_") and body["refresh_token"].startswith("ltpr_")
    again = client.post("/oauth/token", data={**base, "code_verifier": verifier})
    assert again.status_code == 400


def test_refresh_rotation_and_replay_revokes(client):
    t = _connect(client)
    r1 = client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                           "client_id": t["client_id"]})
    assert r1.status_code == 200
    new = r1.json()
    assert _rpc(client, new["access_token"], "ping").status_code == 200
    # The rotated-out token comes back: treat as theft, end the connection.
    replay = client.post("/oauth/token", data={"grant_type": "refresh_token",
                                               "refresh_token": t["refresh_token"], "client_id": t["client_id"]})
    assert replay.status_code == 400
    assert _rpc(client, new["access_token"], "ping").status_code == 401
    after = client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": new["refresh_token"],
                                              "client_id": t["client_id"]})
    assert after.status_code == 400


def test_revoke_from_settings(client):
    t = _connect(client)
    assert _rpc(client, t["access_token"], "ping").status_code == 200
    client.cookies.set("ltp_session", ADMIN_TOK)
    st = client.get("/api/mcp/status").json()
    assert st["enabled"] is True and st["connectorUrl"] == _origin() + "/mcp"
    gid = st["connections"][0]["id"]
    assert client.post(f"/api/mcp/grants/{gid}/revoke").status_code == 200
    assert gid not in [g["id"] for g in client.get("/api/mcp/status").json()["connections"]]
    client.cookies.set("ltp_session", MEMBER_TOK)
    assert client.get("/api/mcp/status").status_code == 403
    client.cookies.clear()
    assert _rpc(client, t["access_token"], "ping").status_code == 401


def test_demoted_admin_loses_access(client):
    import asyncio
    from sqlalchemy import update
    from backend.database import async_session
    t = _connect(client, session_tok=DEMOTE_TOK)
    assert _rpc(client, t["access_token"], "ping").status_code == 200

    async def demote():
        async with async_session() as db:
            await db.execute(update(models.User).where(models.User.google_sub == "mcp-demote").values(role="member"))
            await db.commit()
    asyncio.run(demote())
    assert _rpc(client, t["access_token"], "ping").status_code == 401


# ── Protocol + tools ────────────────────────────────────────────────────────

def test_initialize_and_tools_list(client):
    t = _connect(client)["access_token"]
    r = _rpc(client, t, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "0"}})
    res = r.json()["result"]
    assert res["protocolVersion"] == "2025-06-18" and "tools" in res["capabilities"]
    n = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers={"Authorization": f"Bearer {t}"})
    assert n.status_code == 202
    tools = _rpc(client, t, "tools/list").json()["result"]["tools"]
    reads = {x["name"] for x in tools if x["annotations"]["readOnlyHint"] is True}
    assert reads == {"list_projects", "list_quotes", "get_quote", "list_invoices", "get_invoice",
                     "get_crew_schedule", "list_crew_requests", "search_catalog", "find_people"}
    # The edit tools (backend/mcp_writes.py) are listed as such; tests/test_mcp_writes.py covers them.
    from backend.mcp_writes import WRITE_TOOLS
    assert {x["name"] for x in tools} - reads == set(WRITE_TOOLS)
    assert _rpc(client, t, "resources/list").json()["error"]["code"] == -32601


def test_quote_tools_totals_and_redaction(client):
    t = _connect(client)["access_token"]
    lst = _call(client, t, "list_quotes", {"search": "allen choir"})
    q = next(x for x in lst["quotes"] if x["id"] == QUOTE)
    # (4×100 + 1×250) = 650, less 10% = 585; no QuickBooks tax yet.
    assert q["total"] == 585.0 and q["client"] == "Allen ISD Fine Arts"
    full = _call(client, t, "get_quote", {"quote_id": QUOTE})
    assert full["totals"]["subtotal"] == 700.0
    assert full["totals"]["afterLineAdjustments"] == 650.0
    assert full["totals"]["discount"] == 65.0 and full["totals"]["taxCalculated"] is False
    items = full["sections"][0]["items"]
    assert items[1]["price"] == 250.0 and {k: v for k, v in items[2].items() if k != "lineId"} == {"type": "note", "text": "Power by venue"}
    blob = repr(full)
    assert "mcp-quote-share-token-secret" not in blob and "203.0.113.9" not in blob and "Mozilla" not in blob
    assert full["recentActivity"][0]["message"] == "Client opened the quote"
    err = _rpc(client, t, "tools/call", {"name": "get_quote", "arguments": {"quote_id": 999999}}).json()
    assert err["result"]["isError"] is True


def test_invoice_tools_balance_and_overdue(client):
    t = _connect(client)["access_token"]
    unpaid = _call(client, t, "list_invoices", {"unpaid_only": True, "search": "allen"})
    ids = [i["id"] for i in unpaid["invoices"]]
    assert INV_OPEN in ids and INV_PAID not in ids
    inv = next(i for i in unpaid["invoices"] if i["id"] == INV_OPEN)
    assert inv["total"] == 108.25 and inv["paid"] == 50.0 and inv["balance"] == 58.25
    assert inv["overdue"] is True and inv["quickbooksBalance"] == 58.25
    overdue = _call(client, t, "list_invoices", {"overdue_only": True})
    assert INV_OPEN in [i["id"] for i in overdue["invoices"]]
    full = _call(client, t, "get_invoice", {"invoice_id": INV_OPEN})
    assert full["payments"] == [{"date": TODAY.isoformat(), "amount": 50, "method": "check", "reference": "1042"}]
    assert "mcp-invoice-share-token-secret" not in repr(full)


def test_crew_schedule_window_and_filters(client):
    t = _connect(client)["access_token"]
    sch = _call(client, t, "get_crew_schedule", {"start_date": TODAY.isoformat(),
                                                 "end_date": (TODAY + timedelta(days=10)).isoformat(),
                                                 "project_id": PROJ})
    assert [s["title"] for s in sch["shifts"]] == ["Load In", "Show"]
    load_in = sch["shifts"][0]
    assert load_in["positions"][0]["role"] == "L1 — Lead Lighting Tech"
    assert load_in["positions"][0]["crew"] == "Julian Crew"
    flat = sch["flatRatePositions"][0]
    assert flat["role"] == "LD" and flat["fee"] == 900 and flat["bill"] == 0
    assert flat["markedComplete"] is False and "payable" not in flat
    # The far-off project falls outside the default window.
    default = _call(client, t, "get_crew_schedule", {})
    assert all(s["projectId"] != PROJ_FAR for s in default["shifts"])
    mine = _call(client, t, "get_crew_schedule", {"crew_contact_id": CREW_B, "project_id": PROJ})
    assert [s["title"] for s in mine["shifts"]] == ["Show"]
    openings = _call(client, t, "get_crew_schedule", {"open_only": True, "project_id": PROJ})
    assert [p["role"] for s in openings["shifts"] for p in s["positions"]] == ["Stagehand"]
    bad = _rpc(client, t, "tools/call", {"name": "get_crew_schedule",
                                         "arguments": {"start_date": "2026-01-01", "end_date": "2026-12-31"}})
    assert bad.json()["result"]["isError"] is True


def test_crew_requests_redacted_and_never_healed(client):
    import asyncio
    from sqlalchemy import select
    from backend.database import async_session
    t = _connect(client)["access_token"]
    res = _call(client, t, "list_crew_requests", {"project_id": PROJ})
    by_id = {r["id"]: r for r in res["requests"]}
    ok = by_id[REQ_OK]
    assert ok["crew"] == "Dexter Crew" and ok["status"] == "pending" and ok["directBook"] is False
    assert ok["shifts"][0]["date"] == D2 and ok["shifts"][0]["role"] == "L1 — Lead Lighting Tech"
    blob = repr(res)
    for secret in ("mcp-crew-request-token-secret", "198.51.100.7", "iPhone", "token"):
        assert secret not in blob

    async def status_of(rid):
        async with async_session() as db:
            return (await db.execute(select(models.CrewRequest.status)
                                     .where(models.CrewRequest.id == rid))).scalar_one()
    assert asyncio.run(status_of(REQ_ORPHAN)) == "pending"


def test_next_param_only_for_consent_page():
    from backend.routes.auth import _safe_next
    assert _safe_next("/oauth/authorize?client_id=x")
    for bad in ("https://evil.example/", "//evil.example", "/", "/api/quotes", "/oauth/authorizeX",
                "/oauth/authorize\\evil", None, "/oauth/authorize?\nx"):
        assert not _safe_next(bad), bad


def test_csrf_exempts_bearer_endpoints_but_not_consent(client):
    # claude.ai's servers may send their own Origin to the token endpoint and
    # /mcp; those carry PKCE / bearer proof, not a cookie, so they pass.
    t = _connect(client)
    foreign = {"Origin": "https://claude.ai"}
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    headers={**foreign, "Authorization": f"Bearer {t['access_token']}"})
    assert r.status_code == 200
    r = client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                          "client_id": t["client_id"]}, headers=foreign)
    assert r.status_code == 200
    # The Approve button rides the admin's cookie, so it keeps the Origin check.
    client.cookies.set("ltp_session", ADMIN_TOK)
    r = client.post("/oauth/authorize", data={"decision": "approve"}, headers={"Origin": "https://evil.example"},
                    follow_redirects=False)
    assert r.status_code == 403
