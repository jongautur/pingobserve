# SPDX-License-Identifier: AGPL-3.0-or-later
"""The API token pages in Settings (admins). Tokens are shown once; only their hash is stored."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from .. import audit, db
from ..i18n import _
from ..security import hash_token
from ..web import admin_user, flash, render
from . import SCOPES, new_token

ui = APIRouter()


@ui.get("/settings/tokens")
def tokens_page(request: Request, user: dict = Depends(admin_user)):
    with db.conn() as c:
        tokens = c.execute(
            """SELECT t.*, u.username FROM api_tokens t LEFT JOIN users u ON u.id = t.user_id
               WHERE t.revoked_at IS NULL ORDER BY t.created_at DESC"""
        ).fetchall()
    return render(request, "tokens.html", user, tokens=tokens, scopes=SCOPES,
                  new_token=request.session.pop("new_api_token", None))  # fmt: skip


@ui.post("/settings/tokens")
async def token_create(request: Request, user: dict = Depends(admin_user)):
    form = await request.form()
    name = (form.get("name") or "").strip()[:80]
    scope = form.get("scope") if form.get("scope") in SCOPES else "read"
    if not name:
        flash(request, _("Give the token a name, e.g. what will use it."), "error")
        return RedirectResponse("/settings/tokens", status_code=303)
    token = new_token()
    with db.conn() as c:
        with c.transaction():
            tid = c.execute(
                "INSERT INTO api_tokens (name, token_hash, scope, user_id) VALUES (%s, %s, %s, %s) RETURNING id",
                (name, hash_token(token), scope, user["id"]),
            ).fetchone()["id"]
            audit.record(c, user, "create", "token", tid, f"{name} ({scope})")
    request.session["new_api_token"] = token
    return RedirectResponse("/settings/tokens", status_code=303)


@ui.post("/settings/tokens/{tid}/revoke")
def token_revoke(request: Request, tid: int, user: dict = Depends(admin_user)):
    with db.conn() as c:
        with c.transaction():
            row = c.execute(
                "UPDATE api_tokens SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL RETURNING name", (tid,)
            ).fetchone()
            if row:
                audit.record(c, user, "revoke", "token", tid, row["name"])
    if row:
        flash(request, _("Token '{name}' revoked.", name=row["name"]), "success")
    return RedirectResponse("/settings/tokens", status_code=303)
