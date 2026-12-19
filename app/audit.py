# SPDX-License-Identifier: AGPL-3.0-or-later
"""Audit log: who changed what, and when.

Changes made in the web UI and through the API are recorded in the same transaction as the change
itself. The log is kept for AUDIT_RETENTION_DAYS (default 365) and shown to admins at /settings/audit.
"""

from fastapi import APIRouter, Depends, Request
from psycopg.types.json import Jsonb

from . import db
from .config import settings
from .web import admin_user, render

router = APIRouter()

PAGE = 100
TYPES = ("monitor", "channel", "maintenance", "status_page", "incident", "probe", "token", "user", "share_link",
         "settings")  # fmt: skip


def record(c, user: dict | None, action: str, object_type: str, object_id=None, summary: str = "", details=None):
    c.execute(
        """INSERT INTO audit_log (user_id, username, action, object_type, object_id, summary, details)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (
            user["id"] if user and user.get("id") else None,
            (user or {}).get("username", ""),
            action,
            object_type,
            None if object_id is None else str(object_id),
            summary[:500],
            Jsonb(details) if details is not None else None,
        ),
    )


def log(user: dict | None, action: str, object_type: str, object_id=None, summary: str = "", details=None):
    """Record in a transaction of its own, for callers that don't hold one."""
    with db.conn() as c:
        record(c, user, action, object_type, object_id, summary, details)


def diff(old: dict, new: dict, fields) -> dict:
    """What changed between two versions of a row, for the log's details."""
    return {f: [_plain(old.get(f)), _plain(new.get(f))] for f in fields if old.get(f) != new.get(f)}


def _plain(v):
    if v is None or isinstance(v, bool | int | float | str):
        return v
    if isinstance(v, list | tuple):
        return [_plain(x) for x in v]
    return str(v)


def cleanup(c) -> int:
    return c.execute(
        "DELETE FROM audit_log WHERE time < now() - make_interval(days => %s)", (settings.audit_retention_days,)
    ).rowcount


@router.get("/settings/audit")
def audit_page(request: Request, type: str = "", user_q: str = "", before: int = 0,  # noqa: A002
               admin: dict = Depends(admin_user)):  # fmt: skip
    where, args = ["TRUE"], []
    if type in TYPES:
        where.append("object_type = %s")
        args.append(type)
    if user_q:
        where.append("username ILIKE %s")
        args.append(f"%{user_q}%")
    if before:
        where.append("id < %s")
        args.append(before)
    with db.conn() as c:
        rows = c.execute(
            f"SELECT * FROM audit_log WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT {PAGE + 1}", args
        ).fetchall()
    more = len(rows) > PAGE
    return render(request, "audit.html", admin, rows=rows[:PAGE], more=more, types=TYPES, type=type, user_q=user_q)
