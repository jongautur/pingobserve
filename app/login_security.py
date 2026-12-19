# SPDX-License-Identifier: AGPL-3.0-or-later
"""Login security: rate limiting, authenticator-app codes (TOTP) and recovery codes.

Rate limiting counts failed passwords and codes in Postgres, per username and per address, so it
holds across web processes. After USER_LIMIT failures for a name (or IP_LIMIT from one address)
within the last hour, logins are refused for a minute, then 2, 4, 8 … up to an hour after each
further failure. A lockout is refused before the password is checked, whether or not the user exists.

TOTP follows RFC 6238 (30-second steps, 6 digits, SHA-1: what every authenticator app does). A
code is accepted for the current step and one either side, and only once.
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from . import audit
from .security import hash_token

USER_LIMIT = 5
IP_LIMIT = 20
WINDOW = timedelta(hours=1)
MAX_LOCK = timedelta(hours=1)
STEP = 30
RECOVERY_CODES = 10
ISSUER = "Ping Observe"


# --------------------------------------------------------------------------- rate limiting
def _lock(n: int, limit: int, last: datetime | None, now: datetime) -> int:
    if n < limit or last is None:
        return 0
    until = last + min(timedelta(minutes=2 ** (n - limit)), MAX_LOCK)
    return max(0, int((until - now).total_seconds()))


def locked_for(c, username: str, ip: str, now: datetime | None = None) -> int:
    """Seconds until another attempt is allowed (0 = now)."""
    now = now or datetime.now(UTC)
    since = now - WINDOW
    by_user = c.execute(
        "SELECT count(*) AS n, max(time) AS last FROM login_failures WHERE lower(username) = lower(%s) AND time > %s",
        (username, since),
    ).fetchone()
    by_ip = c.execute(
        "SELECT count(*) AS n, max(time) AS last FROM login_failures WHERE ip = %s AND time > %s", (ip, since)
    ).fetchone()
    return max(
        _lock(by_user["n"], USER_LIMIT, by_user["last"], now) if username else 0,
        _lock(by_ip["n"], IP_LIMIT, by_ip["last"], now) if ip else 0,
    )


def record_failure(c, username: str, ip: str) -> None:
    """Count a failed password or code; the attempt that starts a lockout is audited."""
    c.execute("DELETE FROM login_failures WHERE time < now() - interval '1 day'")
    c.execute("INSERT INTO login_failures (username, ip) VALUES (%s, %s)", (username, ip))
    since = datetime.now(UTC) - WINDOW
    n_user = c.execute(
        "SELECT count(*) AS n FROM login_failures WHERE lower(username) = lower(%s) AND time > %s", (username, since)
    ).fetchone()["n"]
    n_ip = c.execute("SELECT count(*) AS n FROM login_failures WHERE ip = %s AND time > %s", (ip, since)).fetchone()[
        "n"
    ]
    if username and n_user == USER_LIMIT:
        audit.record(c, None, "lockout", "login", None, username, {"ip": ip, "failures": n_user})
    if ip and n_ip == IP_LIMIT:
        audit.record(c, None, "lockout", "login", None, ip, {"ip": ip, "failures": n_ip})


def clear_failures(c, username: str) -> None:
    c.execute("DELETE FROM login_failures WHERE lower(username) = lower(%s)", (username,))


# --------------------------------------------------------------------------- TOTP
def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def check_totp(secret: str, code: str, last_step: int = 0, now: float | None = None) -> int | None:
    """The step the code belongs to, if it is valid and newer than ``last_step``; else None."""
    code = "".join(ch for ch in code or "" if ch.isdigit())
    if len(code) != 6 or not secret:
        return None
    current = int((now if now is not None else time.time()) // STEP)
    for step in (current - 1, current, current + 1):
        if step > last_step and hmac.compare_digest(totp(secret, step), code):
            return step
    return None


def totp_uri(secret: str, username: str) -> str:
    label = quote(f"{ISSUER}:{username}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(ISSUER)}&digits=6&period={STEP}"


def qr_svg(text: str) -> str:
    """An inline SVG QR code, black on white so every camera reads it in either theme."""
    import segno

    return segno.make(text, error="m").svg_inline(scale=5, border=2, dark="#000", light="#fff")


def use_totp(c, user: dict, code: str) -> bool:
    step = check_totp(user["totp_secret"], code, user["totp_last_step"])
    if step is None:
        return False
    # Only one request can move the step forward, so a code can't be used twice, even at once.
    row = c.execute(
        "UPDATE users SET totp_last_step = %s WHERE id = %s AND totp_last_step < %s RETURNING id",
        (step, user["id"], step),
    ).fetchone()
    return row is not None


# --------------------------------------------------------------------------- recovery codes
def _normal(code: str) -> str:
    return "".join(ch for ch in (code or "").lower() if ch.isalnum())


def new_recovery_codes() -> tuple[list[str], list[str]]:
    """Ten codes like ``k7m2-x9qp``, and their hashes to store."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    codes = ["".join(secrets.choice(alphabet) for _ in range(8)) for _ in range(RECOVERY_CODES)]
    shown = [f"{c[:4]}-{c[4:]}" for c in codes]
    return shown, [hash_token(c) for c in codes]


def use_recovery_code(c, uid: int, code: str) -> int | None:
    """Spend a recovery code; returns how many are left, or None if it wasn't one."""
    h = hash_token(_normal(code))
    row = c.execute(
        """UPDATE users SET recovery_codes = array_remove(recovery_codes, %s)
           WHERE id = %s AND %s = ANY(recovery_codes) RETURNING cardinality(recovery_codes) AS left""",
        (h, uid, h),
    ).fetchone()
    return row["left"] if row else None


# --------------------------------------------------------------------------- state of a user
def has_two_factor(c, user: dict) -> bool:
    return bool(user.get("totp_secret")) or has_passkey(c, user["id"])


def has_passkey(c, uid: int) -> bool:
    return c.execute("SELECT 1 FROM passkeys WHERE user_id = %s LIMIT 1", (uid,)).fetchone() is not None


def end_other_sessions(c, uid: int) -> int:
    """Raise the user's session generation: every session but the caller's (which takes the new
    value) is logged out on its next request. Returns the new generation."""
    return c.execute(
        "UPDATE users SET session_epoch = session_epoch + 1 WHERE id = %s RETURNING session_epoch", (uid,)
    ).fetchone()["session_epoch"]
