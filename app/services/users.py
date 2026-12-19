# SPDX-License-Identifier: AGPL-3.0-or-later
"""User accounts (admins): create, grant or revoke admin, disable, reset password, delete.

An admin can't remove their own admin rights, disable or delete themselves, so there is always
someone left who can manage the rest. Temporary passwords are returned once.
"""

import secrets

from .. import audit, login_security
from ..i18n import _
from ..security import hash_password
from . import Forbidden, Invalid, NotFound

PUBLIC = ("id", "username", "email", "is_admin", "disabled", "auth_source", "must_change_password", "created_at",
          "last_login")  # fmt: skip


def public(u: dict) -> dict:
    return {k: u.get(k) for k in PUBLIC} | {"two_factor": bool(u.get("totp_secret")) or bool(u.get("passkeys"))}


def get(c, uid: int) -> dict:
    u = c.execute("SELECT * FROM users WHERE id = %s", (uid,)).fetchone()
    if not u:
        raise NotFound(_("No such user."))
    return u


def _not_self(actor: dict, uid: int, message: str) -> None:
    if actor.get("id") == uid:
        raise Forbidden(message)


def create(c, actor: dict, username: str, email: str = "", is_admin: bool = False) -> tuple[dict, str]:
    """A local user who must change the returned temporary password at first login."""
    username, email = (username or "").strip(), (email or "").strip()
    if not username:
        raise Invalid(_("Username is required."))
    if email and "@" not in email:
        raise Invalid(_("Enter a valid email address."))
    temp = secrets.token_urlsafe(9)
    with c.transaction():
        if c.execute("SELECT 1 FROM users WHERE username = %s", (username,)).fetchone():
            raise Invalid(_("User '{username}' already exists.", username=username))
        uid = c.execute(
            """INSERT INTO users (username, email, password_hash, is_admin, must_change_password)
               VALUES (%s, %s, %s, %s, TRUE) RETURNING id""",
            (username, email, hash_password(temp), is_admin),
        ).fetchone()["id"]
        audit.record(c, actor, "create", "user", uid, username, {"admin": is_admin})
        return get(c, uid), temp


def set_admin(c, actor: dict, uid: int, is_admin: bool | None = None) -> dict:
    """Grant (True) or revoke (False) admin rights; None toggles."""
    _not_self(actor, uid, _("You can't remove your own admin rights."))
    with c.transaction():
        u = get(c, uid)
        is_admin = (not u["is_admin"]) if is_admin is None else is_admin
        c.execute("UPDATE users SET is_admin = %s WHERE id = %s", (is_admin, uid))
        audit.record(c, actor, "grant_admin" if is_admin else "revoke_admin", "user", uid, u["username"])
        return get(c, uid)


def set_disabled(c, actor: dict, uid: int, disabled: bool | None = None) -> dict:
    """Disable (logs the user out and stops their API tokens) or enable; None toggles."""
    _not_self(actor, uid, _("You can't disable yourself."))
    with c.transaction():
        u = get(c, uid)
        disabled = (not u["disabled"]) if disabled is None else disabled
        c.execute("UPDATE users SET disabled = %s WHERE id = %s", (disabled, uid))
        audit.record(c, actor, "disable" if disabled else "enable", "user", uid, u["username"])
        return get(c, uid)


def reset_password(c, actor: dict, uid: int) -> tuple[dict, str]:
    """A new temporary password for a local user (single sign-on users have none)."""
    with c.transaction():
        u = get(c, uid)
        if u["auth_source"] != "local":
            raise Invalid(_("This user logs in with single sign-on and has no password here."))
        temp = secrets.token_urlsafe(9)
        c.execute("UPDATE users SET password_hash = %s, must_change_password = TRUE WHERE id = %s",
                  (hash_password(temp), uid))  # fmt: skip
        login_security.end_other_sessions(c, uid)  # whoever had the old password is logged out
        audit.record(c, actor, "reset_password", "user", uid, u["username"])
        return u, temp


def reset_two_factor(c, actor: dict, uid: int) -> dict:
    """For a user who lost their phone and recovery codes: removes the authenticator app, passkeys
    and recovery codes, so the password alone logs in again (until they set it up anew)."""
    with c.transaction():
        u = get(c, uid)
        c.execute("UPDATE users SET totp_secret = NULL, totp_last_step = 0, recovery_codes = '{}' WHERE id = %s",
                  (uid,))  # fmt: skip
        n = c.execute("DELETE FROM passkeys WHERE user_id = %s", (uid,)).rowcount
        login_security.end_other_sessions(c, uid)
        audit.record(c, actor, "reset_two_factor", "user", uid, u["username"], {"passkeys": n})
        return get(c, uid)


def delete(c, actor: dict, uid: int) -> dict:
    _not_self(actor, uid, _("You can't delete yourself."))
    with c.transaction():
        u = get(c, uid)
        c.execute("DELETE FROM users WHERE id = %s", (uid,))
        audit.record(c, actor, "delete", "user", uid, u["username"])
        return u
