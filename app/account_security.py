# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Security page of a user's own account: authenticator app, passkeys, recovery codes, sessions.

Two-factor login is for local accounts; SSO users get theirs from the identity provider. Recovery
codes are made with the first second factor and shown once; each logs in once in place of a code.
"""

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from . import audit, db, login_security
from .i18n import _
from .security import verify_password
from .web import current_user, flash, render

router = APIRouter()
HERE = "/account/security"


def _back() -> RedirectResponse:
    return RedirectResponse(HERE, status_code=303)


def _local_only(request: Request, user: dict) -> RedirectResponse | None:
    if user["auth_source"] != "local":
        flash(request, _("Two-factor login is set up at your single sign-on provider."), "error")
        return _back()
    return None


def _new_codes(request: Request, c, user: dict) -> None:
    shown, hashed = login_security.new_recovery_codes()
    c.execute("UPDATE users SET recovery_codes = %s WHERE id = %s", (hashed, user["id"]))
    request.session["new_recovery_codes"] = shown


def _ensure_codes(request: Request, c, user: dict) -> None:
    """The first second factor comes with recovery codes."""
    if not c.execute("SELECT cardinality(recovery_codes) AS n FROM users WHERE id = %s", (user["id"],)).fetchone()["n"]:
        _new_codes(request, c, user)


def _forget_codes_if_no_factor(c, uid: int) -> None:
    c.execute(
        """UPDATE users SET recovery_codes = '{}' WHERE id = %s AND totp_secret IS NULL
           AND NOT EXISTS (SELECT 1 FROM passkeys WHERE user_id = %s)""",
        (uid, uid),
    )


@router.get(HERE)
def security_page(request: Request, user: dict = Depends(current_user)):
    with db.conn() as c:
        passkeys = c.execute(
            "SELECT id, name, created_at, last_used FROM passkeys WHERE user_id = %s ORDER BY created_at", (user["id"],)
        ).fetchall()
    setup = request.session.get("totp_setup")
    qr = login_security.qr_svg(login_security.totp_uri(setup, user["username"])) if setup else None
    return render(request, "account_security.html", user, passkeys=passkeys, totp_setup=setup, qr=qr,
                  codes_left=len(user["recovery_codes"]),
                  new_codes=request.session.pop("new_recovery_codes", None))  # fmt: skip


@router.post("/account/totp/start")
def totp_start(request: Request, user: dict = Depends(current_user)):
    if refusal := _local_only(request, user):
        return refusal
    request.session["totp_setup"] = login_security.new_totp_secret()
    return _back()


@router.post("/account/totp/cancel")
def totp_cancel(request: Request, user: dict = Depends(current_user)):
    request.session.pop("totp_setup", None)
    return _back()


@router.post("/account/totp")
def totp_confirm(request: Request, code: str = Form(""), user: dict = Depends(current_user)):
    """The first code from the app proves it was set up right; only then is the secret saved."""
    secret = request.session.get("totp_setup")
    if not secret or (refusal := _local_only(request, user)):
        return refusal or _back()
    step = login_security.check_totp(secret, code)
    if step is None:
        flash(request, _("That code isn't right. Check the time on your phone and try the next code."), "error")
        return _back()
    with db.conn() as c:
        c.execute("UPDATE users SET totp_secret = %s, totp_last_step = %s WHERE id = %s", (secret, step, user["id"]))
        _ensure_codes(request, c, user)
        audit.record(c, user, "enable_totp", "user", user["id"], user["username"])
    request.session.pop("totp_setup", None)
    flash(request, _("Two-factor login is on. You'll be asked for a code after your password."), "success")
    return _back()


@router.post("/account/totp/disable")
def totp_disable(request: Request, password: str = Form(""), user: dict = Depends(current_user)):
    if not verify_password(password, user["password_hash"]):
        flash(request, _("Current password is wrong."), "error")
        return _back()
    with db.conn() as c:
        c.execute("UPDATE users SET totp_secret = NULL, totp_last_step = 0 WHERE id = %s", (user["id"],))
        _forget_codes_if_no_factor(c, user["id"])
        audit.record(c, user, "disable_totp", "user", user["id"], user["username"])
    flash(request, _("The authenticator app is no longer used to log in."), "success")
    return _back()


@router.post("/account/recovery")
def recovery_new(request: Request, user: dict = Depends(current_user)):
    if not (user["totp_secret"] or user["has_passkey"]):
        return _back()
    with db.conn() as c:
        _new_codes(request, c, user)
        audit.record(c, user, "new_recovery_codes", "user", user["id"], user["username"])
    flash(request, _("New recovery codes made; the old ones no longer work."), "success")
    return _back()


@router.post("/account/passkeys/added")
def passkey_added(request: Request, user: dict = Depends(current_user)):
    """Called by the page after a passkey was registered: recovery codes come with the first one."""
    with db.conn() as c:
        if login_security.has_passkey(c, user["id"]):
            _ensure_codes(request, c, user)
    flash(request, _("Passkey added."), "success")
    return _back()


@router.post("/account/passkeys/{pid}/delete")
def passkey_delete(request: Request, pid: int, user: dict = Depends(current_user)):
    with db.conn() as c:
        row = c.execute(
            "DELETE FROM passkeys WHERE id = %s AND user_id = %s RETURNING name", (pid, user["id"])
        ).fetchone()
        if row:
            _forget_codes_if_no_factor(c, user["id"])
            audit.record(c, user, "remove_passkey", "user", user["id"], user["username"], {"name": row["name"]})
    if row:
        flash(request, _("Passkey '{name}' removed.", name=row["name"]), "success")
    return _back()


@router.post("/account/logout-everywhere")
def logout_everywhere(request: Request, user: dict = Depends(current_user)):
    with db.conn() as c:
        request.session["epoch"] = login_security.end_other_sessions(c, user["id"])
        audit.record(c, user, "logout_everywhere", "user", user["id"], user["username"])
    flash(request, _("Every other session is logged out."), "success")
    return _back()
