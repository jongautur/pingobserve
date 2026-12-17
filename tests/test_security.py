# SPDX-License-Identifier: AGPL-3.0-or-later
from app.security import hash_password, verify_password


def test_roundtrip():
    h = hash_password("correct horse")
    assert h.startswith("scrypt$")
    assert verify_password("correct horse", h)
    assert not verify_password("wrong", h)


def test_salted():
    assert hash_password("same") != hash_password("same")


def test_garbage_hash_is_rejected():
    assert not verify_password("x", None)
    assert not verify_password("x", "")
    assert not verify_password("x", "not-a-hash")
    assert not verify_password("x", "bcrypt$1$2$3$4$5")
