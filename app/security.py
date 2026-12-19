# SPDX-License-Identifier: AGPL-3.0-or-later
"""Password hashing with stdlib scrypt (no extra dependencies), and probe tokens."""

import base64
import hashlib
import hmac
import os

_N, _R, _P = 2**14, 8, 1


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        expected = base64.b64decode(dk)
        got = hashlib.scrypt(
            password.encode(),
            salt=base64.b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
        )
        return hmac.compare_digest(got, expected)
    except (ValueError, TypeError):
        return False


# --------------------------------------------------------------------------- #
# Probe tokens
# --------------------------------------------------------------------------- #
def hash_token(token: str) -> str:
    """Tokens are long and random, so a plain SHA-256 is enough to store them (and to look them up)."""
    return hashlib.sha256(token.encode()).hexdigest()


def local_probe_token(secret_key: str) -> str:
    """Token of the probe built into this server, derived from SECRET_KEY so it needs no setup."""
    return "po_local_" + hmac.new(secret_key.encode(), b"pingobserve-probe:1", hashlib.sha256).hexdigest()
