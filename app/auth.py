# SPDX-License-Identifier: AGPL-3.0-or-later
"""Login: local username/password + OIDC (any standard provider)."""

import logging
import time

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse

from . import audit, db, login_security
from .config import settings
from .i18n import LANGUAGES, _, set_language
from .security import hash_password, verify_password
from .web import THEMES, current_user, flash, render, safe_next

log = logging.getLogger(__name__)
router = APIRouter()

oauth = OAuth()
if settings.oidc_enabled:
    oauth.register(
        "oidc",
        server_metadata_url=f"{settings.oidc_issuer}/.well-known/openid-configuration",
        client_id=settings.oidc_client_id,
        client_secret=settings.oidc_client_secret,
        client_kwargs={"scope": settings.oidc_scopes},
    )


def normalize_groups(claim) -> set[str]:
    """Groups claim -> set of names. Accepts a list or a single string; strips Keycloak's leading '/'."""
    if not claim:
        return set()
    if isinstance(claim, str):
        claim = [claim]
    return {str(g).strip().strip("/") for g in claim if str(g).strip()}


def group_allowed(groups: set[str], is_admin: bool) -> bool:
    """With OIDC_ALLOWED_GROUPS set, only members (or admins) may log in."""
    if not settings.oidc_allowed_groups or is_admin:
        return True
    return bool(groups & set(settings.oidc_allowed_groups))


def _login(request: Request, user_id: int) -> None:
    nxt = request.session.get("next")
    request.session.clear()  # avoid session fixation
    request.session["uid"] = user_id
    request.session["seen"] = int(time.time())
    if nxt:
        request.session["next"] = nxt
    with db.conn() as c:
        prefs = c.execute(
            """UPDATE users SET last_login = now() WHERE id = %s
               RETURNING username, language, theme, session_epoch""",
            (user_id,),
        ).fetchone()
        login_security.clear_failures(c, prefs["username"])
    request.session["epoch"] = prefs["session_epoch"]
    for key, value in (("lang", prefs["language"]), ("theme", prefs["theme"])):
        if value:
            request.session[key] = value  # the account's choice, in every browser


def client_ip(request: Request) -> str:
    """The client's address (uvicorn takes it from X-Forwarded-For behind the proxy)."""
    return request.client.host if request.client else ""


def _locked(request: Request, c, username: str, template: str = "login.html", **ctx):
    """A refusal page if this name or address is locked out, else None."""
    wait = login_security.locked_for(c, username, client_ip(request))
    if not wait:
        return None
    flash(request, _("Too many failed attempts. Try again in {n} minute(s).", n=max(1, round(wait / 60))), "error")
    return render(request, template, status_code=429, **ctx)


PENDING_SECONDS = 300  # time to enter the second factor after the password


@router.get("/login")
def login_page(request: Request, next_url: str | None = Query(None, alias="next")):
    if next_url:
        request.session["next"] = safe_next(next_url)
    return render(request, "login.html")


