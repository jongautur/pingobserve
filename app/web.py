# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared web helpers: templates, current-user dependency, flash messages."""

import hashlib
import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates

from . import __version__, db
from .config import settings
from .i18n import LANGUAGES, N_, _, get_language

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _asset_version() -> str:
    """Short hash of the static files, so browsers fetch them again after any change."""
    h = hashlib.sha256()
    static = Path(__file__).parent / "static"
    for f in sorted(static.glob("*.js")) + sorted(static.glob("css/*.css")):
        h.update(f.read_bytes())
    return h.hexdigest()[:10]


class LoginRequired(Exception):
    pass


class MustChangePassword(Exception):
    pass


class MustSetUpTwoFactor(Exception):
    """REQUIRE_TWO_FACTOR is on and this local user has neither an authenticator app nor a passkey."""


# Pages a user who must set up two-factor login can still use.
TWO_FACTOR_SETUP_PATHS = ("/account/security", "/account/totp", "/account/passkeys", "/account/recovery")
SEEN_EVERY = 60  # seconds: how often the idle timer in the session is refreshed


def current_user(request: Request) -> dict:
    uid = request.session.get("uid")
    if not uid:
        raise LoginRequired()
    with db.conn() as c:
        user = c.execute(
            """SELECT u.*, EXISTS (SELECT 1 FROM passkeys p WHERE p.user_id = u.id) AS has_passkey
               FROM users u WHERE id = %s""",
            (uid,),
        ).fetchone()
    # A session from before "log out everywhere" (or a password change) has an older generation.
    if not user or user["disabled"] or request.session.get("epoch", 0) != user["session_epoch"]:
        request.session.clear()
        raise LoginRequired()
    now = int(time.time())
    seen = request.session.get("seen", now)
    if settings.session_idle_minutes and now - seen > settings.session_idle_minutes * 60:
        request.session.clear()
        flash(request, _("You were logged out after {n} minutes without activity.", n=settings.session_idle_minutes))
        raise LoginRequired()
    if now - seen >= SEEN_EVERY or "seen" not in request.session:
        request.session["seen"] = now
    path = request.url.path
    if user["must_change_password"] and path != "/account/password":
        raise MustChangePassword()
    if (
        settings.require_two_factor
        and user["auth_source"] == "local"
        and not (user["totp_secret"] or user["has_passkey"])
        and not path.startswith(TWO_FACTOR_SETUP_PATHS)
    ):
        raise MustSetUpTwoFactor()
    return user


def admin_user(user: dict = Depends(current_user)) -> dict:
    if not user["is_admin"]:
        raise HTTPException(status_code=403, detail="Admins only")
    return user


def flash(request: Request, message: str, kind: str = "info") -> None:
    request.session.setdefault("flash", []).append([kind, message])


def pop_flashes(request: Request) -> list:
    return request.session.pop("flash", [])


def render(request: Request, name: str, user: dict | None = None, status_code: int = 200, **ctx):
    # htmx partial refreshes must not swallow flash messages meant for the next full page
    flashes = [] if request.headers.get("HX-Request") else pop_flashes(request)
    ctx.update(request=request, user=user, settings=settings, flashes=flashes)
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def safe_next(target: str | None) -> str:
    """A path on this site, or "/". Browsers read "\\" as "/" and drop tabs and newlines, so "/\\evil.example"
    and "/\\t/evil.example" would leave the site."""
    if (
        target
        and target.startswith("/")
        and not target.startswith("//")
        and "\\" not in target
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in target)
    ):
        return target
    return "/"


# --------------------------------------------------------------------------- #
# Template filters
# --------------------------------------------------------------------------- #
def _dt(value, fmt="%Y-%m-%d %H:%M"):
    if not value:
        return ""
    return value.astimezone(settings.timezone).strftime(fmt)


def _ago(value):
    if not value:
        return _("never")
    secs = int((datetime.now(UTC) - value).total_seconds())
    future = secs < 0
    secs = abs(secs)
    n = f"{secs}s"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            n = f"{secs // size}{unit}"
            break
    return _("in {n}", n=n) if future else _("{n} ago", n=n)


def _ms(value):
    return "–" if value is None else f"{value:.1f} ms"


def _local_input(value):
    """datetime -> value for <input type=datetime-local>."""
    if not value:
        return ""
    return value.astimezone(settings.timezone).strftime("%Y-%m-%dT%H:%M")


templates.env.filters["dt"] = _dt
local_time = _dt
templates.env.filters["ago"] = _ago
templates.env.filters["ms"] = _ms
templates.env.filters["local_input"] = _local_input


def monitor_phase(m: dict) -> str:
    """What to show as status: paused / pending / finished / ok / alert / unknown."""
    now = datetime.now(UTC)
    if not m["enabled"]:
        return "paused"
    if m["mode"] == "scheduled":
        if m["starts_at"] and now < m["starts_at"]:
            return "pending"
        if m["ends_at"] and now >= m["ends_at"]:
            return "finished"
    return m["state"]


THEMES = {"dark": N_("Dark"), "light": N_("Light"), "auto": N_("System")}


def current_theme(request: Request) -> str:
    """The theme saved on the account (copied to the session at login), else this browser's cookie."""
    for theme in (request.scope.get("session", {}).get("theme"), request.cookies.get("theme")):
        if theme in THEMES:
            return theme
    return "dark"


templates.env.globals.update(
    phase=monitor_phase,
    themes=THEMES,
    current_theme=current_theme,
    _=_,
    languages=LANGUAGES,
    current_language=get_language,
    version=__version__,
    asset_version=_asset_version(),
)
