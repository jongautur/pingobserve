# SPDX-License-Identifier: AGPL-3.0-or-later
"""OAuth for the MCP server, so clients that only connect through OAuth (claude.ai, the Claude apps) can.

The protocol is the MCP SDK's (metadata, dynamic client registration, authorization code with PKCE, token
refresh and revocation); this module is the storage behind it and the consent page. A user who approves a
client gets an API token for it, like one made by hand but limited to /mcp, short-lived and renewed with a
refresh token. It is listed, and can be revoked, with the other API tokens.

Served while MCP_ENABLED and MCP_OAUTH are on, at BASE_URL: /.well-known/oauth-protected-resource/mcp,
/.well-known/oauth-authorization-server, /register, /authorize, /token and /revoke, plus /oauth/consent.
"""

import secrets
from datetime import timedelta
from urllib.parse import urlparse

import anyio.to_thread
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from psycopg.types.json import Jsonb
from pydantic import AnyHttpUrl
from starlette.routing import Route, Router

from . import audit, db
from .config import settings
from .i18n import _
from .security import hash_token
from .web import current_user, render

ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)  # renewed at every refresh: a client used at least monthly stays connected
CODE_TTL = timedelta(minutes=5)
CONSENT_MAX_AGE = 600  # seconds to approve after the client sent you here
SCOPES = ("read", "write")  # what a user can grant; there is no admin tool, so no admin scope
UNUSED_CLIENT_DAYS = 1  # a registration nobody approved is removed after this
MAX_PENDING_CLIENTS = 1000  # registering needs no login: a cap on those nobody approved yet


def enabled() -> bool:
    """MCP and its OAuth are on, and BASE_URL is https:// (OAuth requires it; localhost is allowed for testing)."""
    url = urlparse(settings.base_url)
    secure = url.scheme == "https" or url.hostname in ("localhost", "127.0.0.1", "::1")
    return settings.mcp_enabled and settings.mcp_oauth and secure


def resource_url() -> str:
    return f"{settings.base_url}/mcp"


def metadata_url() -> str:
    return f"{settings.base_url}/.well-known/oauth-protected-resource/mcp"


def _new(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt="oauth-consent")


def _sync(fn, *args):
    return anyio.to_thread.run_sync(lambda: fn(*args))


def _client_name(info: dict) -> str:
    return (info.get("client_name") or urlparse((info.get("redirect_uris") or [""])[0]).hostname or "?")[:60]


# --------------------------------------------------------------------------- #
# Storage (sync; the provider below runs these in a thread)
# --------------------------------------------------------------------------- #
def get_client(client_id: str) -> dict | None:
    with db.conn() as c:
        row = c.execute("SELECT info FROM oauth_clients WHERE client_id = %s", (client_id,)).fetchone()
    return row["info"] if row else None


def save_client(info: dict) -> bool:
    """Store a registration; False when too many are waiting for approval."""
    with db.conn() as c:
        pending = c.execute(
            """SELECT count(*) AS n FROM oauth_clients cl
               WHERE NOT EXISTS (SELECT 1 FROM api_tokens t WHERE t.oauth_client_id = cl.client_id)"""
        ).fetchone()["n"]
        if pending >= MAX_PENDING_CLIENTS:
            return False
        c.execute("INSERT INTO oauth_clients (client_id, info) VALUES (%s, %s)", (info["client_id"], Jsonb(info)))
    return True


def create_code(user: dict, req: dict, scope: str) -> str:
    code = _new("poc_")
    with db.conn() as c:
        c.execute(
            """INSERT INTO oauth_codes (code_hash, client_id, user_id, scope, code_challenge, redirect_uri,
                                        redirect_uri_explicit, resource, expires_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now() + %s)""",
            (hash_token(code), req["client_id"], user["id"], scope, req["code_challenge"], req["redirect_uri"],
             req["explicit"], req["resource"], CODE_TTL),
        )  # fmt: skip
    return code