@router.post("/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    if not settings.local_login_enabled:
        flash(request, _("Local login is disabled – use SSO."), "error")
        return RedirectResponse("/login", status_code=303)
    username = username.strip()
    with db.conn() as c:
        if refusal := _locked(request, c, username):
            return refusal
        user = c.execute("SELECT * FROM users WHERE username = %s AND auth_source = 'local'", (username,)).fetchone()
        if not user or not verify_password(password, user["password_hash"]):
            login_security.record_failure(c, username, client_ip(request))
            flash(request, _("Wrong username or password."), "error")
            return render(request, "login.html", status_code=401)
        if user["disabled"]:
            flash(request, _("Your account is disabled. Contact an administrator."), "error")
            return render(request, "login.html", status_code=403)
        second_factor = login_security.has_two_factor(c, user)
    if second_factor:
        request.session["pending"] = {"uid": user["id"], "at": int(time.time())}
        return RedirectResponse("/login/verify", status_code=303)
    _login(request, user["id"])
    return RedirectResponse(safe_next(request.session.pop("next", None)), status_code=303)


def pending_user(request: Request) -> dict | None:
    """The user who gave the right password and still owes the second factor, if in time."""
    p = request.session.get("pending") or {}
    if not p or time.time() - p.get("at", 0) > PENDING_SECONDS:
        request.session.pop("pending", None)
        return None
    with db.conn() as c:
        user = c.execute("SELECT * FROM users WHERE id = %s AND NOT disabled", (p["uid"],)).fetchone()
        if user:
            user["has_passkey"] = login_security.has_passkey(c, user["id"])
    return user


@router.get("/login/verify")
def verify_page(request: Request):
    user = pending_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    return render(request, "login_verify.html", pending=user)


@router.post("/login/verify")
def verify_submit(request: Request, code: str = Form("")):
    """An authenticator-app code, or one of the recovery codes."""
    user = pending_user(request)
    if not user:
        flash(request, _("That took too long. Log in again."), "error")
        return RedirectResponse("/login", status_code=303)
    with db.conn() as c:
        if refusal := _locked(request, c, user["username"], "login_verify.html", pending=user):
            return refusal
        left = None
        ok = bool(user["totp_secret"]) and login_security.use_totp(c, user, code)
        if not ok:
            left = login_security.use_recovery_code(c, user["id"], code)
            ok = left is not None
        if not ok:
            login_security.record_failure(c, user["username"], client_ip(request))
            flash(request, _("That code isn't right. Check the time on your phone, or use a recovery code."), "error")
            return render(request, "login_verify.html", pending=user, status_code=401)
        if left is not None:
            audit.record(c, user, "use_recovery_code", "user", user["id"], user["username"], {"left": left})
    _login(request, user["id"])
    if left is not None:
        flash(request, _("You logged in with a recovery code; {n} left. Make new ones on the Security page.", n=left),
              "info")  # fmt: skip
    return RedirectResponse(safe_next(request.session.pop("next", None)), status_code=303)


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# --------------------------------------------------------------------------- #
# OIDC
# --------------------------------------------------------------------------- #
@router.get("/auth/oidc/login")
async def oidc_login(request: Request):
    if not settings.oidc_enabled:
        return RedirectResponse("/login", status_code=303)
    return await oauth.oidc.authorize_redirect(request, f"{settings.base_url}/auth/oidc/callback")


@router.get("/auth/oidc/callback")
async def oidc_callback(request: Request):
    if not settings.oidc_enabled:
        return RedirectResponse("/login", status_code=303)
    try:
        token = await oauth.oidc.authorize_access_token(request)
    except OAuthError as e:
        log.warning("OIDC login failed: %s", e)
        flash(request, _("SSO login failed: {error}", error=e.error), "error")
        return RedirectResponse("/login", status_code=303)

    info = token.get("userinfo") or await oauth.oidc.userinfo(token=token)
    sub = info["sub"]
    email = info.get("email") or ""
    wanted = info.get("preferred_username") or email or sub
    groups = normalize_groups(info.get(settings.oidc_groups_claim))
    admin_group = settings.oidc_admin_group.strip("/")
    is_admin_claim = bool(admin_group) and admin_group in groups

    if not group_allowed(groups, is_admin_claim):
        log.warning("OIDC login refused for %s: not in OIDC_ALLOWED_GROUPS (groups=%s)", wanted, sorted(groups))
        flash(request, _("Your account is not allowed to use Ping Observe. Ask an administrator for access."), "error")
        return RedirectResponse("/login", status_code=303)

    with db.conn() as c:
        user = c.execute("SELECT * FROM users WHERE oidc_sub = %s", (sub,)).fetchone()
        if user and user["disabled"]:
            log.warning("OIDC login refused for disabled user %s", user["username"])
            flash(request, _("Your account is disabled. Contact an administrator."), "error")
            return RedirectResponse("/login", status_code=303)
        if user:
            # Group membership in the IdP is authoritative when OIDC_ADMIN_GROUP is set.
            is_admin = is_admin_claim if settings.oidc_admin_group else user["is_admin"]
            c.execute(
                "UPDATE users SET email = %s, is_admin = %s WHERE id = %s",
                (email, is_admin, user["id"]),
            )
            uid = user["id"]
        else:
            username = wanted
            # Never take over an existing (e.g. local) account with the same name.
            if c.execute("SELECT 1 FROM users WHERE username = %s", (username,)).fetchone():
                username = f"{wanted}-{sub[:8]}"
            uid = c.execute(
                """INSERT INTO users (username, email, is_admin, auth_source, oidc_sub)
                   VALUES (%s, %s, %s, 'oidc', %s) RETURNING id""",
                (username, email, is_admin_claim, sub),
            ).fetchone()["id"]
            log.info("Created OIDC user %s (admin=%s)", username, is_admin_claim)
    _login(request, uid)
    return RedirectResponse(safe_next(request.session.pop("next", None)), status_code=303)


# --------------------------------------------------------------------------- #
# Own account
# --------------------------------------------------------------------------- #
@router.get("/account")
def account_page(request: Request, user: dict = Depends(current_user)):
    return render(request, "account.html", user, themes=THEMES)


@router.post("/account")
def account_submit(
    request: Request,
    language: str = Form(""),
    theme: str = Form(""),
    email: str = Form(""),
    user: dict = Depends(current_user),
):
    """Preferences saved on the account, and the email of a local user (SSO users get theirs from the provider)."""
    language = language if language in LANGUAGES else None
    theme = theme if theme in THEMES else None
    email = email.strip()
    if user["auth_source"] != "local" or not email:
        email = user["email"]
    elif "@" not in email:
        flash(request, _("'{addr}' is not an email address.", addr=email), "error")
        return RedirectResponse("/account", status_code=303)
    with db.conn() as c:
        c.execute(
            "UPDATE users SET language = %s, theme = %s, email = %s WHERE id = %s",
            (language, theme, email, user["id"]),
        )
    resp = RedirectResponse("/account", status_code=303)
    for key, value in (("lang", language), ("theme", theme)):
        if value:
            request.session[key] = value
            resp.set_cookie(key, value, max_age=60 * 60 * 24 * 365, samesite="lax")
        else:
            request.session.pop(key, None)
            resp.delete_cookie(key)
    if language:
        set_language(language)  # so the confirmation is in the new language
    flash(request, _("Saved."), "success")
    return resp


@router.get("/account/password")
def password_page(request: Request, user: dict = Depends(current_user)):
    if not user["must_change_password"]:
        return RedirectResponse("/account", status_code=303)
    return render(request, "password.html", user)


@router.post("/account/password")
def password_submit(
    request: Request,
    current: str = Form(""),
    new: str = Form(...),
    confirm: str = Form(...),
    email: str = Form(""),
    user: dict = Depends(current_user),
):
    if user["auth_source"] != "local":
        flash(request, _("Your password is managed by SSO."), "error")
        return RedirectResponse("/", status_code=303)
    errors = []
    if not verify_password(current, user["password_hash"]):
        errors.append(_("Current password is wrong."))
    if len(new) < 8:
        errors.append(_("New password must be at least 8 characters."))
    if new != confirm:
        errors.append(_("Passwords do not match."))
    if new == current:
        errors.append(_("New password must be different from the current one."))
    if errors:
        for e in errors:
            flash(request, e, "error")
        if user["must_change_password"]:
            return render(request, "password.html", user, status_code=400)
        return RedirectResponse("/account", status_code=303)
    with db.conn() as c:
        c.execute(
            """UPDATE users SET password_hash = %s, must_change_password = FALSE,
                   email = CASE WHEN %s <> '' THEN %s ELSE email END
               WHERE id = %s""",
            (hash_password(new), email.strip(), email.strip(), user["id"]),
        )
        # Anyone else logged in with the old password is logged out.
        request.session["epoch"] = login_security.end_other_sessions(c, user["id"])
        audit.record(c, user, "change_password", "user", user["id"], user["username"])
    flash(request, _("Password changed."), "success")
    return RedirectResponse("/" if user["must_change_password"] else "/account", status_code=303)
