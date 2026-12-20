# SPDX-License-Identifier: AGPL-3.0-or-later
"""JSON API (v1) for automation, with API tokens.

Mounted at /api/v1; the OpenAPI description is at /api/v1/openapi.json and browsable at
/api/v1/docs. Every request needs ``Authorization: Bearer <token>``; tokens are made by admins at
/settings/tokens, with the scope ``read`` (look only), ``write`` (also change monitors, maintenance,
incidents and share links) or ``admin`` (also channels, probes, users and the audit log).

Every endpoint is a thin layer over app/services, the same functions the web interface calls, so
the API can do what the pages can and validates the same way. A refusal from a service becomes
``{"detail": "...", "errors": [...]}`` with 403, 404 or 422.

Rule: a feature is done when it has an endpoint here, with OpenAPI docs and a test (docs/development.md).
"""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .. import __version__, db
from ..i18n import N_
from ..security import hash_token
from ..services import ServiceError

SCOPES = {"read": N_("Read only"), "write": N_("Read and write"), "admin": N_("Admin")}
LAST_USED_EVERY = timedelta(minutes=1)
MAX_LIMIT = 1000

TAGS = [
    {"name": "monitors", "description": "Monitors, their measurements, events and MTR paths; quick watches."},
    {"name": "hosts", "description": "Machines or devices with several checks; each check is a monitor."},
    {"name": "maintenance", "description": "Planned work: no alerts, uptime not counted."},
    {"name": "status pages", "description": "Public status pages and their incidents."},
    {"name": "share links", "description": "Read-only links to one monitor's graph."},
    {"name": "probes", "description": "Measuring locations. Changes need an admin token."},
    {"name": "channels", "description": "Notification channels (admin)."},
    {"name": "users", "description": "User accounts (admin)."},
    {"name": "audit", "description": "Who changed what (admin)."},
]

api = FastAPI(
    title="Ping Observe API",
    version=__version__,
    description="Everything the web interface can do. Authenticate with `Authorization: Bearer <token>`; "
    "lists take `limit` and `offset` and return the total in the `X-Total-Count` header.",
    docs_url="/docs",
    redoc_url=None,
    openapi_url="/openapi.json",
    openapi_tags=TAGS,
)


@api.exception_handler(ServiceError)
async def _service_error(request: Request, exc: ServiceError):
    """Every refusal from the service layer, as ``{"detail": "...", "errors": [...]}``."""
    return JSONResponse({"detail": exc.message or "; ".join(exc.errors), "errors": exc.errors}, status_code=exc.status)


@api.exception_handler(HTTPException)
async def _http_error(request: Request, exc: HTTPException):
    """The same shape for errors raised here (401, 403 for scope)."""
    detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    return JSONResponse({"detail": detail, "errors": [detail]}, status_code=exc.status_code, headers=exc.headers)


@api.exception_handler(RequestValidationError)
async def _invalid_request(request: Request, exc: RequestValidationError):
    """Malformed requests (a wrong type, a missing field) get the same shape, one message per problem."""
    errors = [f"{'.'.join(str(p) for p in e['loc'] if p != 'body')}: {e['msg']}" for e in exc.errors()]
    return JSONResponse({"detail": "; ".join(errors), "errors": errors}, status_code=422)


def new_token() -> str:
    return "pa_" + secrets.token_urlsafe(32)


def lookup_token(authorization: str | None, resource: str | None = None) -> tuple[dict | None, str]:
    """The actor for an ``Authorization: Bearer …`` header, or None and why not. Used by the API and /mcp
    (``resource="mcp"``): a token an OAuth client got for /mcp works only there, and only until it expires."""
    scheme, _sep, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None, "missing API token"
    with db.conn() as c:
        row = c.execute(
            """SELECT t.*, u.username, u.disabled, u.is_admin FROM api_tokens t LEFT JOIN users u ON u.id = t.user_id
               WHERE t.token_hash = %s AND t.revoked_at IS NULL""",
            (hash_token(token.strip()),),
        ).fetchone()
        if row is None or row["disabled"]:
            return None, "unknown or revoked API token"
        if row["expires_at"] and row["expires_at"] <= datetime.now(UTC):
            return None, "expired API token"
        if row["resource"] and row["resource"] != resource:
            return None, "this token is only for the MCP server"
        if row["last_used"] is None or datetime.now(UTC) - row["last_used"] > LAST_USED_EVERY:
            c.execute("UPDATE api_tokens SET last_used = now() WHERE id = %s", (row["id"],))
    # An admin token only acts as admin while the user who made it is still an admin.
    scope = row["scope"] if row["scope"] != "admin" or row["is_admin"] else "write"
    return {"id": row["user_id"], "username": f"{row['username'] or '?'} (token {row['name']})", "scope": scope,
            "is_admin": scope == "admin"}, ""  # fmt: skip


def token_auth(authorization: Annotated[str | None, Header()] = None) -> dict:
    tok, why = lookup_token(authorization)
    if tok is None:
        raise HTTPException(401, why, headers={"WWW-Authenticate": "Bearer"})
    return tok


def writer(tok: dict = Depends(token_auth)) -> dict:
    if tok["scope"] not in ("write", "admin"):
        raise HTTPException(403, "this token may only read")
    return tok


def admin(tok: dict = Depends(token_auth)) -> dict:
    if tok["scope"] != "admin":
        raise HTTPException(403, "this needs a token with the admin scope, made by an admin")
    return tok


class Page:
    """``limit`` and ``offset`` query parameters for lists."""

    def __init__(
        self,
        limit: int = Query(200, ge=1, le=MAX_LIMIT, description="At most this many items."),
        offset: int = Query(0, ge=0, description="Skip this many items."),
    ):
        self.limit, self.offset = limit, offset

    def apply(self, response: Response, rows: list) -> list:
        """The page of ``rows`` (all matching items), with their count in X-Total-Count."""
        response.headers["X-Total-Count"] = str(len(rows))
        return rows[self.offset : self.offset + self.limit]


def iso_or_none(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


from . import hosts as _host_routes  # noqa: E402
from . import management as _management_routes  # noqa: E402  (they use the dependencies above)
from . import monitors as _monitor_routes  # noqa: E402
from . import operations as _operation_routes  # noqa: E402
from .tokens import ui  # noqa: E402, F401  (the token pages, mounted by app.main)

for _r in (_monitor_routes.router, _host_routes.router, _operation_routes.router, _management_routes.router):
    api.include_router(_r)
