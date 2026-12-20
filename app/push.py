# SPDX-License-Identifier: AGPL-3.0-or-later
"""Push monitors (heartbeats): instead of being measured, another system calls a URL.

A backup job, cron task or device calls ``/api/push/<token>`` (GET or POST) when it has run.
Optional query parameters: ``status=down`` to report a failure, ``msg=`` a short message, and
``ping=`` a time in ms to graph (e.g. how long the job took). If no call comes within the
monitor's interval (plus a grace of 10 %, at least 30 s), the core process records a failed round,
and the usual alert rules apply.
"""

import secrets
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import alerts, db
from .config import settings
from .i18n import _
from .security import hash_token
from .web import current_user, flash

router = APIRouter()


def new_token() -> str:
    return "pp_" + secrets.token_urlsafe(24)


def push_url(token: str) -> str:
    return f"{settings.base_url}/api/push/{token}"


def grace(interval_s: int) -> timedelta:
    return timedelta(seconds=max(30, interval_s * 0.1))


@router.api_route("/api/push/{token}", methods=["GET", "POST"], include_in_schema=False)
def receive(token: str, status: str = "up", msg: str = "", ping: float | None = None):
    now = datetime.now(UTC)
    ok = status.lower() not in ("down", "fail", "failed", "error", "0", "false")
    with db.conn() as c:
        with c.transaction():
            m = c.execute(
                "SELECT id, enabled FROM monitors WHERE push_token_hash = %s AND probe = 'push'", (hash_token(token),)
            ).fetchone()
            if m is None:
                raise HTTPException(404, "unknown push token")
            if not m["enabled"]:
                return {"ok": True, "paused": True}
            c.execute("UPDATE monitors SET last_push = %s WHERE id = %s", (now, m["id"]))
            rtt = max(0.0, ping) if ping is not None and ping == ping else 0.0  # ping == ping rules out NaN
            alerts.ingest(
                c,
                1,
                [
                    {
                        "monitor_id": m["id"],
                        "time": now,
                        "sent": 1,
                        "rtts": [rtt if ok else None],
                        "error": msg[:200] or (None if ok else "reported down"),
                    }
                ],  # fmt: skip
            )
    return {"ok": True}


def check_missed(c, now: datetime | None = None) -> int:
    """Record a failed round for every push monitor whose heartbeat is late. Returns how many."""
    now = now or datetime.now(UTC)
    late = c.execute(
        """SELECT id, interval_s FROM monitors
           WHERE probe = 'push' AND enabled
             AND (mode = 'continuous' OR now() BETWEEN starts_at AND ends_at)
             AND greatest(coalesce(last_push, created_at), coalesce(last_check, created_at))
                 < %s - make_interval(secs => interval_s) - make_interval(secs => greatest(30, interval_s * 0.1))""",
        (now,),
    ).fetchall()
    for m in late:
        alerts.ingest(
            c, 1, [{"monitor_id": m["id"], "time": now, "sent": 1, "rtts": [None], "error": _("no heartbeat")}]
        )
    return len(late)


@router.post("/monitors/{mid}/push-token")
def regenerate(request: Request, mid: int, user: dict = Depends(current_user)):
    from .services import ServiceError  # here, not at the top: the services import this module
    from .services import monitors as monitor_service

    try:
        with db.conn() as c:
            request.session["new_push_url"] = monitor_service.new_push_url(c, user, mid)
    except ServiceError:
        raise HTTPException(404, "Not a push monitor") from None
    flash(request, _("New push URL created. Copy it now: it can't be shown again, and the old one stopped working."),
          "success")  # fmt: skip
    return RedirectResponse(f"/monitors/{mid}", status_code=303)
