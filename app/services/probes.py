# SPDX-License-Identifier: AGPL-3.0-or-later
"""Probes (measuring locations): add, change, new token, delete. Health checks are in app/probes_admin.py.

Probe 1 is the built-in probe: only its description can change, its token follows SECRET_KEY and it
can't be deleted. Secrets (the probe token, the pull secret) are returned once, when they are made.
"""

import secrets

from .. import audit
from ..i18n import _
from ..probes import valid_host
from ..security import hash_token
from . import Invalid, NotFound, as_form

BUILT_IN = 1
EDITABLE = ("name", "description", "pull_url", "enabled")


def parse_form(form) -> tuple[dict, list[str]]:
    from .. import probes_admin as health  # here: that module imports this one

    d = {
        "name": (form.get("name") or "").strip(),
        "description": (form.get("description") or "").strip(),
        "pull_url": (form.get("pull_url") or "").strip().rstrip("/"),
        "enabled": form.get("enabled") == "on",
    }
    errors = []
    if not d["name"] or len(d["name"]) > health.NAME_MAX or not valid_host(d["name"].replace(" ", "-")):
        errors.append(_("Give the probe a short name, e.g. rvk-1 or akureyri."))
    if d["pull_url"] and not d["pull_url"].startswith(("https://", "http://")):
        errors.append(_("The pull URL must start with https:// or http://."))
    return d, errors


def get(c, pid: int) -> dict:
    p = c.execute("SELECT * FROM probes WHERE id = %s", (pid,)).fetchone()
    if p is None:
        raise NotFound(_("No such probe."))
    return p


def public(p: dict) -> dict:
    """A probe for API output, without token hash or pull secret."""
    from .. import probes_admin as health  # here: that module imports this one

    keys = ("id", "name", "kind", "description", "enabled", "last_seen", "version", "pull_url")
    return {k: p.get(k) for k in keys} | {"online": p["id"] == BUILT_IN or health.is_online(p)}


def _valid(form) -> dict:
    d, errors = parse_form(form if hasattr(form, "getlist") else as_form(dict(form)))
    if errors:
        raise Invalid(errors=errors)
    return d


def create(c, actor: dict, form) -> tuple[dict, dict]:
    """Returns the probe and its secrets ``{"token", "pull_secret"}``, which can't be seen again."""
    from .. import probes_admin as health  # here: that module imports this one

    d = _valid(form)
    with c.transaction():
        if c.execute("SELECT 1 FROM probes WHERE lower(name) = lower(%s)", (d["name"],)).fetchone():
            raise Invalid(_("A probe with that name exists."))
        token = health.new_token()
        pull_secret = secrets.token_urlsafe(32) if d["pull_url"] else None
        pid = c.execute(
            """INSERT INTO probes (name, description, kind, token_hash, pull_url, pull_secret, enabled)
               VALUES (%s, %s, 'remote', %s, %s, %s, TRUE) RETURNING id""",
            (d["name"], d["description"], hash_token(token), d["pull_url"], pull_secret),
        ).fetchone()["id"]
        audit.record(c, actor, "create", "probe", pid, d["name"])
        return get(c, pid), {"token": token, "pull_secret": pull_secret}


def update(c, actor: dict, pid: int, form) -> tuple[dict, str | None]:
    """Returns the probe, and a pull secret if a pull URL was set for the first time (shown once)."""
    with c.transaction():
        p = get(c, pid)
        if pid == BUILT_IN:  # only the description can change
            form = form if hasattr(form, "getlist") else as_form(dict(form))
            d = {"name": p["name"], "description": (form.get("description") or "").strip(), "pull_url": "",
                 "enabled": True}  # fmt: skip
        else:
            d = _valid(form)
        if (
            d["name"].lower() != p["name"].lower()
            and c.execute(
                "SELECT 1 FROM probes WHERE lower(name) = lower(%s) AND id <> %s", (d["name"], pid)
            ).fetchone()
        ):
            raise Invalid(_("A probe with that name exists."))
        pull_secret = p["pull_secret"] or (secrets.token_urlsafe(32) if d["pull_url"] else None)
        c.execute(
            """UPDATE probes SET name=%s, description=%s, pull_url=%s, pull_secret=%s, enabled=%s, pull_revision=0
               WHERE id=%s""",
            (d["name"], d["description"], d["pull_url"], pull_secret if d["pull_url"] else None, d["enabled"], pid),
        )
        audit.record(c, actor, "update", "probe", pid, d["name"], audit.diff(p, d, EDITABLE))
        new_secret = pull_secret if d["pull_url"] and not p["pull_secret"] else None
        return get(c, pid), new_secret


def new_token(c, actor: dict, pid: int) -> tuple[dict, dict]:
    """A new token (and pull secret, for a pull probe); the old ones stop working."""
    from .. import probes_admin as health  # here: that module imports this one

    if pid == BUILT_IN:
        raise Invalid(_("The built-in probe's token follows SECRET_KEY."))
    with c.transaction():
        p = get(c, pid)
        token = health.new_token()
        pull_secret = secrets.token_urlsafe(32) if p["pull_url"] else None
        c.execute("UPDATE probes SET token_hash = %s, pull_secret = %s, pull_revision = 0 WHERE id = %s",
                  (hash_token(token), pull_secret, pid))  # fmt: skip
        audit.record(c, actor, "new_token", "probe", pid, p["name"])
        return p, {"token": token, "pull_secret": pull_secret}


def delete(c, actor: dict, pid: int) -> dict:
    """Monitors measured only from this probe fall back to the built-in one; measurements are kept."""
    if pid == BUILT_IN:
        raise Invalid(_("The built-in probe can't be deleted."))
    with c.transaction():
        p = get(c, pid)
        c.execute(
            """UPDATE monitors SET probe_ids = CASE WHEN probe_ids = ARRAY[%s]::smallint[] THEN '{1}'
                                               ELSE array_remove(probe_ids, %s::smallint) END
               WHERE %s = ANY(probe_ids)""",
            (pid, pid, pid),
        )
        c.execute("DELETE FROM probes WHERE id = %s", (pid,))
        audit.record(c, actor, "delete", "probe", pid, p["name"])
        return p
