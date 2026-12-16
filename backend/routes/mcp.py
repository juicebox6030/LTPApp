"""Opt-in, session-bound LTP MCP server for trusted local MCP clients."""
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from typing import Annotated, Literal
from uuid import UUID, uuid4

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend import models
from backend.auth_deps import SESSION_COOKIE_NAME, hash_session_token, require_session
from backend.database import get_db
from backend.routes.api import create_invoice

router = APIRouter(tags=["ltp-mcp"])
PROTOCOLS = ("2025-06-18", "2025-03-26")
TTL = 900
HOMELAB_TTL = 90 * 24 * 60 * 60
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def config():
    allowed = {v.strip().lower() for v in os.getenv("LTP_MCP_ALLOWED_EMAILS", "").split(",") if v.strip()}
    if os.getenv("LTP_MCP_ENABLED") != "1" or not allowed:
        raise HTTPException(404)
    try:
        key = Fernet(os.environ["LTP_MCP_TOKEN_KEY"].encode())
    except (KeyError, ValueError):
        raise HTTPException(503, "MCP credentials are not configured")
    return key, allowed


def permitted(user, allowed):
    return user.role == "admin" and user.email.lower() in allowed


@router.get("/mcp/connect")
async def connect(user: models.User = Depends(require_session)):
    _, allowed = config()
    if not permitted(user, allowed):
        raise HTTPException(403)
    return HTMLResponse(
        '<!doctype html><title>LTP MCP</title><h1>Connect a local LTP MCP client</h1>'
        '<p>Only enter this short-lived token into your trusted MCP client. Do not paste it into chat.</p>'
        '<form method="post" action="/api/mcp/token"><button type="submit">Generate a 15-minute token</button></form>',
        + ('<form method="post" action="/api/mcp/homelab-token"><button type="submit">Generate a 90-day read-only HomeLab token</button></form>'
           if os.getenv("LTP_MCP_HOMELAB_ENABLED") == "1" else ""),
        headers=NO_STORE,
    )


@router.post("/api/mcp/token")
async def mint(request: Request, user: models.User = Depends(require_session)):
    key, allowed = config()
    if not permitted(user, allowed):
        raise HTTPException(403)
    origin = request.headers.get("origin")
    expected = os.getenv("LTP_MCP_APP_ORIGIN")
    if not expected or origin != expected:
        raise HTTPException(403, "Use the configured LTP app origin")
    cookie = request.cookies[SESSION_COOKIE_NAME]
    value = key.encrypt(json.dumps({"purpose":"ltp-mcp-v1","sid":hash_session_token(cookie),
                                    "draft":os.getenv("LTP_MCP_DRAFT_WRITES") == "1"}).encode()).decode()
    return JSONResponse({"token":value,"expires_in":TTL}, headers=NO_STORE)


def homelab_config():
    if os.getenv("LTP_MCP_HOMELAB_ENABLED") != "1":
        raise HTTPException(404)
    origin = os.getenv("LTP_MCP_APP_ORIGIN", "")
    try:
        if (not origin.startswith("https://") or "/" in origin[8:] or
                "?" in origin or "#" in origin or "@" in origin):
            raise ValueError
        raw = os.environ["LTP_MCP_HOMELAB_KEY"]
        if raw == os.environ.get("LTP_MCP_TOKEN_KEY"):
            raise ValueError
        return Fernet(raw.encode()), origin + "/mcp"
    except (KeyError, ValueError):
        raise HTTPException(503, "HomeLab MCP is not configured")


@router.post("/api/mcp/homelab-token")
async def mint_homelab(request: Request, user: models.User = Depends(require_session)):
    _, allowed = config()
    if not permitted(user, allowed):
        raise HTTPException(403)
    key, audience = homelab_config()
    if request.headers.get("origin") != os.getenv("LTP_MCP_APP_ORIGIN"):
        raise HTTPException(403, "Use the configured LTP app origin")
    grant_id = uuid4().hex
    claims = {"purpose": "ltp-homelab-mcp-read-v1", "aud": audience,
              "uid": user.id, "email": user.email.lower(), "grant": grant_id}
    bearer = "ltph1." + key.encrypt(json.dumps(claims).encode()).decode()
    return JSONResponse({"token": bearer, "grant_id": grant_id,
                         "expires_in": HOMELAB_TTL, "scope": "read-only"}, headers=NO_STORE)