def load_code(client_id: str, code: str) -> dict | None:
    with db.conn() as c:
        return c.execute(
            "SELECT * FROM oauth_codes WHERE code_hash = %s AND client_id = %s AND expires_at > now()",
            (hash_token(code), client_id),
        ).fetchone()


def grant(client_id: str, code: str) -> tuple[str, str, str]:
    """Use up a code: the user gets an API token for this client (replacing an earlier one for it).
    Returns the access token, the refresh token and the scope."""
    access, refresh = _new("pa_"), _new("par_")
    with db.conn() as c:
        with c.transaction():
            row = c.execute(
                "DELETE FROM oauth_codes WHERE code_hash = %s AND client_id = %s RETURNING *",
                (hash_token(code), client_id),
            ).fetchone()
            if row is None:
                raise ValueError("authorization code already used")
            info = c.execute("SELECT info FROM oauth_clients WHERE client_id = %s", (client_id,)).fetchone()["info"]
            user = c.execute("SELECT id, username FROM users WHERE id = %s", (row["user_id"],)).fetchone()
            c.execute(
                """UPDATE api_tokens SET revoked_at = now()
                   WHERE oauth_client_id = %s AND user_id = %s AND revoked_at IS NULL""",
                (client_id, row["user_id"]),
            )
            name = f"MCP: {_client_name(info)}"
            tid = c.execute(
                """INSERT INTO api_tokens (name, token_hash, scope, user_id, expires_at, resource, oauth_client_id,
                                           refresh_hash, refresh_expires_at)
                   VALUES (%s, %s, %s, %s, now() + %s, 'mcp', %s, %s, now() + %s) RETURNING id""",
                (name, hash_token(access), row["scope"], row["user_id"], ACCESS_TTL, client_id, hash_token(refresh),
                 REFRESH_TTL),
            ).fetchone()["id"]  # fmt: skip
            audit.record(c, user, "create", "api_token", tid, name, {"scope": row["scope"], "via": "OAuth"})
    return access, refresh, row["scope"]


def load_refresh(client_id: str, refresh: str) -> dict | None:
    with db.conn() as c:
        return c.execute(
            """SELECT t.* FROM api_tokens t JOIN users u ON u.id = t.user_id
               WHERE t.refresh_hash = %s AND t.oauth_client_id = %s AND t.revoked_at IS NULL
                 AND t.refresh_expires_at > now() AND NOT u.disabled""",
            (hash_token(refresh), client_id),
        ).fetchone()


def rotate(client_id: str, refresh: str, scope: str) -> tuple[str, str] | None:
    """New access and refresh tokens for the same API token; the old refresh token stops working."""
    access, new_refresh = _new("pa_"), _new("par_")
    with db.conn() as c:
        row = c.execute(
            """UPDATE api_tokens SET token_hash = %s, refresh_hash = %s, scope = %s,
                      expires_at = now() + %s, refresh_expires_at = now() + %s
               WHERE refresh_hash = %s AND oauth_client_id = %s AND revoked_at IS NULL AND refresh_expires_at > now()
               RETURNING id""",
            (hash_token(access), hash_token(new_refresh), scope, ACCESS_TTL, REFRESH_TTL, hash_token(refresh),
             client_id),
        ).fetchone()  # fmt: skip
    return (access, new_refresh) if row else None


def load_access(token: str) -> dict | None:
    with db.conn() as c:
        return c.execute(
            """SELECT * FROM api_tokens WHERE token_hash = %s AND oauth_client_id IS NOT NULL
               AND revoked_at IS NULL AND expires_at > now()""",
            (hash_token(token),),
        ).fetchone()


def revoke(token: str) -> None:
    h = hash_token(token)
    with db.conn() as c:
        c.execute(
            "UPDATE api_tokens SET revoked_at = now() WHERE (token_hash = %s OR refresh_hash = %s) "
            "AND oauth_client_id IS NOT NULL AND revoked_at IS NULL",
            (h, h),
        )


