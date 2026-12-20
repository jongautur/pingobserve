# SPDX-License-Identifier: AGPL-3.0-or-later
"""Hosts: one machine or device with several checks.

A host has a name and an address. Its checks are ordinary monitors with ``host_id`` set: they
measure the host's address (HTTP checks keep their own URL), and keep their own thresholds,
alerts, graphs and events. Changing the address changes every check that measures it.
"""

from datetime import datetime

from .. import audit
from ..i18n import _
from ..monitor_form import parse_tags
from ..probes import valid_host
from . import Invalid, NotFound
from . import monitors as monitor_service

FIELDS = ("name", "address", "tags", "notes")


def starter_checks(address: str, ping=True, ports=(), https=False, certificate=False) -> list[dict]:
    """The checks "Add host" offers, as monitor fields: ping, TCP ports, an HTTPS check of
    https://<address>/ (its URL can be changed later) and the certificate on port 443."""
    checks = [{"probe": "ping"}] if ping else []
    checks += [{"probe": "tcp", "port": int(p)} for p in ports]
    if https:
        checks.append({"probe": "http", "url": f"https://{address}/"})
    if certificate:
        checks.append({"probe": "tls", "port": 443})
    return checks


def clean(data: dict) -> dict:
    tags = data.get("tags") or []
    return {
        "name": str(data.get("name") or "").strip(),
        "address": str(data.get("address") or "").strip(),
        "tags": parse_tags(tags if isinstance(tags, str) else ",".join(map(str, tags))),
        "notes": str(data.get("notes") or "").strip(),
    }


def _check(c, d: dict, hid: int | None = None) -> None:
    errors = []
    if not d["name"]:
        errors.append(_("Give the host a name."))
    if not valid_host(d["address"]):
        errors.append(_("The address must be a host name or IP address."))
    if not errors and c.execute("SELECT 1 FROM hosts WHERE lower(name) = lower(%s) AND id IS DISTINCT FROM %s",
                                (d["name"], hid)).fetchone():  # fmt: skip
        errors.append(_("A host with that name exists."))
    if errors:
        raise Invalid(errors=errors)


def get(c, hid: int) -> dict:
    h = c.execute("SELECT * FROM hosts WHERE id = %s", (hid,)).fetchone()
    if not h:
        raise NotFound(_("No such host."))
    return h


def checks_of(c, hid: int) -> list[dict]:
    """The host's checks, as the monitor list shows them (phase, muted, maintenance), worst first."""
    return [m for m in monitor_service.listing(c) if m["host_id"] == hid]


PHASE_ORDER = monitor_service.PHASE_ORDER


def worst(checks: list[dict]) -> str:
    """The host's state: its worst check (alert before unknown before ok …); "empty" without checks."""
    if not checks:
        return "empty"
    return min((m["phase"] for m in checks), key=lambda p: PHASE_ORDER.get(p, 9))


def listing(c, rows: list[dict] | None = None) -> list[dict]:
    """Every host with ``checks`` (from ``rows``, a monitor listing) and ``phase``, worst first."""
    rows = monitor_service.listing(c) if rows is None else rows
    hosts = c.execute("SELECT * FROM hosts ORDER BY name").fetchall()
    for h in hosts:
        h["checks"] = [m for m in rows if m["host_id"] == h["id"]]
        h["phase"] = worst(h["checks"])
    hosts.sort(key=lambda h: (PHASE_ORDER.get(h["phase"], 8), h["name"].lower()))
    return hosts


def create(c, actor: dict, data: dict, checks: list[dict] = ()) -> tuple[dict, list[dict]]:
    """A host and, in the same transaction, its checks: each a dict of monitor fields (host_id and
    the address are filled in). Returns the host and the new monitors."""
    d = clean(data)
    with c.transaction():
        _check(c, d)
        hid = c.execute(
            "INSERT INTO hosts (name, address, tags, notes, created_by) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (d["name"], d["address"], d["tags"], d["notes"], actor.get("id")),
        ).fetchone()["id"]
        audit.record(c, actor, "create", "host", hid, d["name"])
        made = []
        for ch in checks:
            values = monitor_service.defaults(enabled=True, alerts_enabled=True, tags=d["tags"]) | dict(ch)
            if values.get("probe") == "http" and not values.get("url"):
                values["url"] = f"https://{d['address']}/"
            m, _token = monitor_service.create(c, actor, values | {"host_id": hid}, ch.get("channel_ids") or [])
            made.append(m)
        return get(c, hid), made


def update(c, actor: dict, hid: int, data: dict) -> dict:
    """A new address is copied to every check that measures the host's address (their state starts over)."""
    with c.transaction():
        old = get(c, hid)
        d = clean(old | {k: v for k, v in data.items() if v is not None})
        _check(c, d, hid)
        c.execute("UPDATE hosts SET name=%s, address=%s, tags=%s, notes=%s, updated_at=now() WHERE id=%s",
                  (d["name"], d["address"], d["tags"], d["notes"], hid))  # fmt: skip
        if d["address"] != old["address"]:
            probes = monitor_service.names_measuring_host()
            c.execute(
                """UPDATE monitors SET host = %s, state = 'unknown', fail_count = 0, state_since = NULL,
                          updated_at = now()
                   WHERE host_id = %s AND probe = ANY(%s)""",
                (d["address"], hid, probes),
            )
        audit.record(c, actor, "update", "host", hid, d["name"], audit.diff(old, d, FIELDS))
        return get(c, hid)


def delete(c, actor: dict, hid: int, with_checks: bool = False) -> dict:
    """Without ``with_checks`` the checks stay, as standalone monitors."""
    with c.transaction():
        h = get(c, hid)
        ids = [r["id"] for r in c.execute("SELECT id FROM monitors WHERE host_id = %s", (hid,))]
        if with_checks and ids:
            monitor_service.bulk(c, actor, ids, "delete")
        c.execute("DELETE FROM hosts WHERE id = %s", (hid,))
        audit.record(c, actor, "delete", "host", hid, h["name"], {"checks": len(ids), "deleted": with_checks})
        return h


def mute(c, actor: dict, hid: int, until: datetime | None) -> int:
    """Mute (or with None unmute) every check of the host; returns how many."""
    get(c, hid)
    ids = [r["id"] for r in c.execute("SELECT id FROM monitors WHERE host_id = %s", (hid,))]
    if not ids:
        return 0
    return monitor_service.bulk(c, actor, ids, "mute" if until else "unmute", until=until)


def assign(c, actor: dict, ids: list[int], hid: int | None) -> int:
    """Put existing monitors on a host (their address becomes the host's, where they measure one),
    or take them off it with None."""
    with c.transaction():
        host = get(c, hid) if hid else None
        n = 0
        for mid in sorted(set(ids)):
            m = monitor_service.get(c, mid)
            form = monitor_service.merged_form(c, mid, {"host_id": hid})
            if host is None:
                form["host"] = m["host"]  # keeps measuring the same address
            monitor_service.update(c, actor, mid, form)
            n += 1
        return n