async def homelab_actor(token, db, allowed, deny):
    key, audience = homelab_config()
    try:
        claims = json.loads(key.decrypt(token.encode(), ttl=HOMELAB_TTL))
        if (claims["purpose"] != "ltp-homelab-mcp-read-v1" or
                claims["aud"] != audience):
            raise deny
        grant = claims["grant"]
        revoked = {v.strip() for v in os.getenv("LTP_MCP_HOMELAB_REVOKED_IDS", "").split(",")}
        if grant in revoked:
            raise deny
        user_id, email = claims["uid"], claims["email"]
    except (InvalidToken, ValueError, KeyError, TypeError):
        raise deny
    user = await db.get(models.User, user_id)
    if not user or not permitted(user, allowed) or user.email.lower() != email:
        raise deny
    return user, False


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def actor(request, db):
    key, allowed = config()
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    deny = HTTPException(401, "A current LTP MCP token is required", headers={"WWW-Authenticate":"Bearer"})
    if scheme.lower() != "bearer" or not token or len(token) > 2048:
        raise deny
    if token.startswith("ltph1."):
        return await homelab_actor(token[6:], db, allowed, deny)
    try:
        claims = json.loads(key.decrypt(token.encode(), ttl=TTL))
        if claims["purpose"] != "ltp-mcp-v1":
            raise deny
        sid = claims["sid"]
    except (InvalidToken, ValueError, KeyError, TypeError):
        raise deny
    row = (await db.execute(select(models.Session, models.User)
        .join(models.User, models.Session.user_id == models.User.id)
        .where(models.Session.id == sid))).first()
    if not row:
        raise deny
    session, user = row
    now = datetime.now(timezone.utc)
    if utc(session.expires_at) <= now or (session.last_used_at and
            now - utc(session.last_used_at) > timedelta(days=30)):
        raise deny
    if not permitted(user, allowed):
        raise HTTPException(403)
    return user, claims.get("draft") is True