def cleanup(c) -> None:
    """Expired codes, and registrations nobody approved (registering needs no login, so these pile up)."""
    c.execute("DELETE FROM oauth_codes WHERE expires_at < now()")
    c.execute(
        """DELETE FROM oauth_clients cl WHERE created_at < now() - make_interval(days => %s)
           AND NOT EXISTS (SELECT 1 FROM api_tokens t WHERE t.oauth_client_id = cl.client_id)""",
        (UNUSED_CLIENT_DAYS,),
    )


# --------------------------------------------------------------------------- #
# The SDK's provider interface
# --------------------------------------------------------------------------- #
def _scopes(scope: str) -> list[str]:
    return ["read", "write"] if scope == "write" else ["read"]


def _token(access: str, refresh: str, scope: str) -> OAuthToken:
    return OAuthToken(access_token=access, token_type="Bearer", expires_in=int(ACCESS_TTL.total_seconds()),  # noqa: S106
                      scope=" ".join(_scopes(scope)), refresh_token=refresh)  # fmt: skip


class Provider:
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        info = await _sync(get_client, client_id)
        return OAuthClientInformationFull.model_validate(info) if info else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not await _sync(save_client, client_info.model_dump(mode="json", exclude_none=True)):
            raise RegistrationError("invalid_client_metadata", "too many registrations waiting; try again tomorrow")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Send the user to the consent page; what the client asked for travels signed in the link."""
        req = {"client_id": client.client_id, "state": params.state, "code_challenge": params.code_challenge,
               "redirect_uri": str(params.redirect_uri), "explicit": params.redirect_uri_provided_explicitly,
               "resource": params.resource, "scopes": params.scopes or []}  # fmt: skip
        return f"{settings.base_url}/oauth/consent?req={_serializer().dumps(req)}"

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        row = await _sync(load_code, client.client_id, authorization_code)
        if row is None:
            return None
        return AuthorizationCode(
            code=authorization_code, scopes=_scopes(row["scope"]), expires_at=row["expires_at"].timestamp(),
            client_id=client.client_id, code_challenge=row["code_challenge"], redirect_uri=row["redirect_uri"],
            redirect_uri_provided_explicitly=row["redirect_uri_explicit"], resource=row["resource"],
            subject=str(row["user_id"]),
        )  # fmt: skip

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code) -> OAuthToken:
        from mcp.server.auth.provider import TokenError

        try:
            access, refresh, scope = await _sync(grant, client.client_id, authorization_code.code)
        except ValueError:
            raise TokenError("invalid_grant", "authorization code already used") from None
        return _token(access, refresh, scope)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        row = await _sync(load_refresh, client.client_id, refresh_token)
        if row is None:
            return None
        return RefreshToken(token=refresh_token, client_id=client.client_id, scopes=_scopes(row["scope"]),
                            expires_at=int(row["refresh_expires_at"].timestamp()), resource=resource_url(),
                            subject=str(row["user_id"]))  # fmt: skip

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token, scopes) -> OAuthToken:
        from mcp.server.auth.provider import TokenError

        scope = "write" if "write" in scopes else "read"  # a client may narrow write to read, never widen
        new = await _sync(rotate, client.client_id, refresh_token.token, scope)
        if new is None:
            raise TokenError("invalid_grant", "refresh token expired or revoked")
        return _token(*new, scope)

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = await _sync(load_access, token)
        if row is None:
            return None
        return AccessToken(token=token, client_id=row["oauth_client_id"], scopes=_scopes(row["scope"]),
                           expires_at=int(row["expires_at"].timestamp()), resource=resource_url(),
                           subject=str(row["user_id"]))  # fmt: skip

    async def revoke_token(self, token) -> None:
        await _sync(revoke, token.token)

    async def exchange_identity_assertion(self, client, params):  # enterprise ID-JAG: not offered
        from mcp.server.auth.provider import TokenError

        raise TokenError("unsupported_grant_type", "not supported")


# --------------------------------------------------------------------------- #
# Routes: the SDK's endpoints (only while enabled) and the consent page
# --------------------------------------------------------------------------- #
class Endpoints:
    """The SDK's OAuth endpoints, answering 404 while MCP or its OAuth is off. Built on first use, so they
    carry the BASE_URL in force."""

    PATHS = ("/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource/mcp",
             "/.well-known/oauth-protected-resource", "/register", "/authorize", "/token", "/revoke")  # fmt: skip

    def __init__(self):
        self.router: Router | None = None
        self.base = ""

    def build(self) -> Router:
        issuer = AnyHttpUrl(settings.base_url)
        routes = create_auth_routes(
            Provider(),
            issuer_url=issuer,
            service_documentation_url=AnyHttpUrl("https://github.com/jongautur/pingobserve/blob/main/docs/mcp.md"),
            client_registration_options=ClientRegistrationOptions(enabled=True, default_scopes=list(SCOPES)),
            revocation_options=RevocationOptions(enabled=True),
        )
        resource = create_protected_resource_routes(
            AnyHttpUrl(resource_url()), [issuer], scopes_supported=list(SCOPES), resource_name="Ping Observe"
        )
        # Some clients look for the metadata without the /mcp suffix too.
        bare = Route("/.well-known/oauth-protected-resource", resource[0].endpoint, methods=resource[0].methods)
        routes += [*resource, bare]
        return Router(routes=routes)

    async def __call__(self, scope, receive, send):
        if not enabled():
            from starlette.responses import JSONResponse

            return await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
        if self.router is None or self.base != settings.base_url:
            try:
                self.router, self.base = self.build(), settings.base_url
            except ValueError:  # OAuth needs https (or localhost): say so instead of failing
                from starlette.responses import JSONResponse

                detail = "OAuth for MCP needs BASE_URL to be https://. API tokens still work."
                return await JSONResponse({"detail": detail}, status_code=404)(scope, receive, send)
        await self.router(scope, receive, send)


endpoints = Endpoints()
router = APIRouter()


def _request(req: str) -> dict:
    try:
        return _serializer().loads(req, max_age=CONSENT_MAX_AGE)
    except BadSignature:
        raise HTTPException(400, _("This approval link has expired. Start connecting again from your app.")) from None


def _valid_resource(resource: str | None) -> bool:
    """RFC 8707: a token is for this server's /mcp; a client that names another resource gets none."""
    return resource is None or resource.rstrip("/") in (resource_url(), settings.base_url)


