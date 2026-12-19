# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-only share links: one monitor's graph, without logging in, until the link expires.

A link is a long random token; only its hash is stored, so the full link is shown once, when it
is made. A link shows either a fixed period (e.g. a quick watch's window, for the customer who
reported "it drops in the evenings") or the live graph with range buttons up to 30 days.
"""

import secrets
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import audit, db
from . import series as graph_data
from .config import settings
from .i18n import _
from .security import hash_token
from .web import current_user, flash, templates

router = APIRouter()

EXPIRY_DAYS = (1, 7, 30, 90)
LIVE_RANGES = ("1h", "3h", "12h", "24h", "7d", "30d")
PERIODS = ("window", "24h", "7d", "live")


def create(c, m: dict, period: str, days: int, show_target: bool, note: str, user_id: int | None) -> str:
    """Make a link and return its full URL (the only time it can be seen)."""
    token = "ps_" + secrets.token_urlsafe(24)
    now = datetime.now(UTC)
    start = end = None
    if period == "window" and m["starts_at"]:
        start, end = m["starts_at"], m["ends_at"]
    elif period == "24h":
        start, end = now - timedelta(hours=24), now
    elif period == "7d":
        start, end = now - timedelta(days=7), now
    c.execute(
        """INSERT INTO share_links (monitor_id, token_hash, period_start, period_end, show_target, note,
                                    expires_at, created_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
        (m["id"], hash_token(token), start, end, show_target, note[:200], now + timedelta(days=days), user_id),
    )
    return f"{settings.base_url}/s/{token}"


def resolve(token: str, count_view: bool = False) -> tuple[dict, dict]:
    """The link and its monitor, or 404 if it doesn't exist, has expired or was revoked."""
    with db.conn() as c:
        link = c.execute(
            """SELECT * FROM share_links WHERE token_hash = %s AND revoked_at IS NULL AND expires_at > now()""",
            (hash_token(token),),
        ).fetchone()
        if link and count_view:
            c.execute("UPDATE share_links SET views = views + 1, last_viewed = now() WHERE id = %s", (link["id"],))
        m = c.execute("SELECT * FROM monitors WHERE id = %s", (link["monitor_id"],)).fetchone() if link else None
    if not link or not m:
        raise HTTPException(404, "This link doesn't exist, has expired or was revoked.")
    return link, m


# --------------------------------------------------------------------------- #
# Making and revoking links (logged in)
# --------------------------------------------------------------------------- #
@router.post("/monitors/{mid}/share")
async def share_create(request: Request, mid: int, user: dict = Depends(current_user)):
    form = await request.form()
    period = form.get("period") if form.get("period") in PERIODS else "live"
    days = int(form.get("days")) if (form.get("days") or "").isdigit() and int(form.get("days")) in EXPIRY_DAYS else 7
    with db.conn() as c:
        m = c.execute("SELECT * FROM monitors WHERE id = %s", (mid,)).fetchone()
        if not m:
            raise HTTPException(404, "Monitor not found")
        url = create(c, m, period, days, form.get("show_target") == "on", (form.get("note") or "").strip(), user["id"])
    request.session["new_share_link"] = url  # shown once, on the monitor page
    audit.log(user, "create", "share_link", mid, m["name"])
    flash(request, _("Share link created. Copy it now: it can't be shown again."), "success")
    return RedirectResponse(f"/monitors/{mid}?tab=sharing", status_code=303)


@router.post("/monitors/{mid}/share/{lid}/revoke")
def share_revoke(request: Request, mid: int, lid: int, user: dict = Depends(current_user)):
    with db.conn() as c:
        c.execute(
            "UPDATE share_links SET revoked_at = now() WHERE id = %s AND monitor_id = %s AND revoked_at IS NULL",
            (lid, mid),
        )
    audit.log(user, "revoke", "share_link", lid)
    flash(request, _("Share link revoked."), "success")
    return RedirectResponse(f"/monitors/{mid}?tab=sharing", status_code=303)


def links_for(c, mid: int) -> list[dict]:
    return c.execute(
        """SELECT s.*, u.username AS created_by_name FROM share_links s LEFT JOIN users u ON u.id = s.created_by
           WHERE s.monitor_id = %s AND s.revoked_at IS NULL AND s.expires_at > now()
           ORDER BY s.created_at DESC""",
        (mid,),
    ).fetchall()


# --------------------------------------------------------------------------- #
# The public side
# --------------------------------------------------------------------------- #
@router.get("/s/{token}")
def share_page(request: Request, token: str):
    link, m = resolve(token, count_view=True)
    fixed = link["period_start"] is not None
    return templates.TemplateResponse(
        request,
        "share.html",
        {
            "request": request,
            "settings": settings,
            "user": None,
            "flashes": [],
            "m": m,
            "link": link,
            "fixed": fixed,
            "ranges": LIVE_RANGES,
            "token": token,
        },
        headers={"X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer", "Cache-Control": "private, max-age=30"},
    )


@router.get("/s/{token}/series")
def share_series(token: str, range: str = "24h"):  # noqa: A002
    link, m = resolve(token)
    period = (link["period_start"], link["period_end"]) if link["period_start"] else None
    with db.conn() as c:
        return graph_data.payload(c, m, range, m["probe_ids"][0], period=period, allowed=LIVE_RANGES)
