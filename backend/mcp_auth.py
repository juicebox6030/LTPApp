"""OAuth 2.1 authorization server for the LTPApp MCP connector.

claude.ai adds LTPApp as a custom connector at <origin>/mcp. The MCP
authorization spec has it discover this server, register itself, send the
admin through a consent page, and trade the resulting code for tokens:

  GET  /.well-known/oauth-protected-resource[/mcp]   RFC 9728 — "who signs me in"
  GET  /.well-known/oauth-authorization-server       RFC 8414 — endpoint map
  POST /oauth/register                               RFC 7591 — Dynamic Client Registration
  GET  /oauth/authorize                              consent page (Google sign-in first)
  POST /oauth/authorize                              Approve / Deny
  POST /oauth/token                                  code + PKCE → tokens; refresh rotation
  POST /oauth/revoke                                 RFC 7009

Admin-side, session-gated (Settings → Claude Connector):
  GET  /api/mcp/status                               on/off, connector URL, connections
  POST /api/mcp/grants/{id}/revoke                   cut one connection off

Security posture
----------------
- OFF by default. Every public route above 404s unless LTP_MCP_ENABLED is set
  (read per request, so flipping it in Railway needs no code change).
- Sign-in IS the app's Google sign-in: the consent page requires a live
  `ltp_session` belonging to an ADMIN. Allowlists (LTP_ALLOWED_DOMAIN /
  LTP_ALLOWED_EMAILS) apply unchanged because they gate that sign-in.
- Redirect targets must exactly match the allowlist. The defaults cover Claude
  and the fixed HomeLab Codex loopback callback. Authorization redirects carry
  the issuer so the client can bind the response to this server (RFC 9207).
- Public clients only: PKCE S256 is mandatory; there are no client secrets.
- Tokens are random, prefixed, and stored only as SHA-256 (like sessions).
  Access tokens live an hour; refresh tokens rotate on every use and a replayed
  one revokes its whole grant.
- Every token check re-reads the grant and the user: revoking the grant or
  demoting the user to member stops access on the next request.
- The only scope is `ltp.read`. Nothing behind /mcp writes business data.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend import models
from backend.auth_deps import get_optional_user, require_admin
from backend.database import get_db
from backend.email_compose import _app_origin
from backend.env import env_flag


SCOPE = "ltp.read"
CODE_TTL = timedelta(minutes=5)
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)
# last_used_at on a grant is refreshed at most this often (one write per window,
# not one per tool call) — same throttle idea as sessions.last_used_at.
_LAST_USED_THROTTLE = timedelta(minutes=15)

# Override with LTP_MCP_REDIRECT_URIS (comma-separated, exact match).
DEFAULT_REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "http://127.0.0.1:17654/callback",
)

_CONSENT_SESSION_KEY = "ltp_mcp_consent"


# ── Configuration ───────────────────────────────────────────────────────────

def enabled() -> bool:
    """Master switch. Read per request so Railway's variable flip takes effect
    on the next request after the redeploy, and tests can toggle it."""
    return env_flag("LTP_MCP_ENABLED")


def allowed_redirect_uris() -> list[str]:
    raw = os.environ.get("LTP_MCP_REDIRECT_URIS", "").strip()
    if not raw:
        return list(DEFAULT_REDIRECT_URIS)
    return [u.strip() for u in raw.split(",") if u.strip()]


def origin(request: Request | None = None) -> str:
    """The app's public origin. Canonical source is LTP_OAUTH_REDIRECT_URI (the
    same host Google was given); local dev without it falls back to the request."""
    o = _app_origin()
    if o:
        return o
    if request is not None:
        return str(request.base_url).rstrip("/")
    return ""


def resource_url(request: Request | None = None) -> str:
    return origin(request) + "/mcp"


def resource_metadata_url(request: Request | None = None) -> str:
    return origin(request) + "/.well-known/oauth-protected-resource/mcp"


def _require_enabled() -> None:
    if not enabled():
        raise HTTPException(status_code=404)


# ── Token helpers ───────────────────────────────────────────────────────────

def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _new_token(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite drops tzinfo on read; Postgres keeps it. Normalize to UTC-aware."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


async def _issue_pair(db: AsyncSession, grant: models.McpGrant) -> dict:
    now = _now()
    access = _new_token("ltpa_")
    refresh = _new_token("ltpr_")
    db.add(models.McpToken(token_hash=hash_token(access), kind="access", grant_id=grant.id,
                           user_id=grant.user_id, client_id=grant.client_id,
                           expires_at=now + ACCESS_TTL))
    db.add(models.McpToken(token_hash=hash_token(refresh), kind="refresh", grant_id=grant.id,
                           user_id=grant.user_id, client_id=grant.client_id,
                           expires_at=now + REFRESH_TTL))
    grant.last_used_at = now
    await db.flush()
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": int(ACCESS_TTL.total_seconds()),
        "refresh_token": refresh,
        "scope": grant.scope or SCOPE,
    }


async def _active_admin(db: AsyncSession, user_id: int | None) -> models.User | None:
    if user_id is None:
        return None
    user = (await db.execute(select(models.User).where(models.User.id == user_id))).scalar_one_or_none()
    if user is None or user.role != "admin":
        return None
    return user


async def _revoke_grant(db: AsyncSession, grant_id: int) -> None:
    await db.execute(
        update(models.McpGrant)
        .where(models.McpGrant.id == grant_id, models.McpGrant.revoked_at.is_(None))
        .values(revoked_at=_now())
    )


async def authenticate_bearer(db: AsyncSession, raw: str | None):
    """Resolve a raw access token to (grant, user), or None. Checks, in order:
    the token exists and is an unexpired access token; its grant is live; the
    grant's user still exists and is still an admin. Refreshes the grant's
    last_used_at at most once per throttle window (caller's session commits)."""
    if not raw:
        return None
    tok = (await db.execute(
        select(models.McpToken).where(models.McpToken.token_hash == hash_token(raw))
    )).scalar_one_or_none()
    now = _now()
    if (tok is None or tok.kind != "access" or tok.consumed_at is not None
            or _aware(tok.expires_at) <= now or tok.grant_id is None):
        return None
    grant = (await db.execute(
        select(models.McpGrant).where(models.McpGrant.id == tok.grant_id)
    )).scalar_one_or_none()
    if grant is None or grant.revoked_at is not None:
        return None
    user = await _active_admin(db, grant.user_id)
    if user is None:
        return None
    last = _aware(grant.last_used_at)
    if last is None or now - last > _LAST_USED_THROTTLE:
        grant.last_used_at = now
    return grant, user


# ── Discovery ───────────────────────────────────────────────────────────────

well_known_router = APIRouter(tags=["mcp-oauth"])


@well_known_router.get("/.well-known/oauth-protected-resource")
@well_known_router.get("/.well-known/oauth-protected-resource/mcp")
async def protected_resource_metadata(request: Request):
    _require_enabled()
    return JSONResponse({
        "resource": resource_url(request),
        "authorization_servers": [origin(request)],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
        "resource_name": "LTPApp",
    })


@well_known_router.get("/.well-known/oauth-authorization-server")
async def authorization_server_metadata(request: Request):
    _require_enabled()
    o = origin(request)
    return JSONResponse({
        "issuer": o,
        "authorization_response_iss_parameter_supported": True,
        "authorization_endpoint": o + "/oauth/authorize",
        "token_endpoint": o + "/oauth/token",
        "registration_endpoint": o + "/oauth/register",
        "revocation_endpoint": o + "/oauth/revoke",
        "scopes_supported": [SCOPE],
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
    })


# ── OAuth endpoints ─────────────────────────────────────────────────────────

oauth_router = APIRouter(prefix="/oauth", tags=["mcp-oauth"])


def _oauth_error(error: str, description: str = "", status: int = 400) -> JSONResponse:
    body = {"error": error}
    if description:
        body["error_description"] = description
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


async def _read_params(request: Request) -> dict:
    """Token/revoke bodies are form-encoded per RFC 6749; accept JSON too."""
    ctype = request.headers.get("content-type", "")
    if "application/json" in ctype:
        try:
            data = await request.json()
        except Exception:
            return {}
        return {k: str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    form = await request.form()
    return {k: str(v) for k, v in form.items()}


@oauth_router.post("/register")
async def register_client(request: Request, db: AsyncSession = Depends(get_db)):
    _require_enabled()
    try:
        data = await request.json()
    except Exception:
        return _oauth_error("invalid_client_metadata", "Body must be JSON.")
    if not isinstance(data, dict):
        return _oauth_error("invalid_client_metadata", "Body must be a JSON object.")
    uris = data.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
        return _oauth_error("invalid_redirect_uri", "redirect_uris is required.")
    allowed = set(allowed_redirect_uris())
    bad = [u for u in uris if u not in allowed]
    if bad:
        return _oauth_error("invalid_redirect_uri",
                            "Every redirect URI must match a configured connector callback.")
    method = data.get("token_endpoint_auth_method", "none")
    if method not in ("none", None):
        return _oauth_error("invalid_client_metadata", "Only public clients (auth method 'none') are supported.")
    name = str(data.get("client_name") or "Claude")[:120]
    client = models.McpClient(client_id="ltpc_" + secrets.token_urlsafe(18),
                              client_name=name, redirect_uris=list(dict.fromkeys(uris)))
    db.add(client)
    await db.flush()
    return JSONResponse(status_code=201, headers={"Cache-Control": "no-store"}, content={
        "client_id": client.client_id,
        "client_id_issued_at": int(_now().timestamp()),
        "client_name": client.client_name,
        "redirect_uris": client.redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": SCOPE,
    })


def _page(title: str, body_html: str, status: int = 200, form_targets: list[str] | None = None) -> HTMLResponse:
    """Minimal self-contained page. Sets its own CSP (SecurityHeadersMiddleware
    respects a route's own header): no scripts at all, and form-action widened
    to the allowed redirect origins — Chrome applies form-action to the redirect
    that follows the Approve POST, so the callback origin must be included."""
    targets = " ".join(sorted({f"{urlparse(u).scheme}://{urlparse(u).netloc}"
                               for u in (form_targets or [])}))
    csp = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
           f"form-action 'self' {targets}".rstrip() + "; frame-ancestors 'none'; base-uri 'none'")
    doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: -apple-system, system-ui, "Segoe UI", sans-serif; margin: 0; padding: 32px 16px;
         background: #f6f6f4; color: #1d1d1b; }}
  @media (prefers-color-scheme: dark) {{ body {{ background: #141414; color: #ececea; }}
    .card {{ background: #1f1f1f !important; border-color: #333 !important; }} }}
  .card {{ max-width: 460px; margin: 0 auto; background: #fff; border: 1px solid #ddd; border-radius: 10px; padding: 24px; }}
  h1 {{ font-size: 19px; margin: 0 0 12px; }}
  p, li {{ font-size: 14px; line-height: 1.5; }}
  ul {{ padding-left: 20px; }}
  .row {{ display: flex; gap: 10px; margin-top: 20px; }}
  button {{ flex: 1; font-size: 15px; padding: 10px; border-radius: 8px; border: 1px solid #888; cursor: pointer;
            background: transparent; color: inherit; }}
  button.primary {{ background: #c8a24a; border-color: #c8a24a; color: #1d1d1b; font-weight: 600; }}
  .muted {{ opacity: .7; font-size: 12px; }}
</style></head>
<body><div class="card">{body_html}</div></body></html>"""
    return HTMLResponse(doc, status_code=status, headers={
        "Content-Security-Policy": csp, "Cache-Control": "no-store",
    })


_AUTHZ_FIELDS = ("response_type", "client_id", "redirect_uri", "code_challenge",
                 "code_challenge_method", "state", "scope", "resource")


def _authorization_redirect(request: Request, p: dict, **params: str) -> RedirectResponse:
    """Send an authorization response to an already validated redirect URI."""
    params["iss"] = origin(request)
    if p.get("state"):
        params["state"] = p["state"]
    redirect_uri = p["redirect_uri"]
    sep = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(redirect_uri + sep + urlencode(params), status_code=302)


async def _validate_authz(db: AsyncSession, request: Request, p: dict):
    """Returns (client, error_response). The client_id / redirect_uri pair is
    checked FIRST and failures there render a page instead of redirecting —
    never bounce an error to a redirect URI we haven't verified."""
    client = None
    if p.get("client_id"):
        client = (await db.execute(
            select(models.McpClient).where(models.McpClient.client_id == p["client_id"])
        )).scalar_one_or_none()
    redirect_uri = p.get("redirect_uri", "")
    if (client is None or redirect_uri not in (client.redirect_uris or [])
            or redirect_uri not in allowed_redirect_uris()):
        return None, _page("Connection not recognized",
                           "<h1>Connection not recognized</h1><p>This sign-in link isn't from a "
                           "connector LTPApp knows. Start again from your MCP client.</p>",
                           status=400)

    def bounce(error: str, desc: str):
        return _authorization_redirect(request, p, error=error, error_description=desc)

    if p.get("response_type") != "code":
        return client, bounce("unsupported_response_type", "Only response_type=code is supported.")
    if not p.get("code_challenge") or p.get("code_challenge_method") != "S256":
        return client, bounce("invalid_request", "PKCE with S256 is required.")
    if p.get("resource") and p["resource"].rstrip("/") != resource_url(request):
        return client, bounce("invalid_target", "Unknown resource.")
    requested = set((p.get("scope") or SCOPE).split())
    if requested - {SCOPE}:
        return client, bounce("invalid_scope", f"The only scope offered is {SCOPE}.")
    return client, None


@oauth_router.get("/authorize")
async def authorize_page(request: Request, db: AsyncSession = Depends(get_db)):
    _require_enabled()
    p = {k: request.query_params.get(k, "") for k in _AUTHZ_FIELDS}
    client, err = await _validate_authz(db, request, p)
    if err is not None:
        return err

    user = await get_optional_user(request, db)
    if user is None:
        # Sign in with Google, then come straight back here (routes/auth.py
        # honours `next` for /oauth/authorize only).
        here = "/oauth/authorize?" + request.url.query
        return RedirectResponse("/auth/login?" + urlencode({"next": here}), status_code=302)
    if user.role != "admin":
        return _page("Admin required",
                     "<h1>Admin required</h1><p>Only an LTPApp admin can approve a connection. "
                     f"You're signed in as {html.escape(user.email)}.</p>", status=403)

    nonce = secrets.token_urlsafe(24)
    request.session[_CONSENT_SESSION_KEY] = nonce
    hidden = "".join(
        f'<input type="hidden" name="{k}" value="{html.escape(p[k])}">' for k in _AUTHZ_FIELDS if p[k]
    )
    body = f"""
<h1>Connect to LTPApp?</h1>
<p><strong>{html.escape(client.client_name or "Claude")}</strong> is asking to connect,
signed in as <strong>{html.escape(user.email)}</strong>.</p>
<p>It will be able to read:</p>
<ul>
  <li>Projects, quotes and invoices, with totals, payments and balances</li>
  <li>The crew schedule and crew requests</li>
</ul>
<p>Edits are off until you turn on <strong>Allow edits</strong> for this connection in
Settings &rarr; Claude Connector. With it on, the connector can add projects, clients, crew and
companies, edit schedules and book crew without emailing them, and draft quotes and
invoices, all through the app's own save checks and logged "via Claude" in the history.
It can never send a quote, invoice or crew email, push to QuickBooks, or delete anything.</p>
<p>It never sees share links, crew request links or QuickBooks and Gmail credentials.
You can disconnect it any time in Settings &rarr; Claude Connector.</p>
<form method="post" action="/oauth/authorize">
  {hidden}
  <input type="hidden" name="consent_nonce" value="{nonce}">
  <div class="row">
    <button type="submit" name="decision" value="deny">Deny</button>
    <button type="submit" name="decision" value="approve" class="primary">Approve</button>
  </div>
</form>
<p class="muted">Approving sends you back to {html.escape(urlparse(p["redirect_uri"]).netloc)}.</p>
"""
    return _page("Connect to LTPApp", body, form_targets=[p["redirect_uri"]])


@oauth_router.post("/authorize")
async def authorize_decision(request: Request, db: AsyncSession = Depends(get_db)):
    """The consent form posts here. Same-origin by construction: the CSRF
    middleware checks Origin, and the one-time nonce ties the post to a consent
    page this browser session rendered."""
    _require_enabled()
    form = await request.form()
    p = {k: str(form.get(k, "")) for k in _AUTHZ_FIELDS}
    client, err = await _validate_authz(db, request, p)
    if err is not None:
        return err
    expected = request.session.pop(_CONSENT_SESSION_KEY, None)
    supplied = str(form.get("consent_nonce", ""))
    if not expected or not secrets.compare_digest(expected, supplied):
        return _page("Please try again",
                     "<h1>That approval expired</h1><p>Start the connection again from your MCP client.</p>",
                     status=400)
    user = await get_optional_user(request, db)
    if user is None or user.role != "admin":
        return _page("Admin required", "<h1>Admin required</h1><p>Sign in as an LTPApp admin.</p>",
                     status=403)

    if str(form.get("decision", "")) != "approve":
        return _authorization_redirect(request, p, error="access_denied", error_description="The request was denied.")

    code = _new_token("ltpk_")
    db.add(models.McpToken(token_hash=hash_token(code), kind="code", user_id=user.id,
                           client_id=client.client_id, redirect_uri=p["redirect_uri"],
                           code_challenge=p["code_challenge"], expires_at=_now() + CODE_TTL))
    await db.flush()
    return _authorization_redirect(request, p, code=code)


@oauth_router.post("/token")
async def token(request: Request, db: AsyncSession = Depends(get_db)):
    _require_enabled()
    p = await _read_params(request)
    grant_type = p.get("grant_type", "")
    client_id = p.get("client_id", "")
    now = _now()

    if grant_type == "authorization_code":
        row = (await db.execute(
            select(models.McpToken).where(models.McpToken.token_hash == hash_token(p.get("code", "")))
        )).scalar_one_or_none()
        if (row is None or row.kind != "code" or row.consumed_at is not None
                or _aware(row.expires_at) <= now):
            return _oauth_error("invalid_grant", "The code is invalid or has expired.")
        if row.client_id != client_id or row.redirect_uri != p.get("redirect_uri", ""):
            return _oauth_error("invalid_grant", "The code was issued to a different client.")
        verifier = p.get("code_verifier", "")
        if not verifier or not secrets.compare_digest(_pkce_s256(verifier), row.code_challenge or ""):
            return _oauth_error("invalid_grant", "PKCE verification failed.")
        row.consumed_at = now
        if await _active_admin(db, row.user_id) is None:
            return _oauth_error("invalid_grant", "The approving user is no longer an admin.")
        grant = models.McpGrant(user_id=row.user_id, client_id=row.client_id, scope=SCOPE)
        db.add(grant)
        await db.flush()
        return JSONResponse(await _issue_pair(db, grant), headers={"Cache-Control": "no-store"})

    if grant_type == "refresh_token":
        row = (await db.execute(
            select(models.McpToken).where(models.McpToken.token_hash == hash_token(p.get("refresh_token", "")))
        )).scalar_one_or_none()
        if row is None or row.kind != "refresh" or row.grant_id is None:
            return _oauth_error("invalid_grant", "Unknown refresh token.")
        if client_id and row.client_id != client_id:
            return _oauth_error("invalid_grant", "The token was issued to a different client.")
        if row.consumed_at is not None:
            # A rotated token came back: someone holds a copy. Kill the grant.
            await _revoke_grant(db, row.grant_id)
            return _oauth_error("invalid_grant", "Refresh token reuse detected; the connection was revoked.")
        if _aware(row.expires_at) <= now:
            return _oauth_error("invalid_grant", "The refresh token has expired.")
        grant = (await db.execute(
            select(models.McpGrant).where(models.McpGrant.id == row.grant_id)
        )).scalar_one_or_none()
        if grant is None or grant.revoked_at is not None:
            return _oauth_error("invalid_grant", "This connection was revoked.")
        if await _active_admin(db, grant.user_id) is None:
            return _oauth_error("invalid_grant", "The approving user is no longer an admin.")
        row.consumed_at = now
        return JSONResponse(await _issue_pair(db, grant), headers={"Cache-Control": "no-store"})

    return _oauth_error("unsupported_grant_type")


@oauth_router.post("/revoke")
async def revoke(request: Request, db: AsyncSession = Depends(get_db)):
    """RFC 7009: always 200, whether or not the token was known. Revoking a
    refresh token ends the whole connection; revoking an access token ends
    just that token."""
    _require_enabled()
    p = await _read_params(request)
    row = (await db.execute(
        select(models.McpToken).where(models.McpToken.token_hash == hash_token(p.get("token", "")))
    )).scalar_one_or_none()
    if row is not None:
        if row.kind == "refresh" and row.grant_id is not None:
            await _revoke_grant(db, row.grant_id)
        elif row.consumed_at is None:
            row.consumed_at = _now()
    return Response(status_code=200)


# ── Admin: Settings → Claude Connector ─────────────────────────────────────

grants_router = APIRouter(prefix="/api/mcp", tags=["mcp-oauth"],
                          dependencies=[Depends(require_admin)])


def _iso(dt: datetime | None) -> str | None:
    dt = _aware(dt)
    return dt.isoformat() if dt else None


@grants_router.get("/status")
async def status(request: Request, db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(
        select(models.McpGrant, models.McpClient, models.User)
        .join(models.McpClient, models.McpGrant.client_id == models.McpClient.client_id)
        .join(models.User, models.McpGrant.user_id == models.User.id)
        .where(models.McpGrant.revoked_at.is_(None))
        .order_by(models.McpGrant.id.desc())
    )).all()
    return {
        "enabled": enabled(),
        "connectorUrl": resource_url(request),
        "connections": [{
            "id": g.id,
            "clientName": c.client_name or "Claude",
            "approvedBy": u.name or u.email,
            "approvedAt": _iso(g.created_at),
            "lastUsedAt": _iso(g.last_used_at),
            "allowWrites": bool(g.allow_writes),
        } for g, c, u in rows],
    }


@grants_router.post("/grants/{grant_id}/allow-writes")
async def set_allow_writes(grant_id: int, body: dict, db: AsyncSession = Depends(get_db)):
    """The per-connection "Allow edits" switch. Off by default: until an admin
    turns it on, the connector's edit tools refuse and only the reads work."""
    allow = body.get("allow") if isinstance(body, dict) else None
    if not isinstance(allow, bool):
        raise HTTPException(status_code=400, detail={"field": "allow", "reason": "must be true or false"})
    grant = (await db.execute(
        select(models.McpGrant).where(models.McpGrant.id == grant_id)
    )).scalar_one_or_none()
    if grant is None or grant.revoked_at is not None:
        raise HTTPException(status_code=404, detail="Connection not found")
    grant.allow_writes = allow
    return {"ok": True, "id": grant_id, "allowWrites": allow}


@grants_router.post("/grants/{grant_id}/revoke")
async def revoke_grant(grant_id: int, db: AsyncSession = Depends(get_db)):
    grant = (await db.execute(
        select(models.McpGrant).where(models.McpGrant.id == grant_id)
    )).scalar_one_or_none()
    if grant is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    if grant.revoked_at is None:
        grant.revoked_at = _now()
    return {"ok": True, "id": grant_id}