class Line(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_id: Annotated[int, Field(gt=0, strict=True)]
    description: Annotated[str, Field(min_length=1, max_length=200)]
    unit_cents: Annotated[int, Field(gt=0, le=1_000_000, strict=True)]
    quantity: Annotated[int, Field(gt=0, le=100, strict=True)] = 1
    rate_type: Literal["day", "half", "hourly", "ot"] = "hourly"


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    contact_id: Annotated[int, Field(gt=0, strict=True)]
    title: Annotated[str, Field(min_length=1, max_length=180)]
    request_id: UUID
    lines: Annotated[list[Line], Field(min_length=1, max_length=12)]


def draft_payload(args, notes, now):
    def line(x, i):
        return {"id":f"mcp-{args.request_id}-{i}","type":"service","serviceId":x.service_id,
                "name":x.description,"qty":x.quantity,"unitPrice":x.unit_cents / 100,
                "adjustedPrice":x.unit_cents / 100,"rateType":x.rate_type}
    return {"clientType":"contact","clientContactId":args.contact_id,"customName":args.title,
            "status":"draft","invoiceDate":now,"notes":notes,"sections":[
            {"id":f"mcp-{args.request_id}","label":"Lighting services",
             "items":[line(item,i) for i,item in enumerate(args.lines)]}]}


async def save_draft(args, db, user):
    if os.getenv("LTP_MCP_DRAFT_WRITES") != "1":
        raise ValueError("Draft writes are disabled")
    if db.get_bind().dialect.name != "postgresql":
        raise ValueError("Draft writes require PostgreSQL idempotency locking")
    if (await db.get(models.Contact, args.contact_id)) is None:
        raise ValueError("Contact not found")
    for svc in {line.service_id for line in args.lines}:
        if (await db.get(models.Service, svc)) is None:
            raise ValueError("Labor service not found")
    canonical = json.dumps(args.model_dump(mode="json",exclude={"request_id"}),sort_keys=True)
    marker = f"LTP MCP draft {args.request_id}"
    fingerprint = hashlib.sha256(canonical.encode()).hexdigest()
    notes = f"{marker} {fingerprint}"
    lock_id = int.from_bytes(args.request_id.bytes[:8], "big", signed=True)
    await db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id":lock_id})
    old = (await db.execute(select(models.Invoice).where(models.Invoice.notes.like(marker + " %")))).scalar_one_or_none()
    if old:
        if old.notes != notes or old.status != "draft":
            raise ValueError("Request ID was used for another or non-draft invoice")
        return {"id":old.id,"status":"draft","existing":True}
    record = await create_invoice(draft_payload(args,notes,date.today().isoformat()), db, user)
    return {"id":record["id"],"status":"draft","existing":False}


def completion(value=None, error=None):
    return {"content":[{"type":"text","text":error or json.dumps(value)}],"isError":bool(error)}


def rpc(mid, result=None, error=None):
    body = {"jsonrpc":"2.0","id":mid}
    body["error" if error else "result"] = error or result
    return JSONResponse(body, headers=NO_STORE)


@router.post("/mcp")
async def dispatch(request: Request, db: AsyncSession = Depends(get_db)):
    user, can_draft = await actor(request, db)
    actual = request.headers.get("origin")
    if actual and actual != os.getenv("LTP_MCP_APP_ORIGIN"):
        raise HTTPException(403, "Untrusted Origin")
    protocol = request.headers.get("mcp-protocol-version")
    if protocol and protocol not in PROTOCOLS:
        raise HTTPException(400, "Unsupported MCP-Protocol-Version")
    try:
        msg = await request.json()
    except ValueError:
        return rpc(None,error={"code":-32700,"message":"Parse error"})
    if not isinstance(msg,dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"),str):
        return rpc(None,error={"code":-32600,"message":"Invalid Request"})
    method, mid = msg["method"], msg.get("id")
    params = msg.get("params") or {}
    if not isinstance(params,dict):
        return rpc(mid,error={"code":-32602,"message":"Invalid params"})
    if "id" not in msg:
        return Response(status_code=202,headers=NO_STORE)
    if method == "initialize":
        version = params.get("protocolVersion")
        return rpc(mid,{"protocolVersion":version if version in PROTOCOLS else PROTOCOLS[0],
            "capabilities":{"tools":{}},"serverInfo":{"name":"ltp-app","version":"0.1.0"}})
    if method == "ping":
        return rpc(mid,{})
    if method == "tools/list":
        tools=[{"name":"ltp_identity","description":"Verify LTP account identity",
                "inputSchema":{"type":"object","additionalProperties":False},
                "annotations":{"readOnlyHint":True}}]
        tools.extend([{"name":"ltp_find_contact","description":"Find a contact by exact email",
            "inputSchema":{"type":"object","properties":{"email":{"type":"string"}},"required":["email"],"additionalProperties":False},
            "annotations":{"readOnlyHint":True}},
            {"name":"ltp_find_labor_service","description":"Find a labor service by exact role code",
            "inputSchema":{"type":"object","properties":{"role":{"type":"string"}},"required":["role"],"additionalProperties":False},
            "annotations":{"readOnlyHint":True}}])
        if can_draft and os.getenv("LTP_MCP_DRAFT_WRITES") == "1":
            tools.append({"name":"ltp_save_labor_invoice_draft","description":
                "Save an unsent labor-only LTP invoice draft; never emails or syncs.",
                "inputSchema":Draft.model_json_schema(),"annotations":
                {"destructiveHint":False,"idempotentHint":False,"openWorldHint":False}})
        return rpc(mid,{"tools":tools})
    if method == "tools/call":
        try:
            name = params.get("name")
            args = params.get("arguments",{})
            if name == "ltp_identity" and args == {}:
                return rpc(mid,completion({"user_id":user.id,"email":user.email}))
            if isinstance(args,dict) and name == "ltp_find_contact" and set(args) == {"email"}:
                v = args["email"]
                if not isinstance(v,str) or len(v) > 254 or "@" not in v:
                    raise ValueError("Provide an exact email")
                rows = (await db.execute(select(models.Contact).where(
                    func.lower(models.Contact.email) == v.lower().strip()).limit(5))).scalars().all()
                return rpc(mid,completion([{"id":r.id,"first_name":r.first_name,"last_name":r.last_name} for r in rows]))
            if isinstance(args,dict) and name == "ltp_find_labor_service" and set(args) == {"role"}:
                v = args["role"]
                if not isinstance(v,str) or not v.strip() or len(v) > 20:
                    raise ValueError("Provide an exact role code")
                rows = (await db.execute(select(models.Service).where(
                    func.lower(models.Service.role) == v.lower().strip()).limit(5))).scalars().all()
                return rpc(mid,completion([{"id":r.id,"role":r.role,"description":r.description} for r in rows]))
            if name == "ltp_save_labor_invoice_draft" and can_draft:
                return rpc(mid,completion(await save_draft(Draft.model_validate(args),db,user)))
        except ValidationError:
            return rpc(mid,completion(error="Invalid tool arguments"))
        except ValueError as exc:
            return rpc(mid,completion(error=str(exc)))
        return rpc(mid,completion(error="Unsupported tool or arguments"))
    return rpc(mid,error={"code":-32601,"message":"Method not found"})


@router.get("/mcp")
async def no_stream(request: Request, db: AsyncSession = Depends(get_db)):
    await actor(request, db)
    return Response(status_code=405, headers={"Allow":"POST","Cache-Control":"no-store"})
