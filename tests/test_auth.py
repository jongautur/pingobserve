# SPDX-License-Identifier: AGPL-3.0-or-later
import pytest

from app.auth import group_allowed, normalize_groups
from app.config import settings


def test_normalize_groups():
    assert normalize_groups(None) == set()
    assert normalize_groups([]) == set()
    assert normalize_groups("noc") == {"noc"}
    # Keycloak with "full group path" on sends "/parent/child"-style names
    assert normalize_groups(["/pingobserve-users", " noc ", ""]) == {"pingobserve-users", "noc"}


@pytest.fixture
def allowed(monkeypatch):
    def set_groups(groups):
        monkeypatch.setattr(settings, "oidc_allowed_groups", groups)

    return set_groups


def test_no_allow_list_lets_everyone_in(allowed):
    allowed([])
    assert group_allowed(set(), is_admin=False)


def test_allow_list(allowed):
    allowed(["noc", "support"])
    assert group_allowed({"support", "other"}, is_admin=False)
    assert not group_allowed({"other"}, is_admin=False)
    assert not group_allowed(set(), is_admin=False)


def test_admins_always_allowed(allowed):
    allowed(["noc"])
    assert group_allowed(set(), is_admin=True)
