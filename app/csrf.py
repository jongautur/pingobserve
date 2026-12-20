# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cross-site request protection for the cookie-authenticated UI.

Browsers say where a request comes from (Sec-Fetch-Site, and Origin on every
POST). A state-changing request whose origin is another site is refused, so a
page elsewhere can't make a logged-in user's browser submit our forms. This is
the token-free approach modern browsers make possible; requests without either
header come from scripts or very old browsers and carry no session to abuse
through a third-party page.

Token-authenticated endpoints (/api/...) don't use the session and are exempt.
"""

from urllib.parse import urlparse

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import settings

SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}
EXEMPT_PREFIXES = ("/api/", "/mcp")
# OAuth endpoints for MCP clients (app/oauth.py): called by the client's server or app, never with our cookies.
EXEMPT_PATHS = {"/register", "/token", "/revoke"}


def _allowed(method: str, path: str, headers: dict[str, str]) -> bool:
    if method in SAFE_METHODS or path.startswith(EXEMPT_PREFIXES) or path in EXEMPT_PATHS:
        return True
    site = headers.get("sec-fetch-site")
    if site is not None:
        return site in ("same-origin", "none")
    origin = headers.get("origin")
    if not origin:
        return True
    if origin == "null":
        return False
    host = urlparse(origin).netloc
    return host in (headers.get("host"), urlparse(settings.base_url).netloc)


class CrossSiteProtection:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "http":
            headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
            if not _allowed(scope["method"], scope["path"], headers):
                resp = PlainTextResponse("Cross-site request refused", status_code=403)
                return await resp(scope, receive, send)
        await self.app(scope, receive, send)


class BodyLimit:
    """Refuse request bodies over ``max_bytes`` with 413, by Content-Length or while reading."""

    def __init__(self, app, max_bytes: int):
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        length = dict(scope["headers"]).get(b"content-length", b"")
        if length.isdigit() and int(length) > self.max_bytes:
            return await _too_large(send)
        seen = 0
        started = False

        async def counting_receive():
            nonlocal seen
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > self.max_bytes:
                raise _TooLarge
            return message

        async def tracking_send(message):
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except _TooLarge:
            if not started:
                await _too_large(send)


class _TooLarge(Exception):
    pass


async def _too_large(send) -> None:
    await send({"type": "http.response.start", "status": 413, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"Request too large"})
