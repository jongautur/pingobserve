# SPDX-License-Identifier: AGPL-3.0-or-later
"""Login: local username/password + OIDC (any standard provider)."""

import logging

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse

from . import db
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
    if nxt:
        request.session["next"] = nxt
    with db.conn() as c:
        prefs = c.execute(
            "UPDATE users SET last_login = now() WHERE id = %s RETURNING language, theme", (user_id,)
        ).fetchone()
    for key, value in (("lang", prefs["language"]), ("theme", prefs["theme"])):
        if value:
            request.session[key] = value  # the account's choice, in every browser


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
    with db.conn() as c:
        user = c.execute(
            "SELECT * FROM users WHERE username = %s AND auth_source = 'local'", (username.strip(),)
        ).fetchone()
    if not user or not verify_password(password, user["password_hash"]):
        flash(request, _("Wrong username or password."), "error")
        return render(request, "login.html", status_code=401)
    if user["disabled"]:
        flash(request, _("Your account is disabled. Contact an administrator."), "error")
        return render(request, "login.html", status_code=403)
    _login(request, user["id"])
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
    flash(request, _("Password changed."), "success")
    return RedirectResponse("/" if user["must_change_password"] else "/account", status_code=303)