@router.get("/oauth/consent")
def consent_page(request: Request, req: str, user: dict = Depends(current_user)):
    if not enabled():
        raise HTTPException(404)
    r = _request(req)
    info = get_client(r["client_id"])
    if info is None:
        raise HTTPException(400, _("This app is no longer registered. Start connecting again from your app."))
    page = render(
        request, "oauth_consent.html", user, req=req, client=_client_name(info),
        redirect_host=urlparse(r["redirect_uri"]).hostname, write_asked=not r["scopes"] or "write" in r["scopes"],
    )  # fmt: skip
    # Another site must not show this page in a frame and trick you into clicking Connect.
    page.headers["X-Frame-Options"] = "DENY"
    page.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    return page


@router.post("/oauth/consent")
def consent(request: Request, req: str = Form(...), decision: str = Form(...), scope: str = Form("read"),
            user: dict = Depends(current_user)):  # fmt: skip
    if not enabled():
        raise HTTPException(404)
    r = _request(req)
    if get_client(r["client_id"]) is None:
        raise HTTPException(400, _("This app is no longer registered. Start connecting again from your app."))
    if decision != "allow":
        return RedirectResponse(construct_redirect_uri(r["redirect_uri"], error="access_denied", state=r["state"]), 303)
    if not _valid_resource(r["resource"]):
        return RedirectResponse(
            construct_redirect_uri(r["redirect_uri"], error="invalid_target", state=r["state"]), 303
        )
    scope = "write" if scope == "write" and (not r["scopes"] or "write" in r["scopes"]) else "read"
    code = create_code(user, r, scope)
    return RedirectResponse(construct_redirect_uri(r["redirect_uri"], code=code, state=r["state"]), 303)
