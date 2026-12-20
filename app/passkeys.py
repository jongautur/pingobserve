# SPDX-License-Identifier: AGPL-3.0-or-later
"""Passkeys (WebAuthn): register on the Security page, log in with one.

A passkey asks the device to verify its user (fingerprint, face, PIN), so it is a whole login on its
own: on the login page without a password, or as the second step after a password. Passkeys belong
to the site in BASE_URL (its host name is the relying party ID), so BASE_URL must be the address
people use. Only local users have passkeys; SSO users log in at their provider.
"""

import json
import time
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from . import audit, db, login_security
from .config import settings
from .i18n import _
from .web import current_user

router = APIRouter()
CHALLENGE_SECONDS = 300
NAME_MAX = 60


def rp_id() -> str:
    return urlparse(settings.base_url).hostname or "localhost"


def origin() -> str:
    u = urlparse(settings.base_url)
    return f"{u.scheme}://{u.netloc}"


def _remember(request: Request, kind: str, challenge: bytes) -> None:
    request.session[f"webauthn_{kind}"] = {"c": bytes_to_base64url(challenge), "at": int(time.time())}


def _challenge(request: Request, kind: str) -> bytes | None:
    """The challenge handed out for this ceremony, once (it is removed when read)."""
    saved = request.session.pop(f"webauthn_{kind}", None) or {}
    if not saved or time.time() - saved.get("at", 0) > CHALLENGE_SECONDS:
        return None
    return base64url_to_bytes(saved["c"])


def _error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _descriptors(rows) -> list[PublicKeyCredentialDescriptor]:
    return [PublicKeyCredentialDescriptor(id=bytes(r["credential_id"])) for r in rows]


# --------------------------------------------------------------------------- registering
@router.post("/account/passkeys/options")
def register_options(request: Request, user: dict = Depends(current_user)):
    if user["auth_source"] != "local":
        return _error(_("Passkeys are for local accounts; you log in with single sign-on."))
    with db.conn() as c:
        existing = c.execute("SELECT credential_id FROM passkeys WHERE user_id = %s", (user["id"],)).fetchall()
    options = generate_registration_options(
        rp_id=rp_id(),
        rp_name="Ping Observe",
        user_name=user["username"],
        user_id=str(user["id"]).encode(),
        user_display_name=user["username"],
        exclude_credentials=_descriptors(existing),
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,  # so it can log in without a username
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )
    _remember(request, "register", options.challenge)
    return JSONResponse(json.loads(options_to_json(options)))


@router.post("/account/passkeys")
async def register(request: Request, user: dict = Depends(current_user)):
    body = await request.json()
    challenge = _challenge(request, "register")
    if not challenge:
        return _error(_("That took too long. Try again."))
    try:
        verified = verify_registration_response(
            credential=body.get("credential"),
            expected_challenge=challenge,
            expected_rp_id=rp_id(),
            expected_origin=origin(),
            require_user_verification=True,
        )
    except Exception as e:  # noqa: BLE001 – the library raises several kinds; all mean "not accepted"
        return _error(_("The passkey wasn't accepted: {error}", error=str(e)[:200]))
    name = str(body.get("name") or "").strip()[:NAME_MAX] or _("Passkey")
    transports = [str(t) for t in (body.get("credential") or {}).get("response", {}).get("transports") or []]
    with db.conn() as c:
        pid = c.execute(
            """INSERT INTO passkeys (user_id, credential_id, public_key, sign_count, transports, name)
               VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (credential_id) DO NOTHING RETURNING id""",
            (user["id"], verified.credential_id, verified.credential_public_key, verified.sign_count, transports, name),
        ).fetchone()
        if not pid:
            return _error(_("This passkey is already registered."))
        audit.record(c, user, "add_passkey", "user", user["id"], user["username"], {"name": name})
    return JSONResponse({"ok": True})


# --------------------------------------------------------------------------- logging in
@router.post("/auth/passkey/options")
def login_options(request: Request):
    """Without a pending password login: any passkey of this site (the device offers its own).
    After a password: only that user's passkeys."""
    from .auth import pending_user

    pending = pending_user(request) if request.session.get("pending") else None
    allow = []
    if pending:
        with db.conn() as c:
            allow = _descriptors(c.execute("SELECT credential_id FROM passkeys WHERE user_id = %s",
                                           (pending["id"],)).fetchall())  # fmt: skip
    options = generate_authentication_options(
        rp_id=rp_id(), allow_credentials=allow, user_verification=UserVerificationRequirement.REQUIRED
    )
    _remember(request, "login", options.challenge)
    return JSONResponse(json.loads(options_to_json(options)))


@router.post("/auth/passkey")
async def login(request: Request):
    from .auth import _login, client_ip, pending_user, safe_next

    body = await request.json()
    credential = body.get("credential") or {}
    challenge = _challenge(request, "login")
    if not challenge:
        return _error(_("That took too long. Try again."))
    ip = client_ip(request)
    try:
        raw_id = base64url_to_bytes(str(credential.get("rawId") or credential.get("id") or ""))
    except Exception:  # noqa: BLE001
        raw_id = b""
    with db.conn() as c:
        if login_security.locked_for(c, "", ip):
            return _error(_("Too many failed attempts. Try again later."), 429)
        row = c.execute(
            """SELECT p.*, u.username, u.disabled, u.auth_source FROM passkeys p JOIN users u ON u.id = p.user_id
               WHERE p.credential_id = %s""",
            (raw_id,),
        ).fetchone()
        pending = pending_user(request) if request.session.get("pending") else None
        if not row or row["disabled"] or row["auth_source"] != "local" or (pending and pending["id"] != row["user_id"]):
            login_security.record_failure(c, "", ip)
            return _error(_("This passkey isn't registered here."), 401)
        try:
            verified = verify_authentication_response(
                credential=credential,
                expected_challenge=challenge,
                expected_rp_id=rp_id(),
                expected_origin=origin(),
                credential_public_key=bytes(row["public_key"]),
                credential_current_sign_count=row["sign_count"],
                require_user_verification=True,
            )
        except Exception as e:  # noqa: BLE001
            login_security.record_failure(c, row["username"], ip)
            return _error(_("The passkey wasn't accepted: {error}", error=str(e)[:200]), 401)
        c.execute("UPDATE passkeys SET sign_count = %s, last_used = now() WHERE id = %s",
                  (verified.new_sign_count, row["id"]))  # fmt: skip
    _login(request, row["user_id"])
    return JSONResponse({"ok": True, "next": safe_next(request.session.pop("next", None))})
