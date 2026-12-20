# SPDX-License-Identifier: AGPL-3.0-or-later
"""Monitors: create, change, delete, pause, mute, acknowledge, bulk actions, push URLs.

Input is form-shaped (a mapping with ``getlist``, like Starlette's FormData), because that is what
``parse_monitor_form`` validates; plain dicts (a JSON body, keyword arguments) are shaped like it
with ``services.as_form``.
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from starlette.datastructures import FormData

from .. import audit, maintenance, netguard, push
from ..config import settings
from ..i18n import _
from ..mailer import parse_recipients
from ..monitor_form import DEFAULTS, FIELDS, parse_monitor_form, parse_tags
from ..monitor_types import DEFAULT_ATTEMPTS, TYPES
from ..probes import display_target, parse_target
from ..security import hash_token
from ..web import monitor_phase
from . import Invalid, NotFound, as_form

# Changing any of these measures something else: the old state no longer says anything.
TARGET_FIELDS = ("probe", "host", "port", "url", "dns_name", "dns_type", "dns_server")
PHASE_ORDER = {"alert": 0, "unknown": 1, "ok": 2, "pending": 3, "paused": 4, "finished": 5}
STATE_FILTERS = ("alert", "ok", "unknown", "paused", "pending", "finished", "muted", "maintenance")
BULK_ACTIONS = ("pause", "resume", "delete", "add_tag", "remove_tag", "mute", "unmute")


def get(c, mid: int) -> dict:
    m = c.execute("SELECT * FROM monitors WHERE id = %s", (mid,)).fetchone()
    if m is None:
        raise NotFound(_("No such monitor."))
    return m


def listing(c, now: datetime | None = None) -> list[dict]:
    """Every monitor as the monitor list shows it, worst first: each gets ``phase`` (alert, unknown,
    ok, pending, paused, finished), ``muted`` and ``maintenance`` (the reason, if a window covers it now)."""
    now = now or datetime.now(UTC)
    rows = c.execute("SELECT * FROM monitors ORDER BY name").fetchall()
    windows = maintenance.load(c)
    for r in rows:
        r["phase"] = monitor_phase(r)
        r["muted"] = bool(r["muted_until"] and r["muted_until"] > now)
        w = maintenance.covering(windows, r, now)
        r["maintenance"] = w["reason"] if w else None
    rows.sort(key=lambda r: (PHASE_ORDER.get(r["phase"], 9), r["name"].lower()))
    return rows


def matches(r: dict, q: str, tag: str, state: str) -> bool:
    """The monitor list's filters, on a row from ``listing``. ``q``: every word in the name, target,
    notes or tags."""
    if tag and tag not in r["tags"]:
        return False
    if state == "muted":
        if not r["muted"]:
            return False
    elif state == "maintenance":
        if not r["maintenance"]:
            return False
    elif state and r["phase"] != state:
        return False
    if q:
        hay = " ".join([r["name"], display_target(r), r["notes"] or "", *r["tags"]]).lower()
        return all(word in hay for word in q.lower().split())
    return True


def channel_ids(c, mid: int) -> list[int]:
    return [r["channel_id"] for r in c.execute("SELECT channel_id FROM monitor_channels WHERE monitor_id = %s", (mid,))]


def _form(values: Mapping):
    """Form data as it is, plain values (dict) shaped like it."""
    return values if hasattr(values, "getlist") else as_form(dict(values))


def picked_channels(form) -> list[int]:
    """The channel checkboxes of the web form."""
    return sorted({int(v) for v in form.getlist("channel_ids") if str(v).isdigit()})


def _validate(form, c=None) -> dict:
    form = _with_host(c, form) if c is not None else form
    d, errors = parse_monitor_form(form)
    if errors:
        raise Invalid(errors=errors)
    return d


HOST_TARGETS = ("host", "host_port")


def check_label(probe: str, port=None) -> str:
    """A short name for a check on a host: "ping", "TCP 22", "HTTPS", "certificate", "MTR"."""
    port = str(port or "").strip()
    return {
        "ping": "ping",
        "tcp": f"TCP {port}".strip(),
        "http": "HTTP",
        "tls": _("certificate") + (f" {port}" if port and port != "443" else ""),
        "mtr": "MTR",
        "dns": "DNS",
        "push": "push",
    }.get(probe, probe)


def names_measuring_host() -> list[str]:
    """Monitor types whose target is the host's address (not a URL, a DNS name or nothing)."""
    return [t.name for t in TYPES.values() if t.target in HOST_TARGETS]


def _with_host(c, form):
    """A check on a host measures the host's address: it replaces the form's own (HTTP checks keep
    their URL). A name left empty becomes "<host> <type>"."""
    hid = str(form.get("host_id") or "")
    if not hid.isdigit():
        return form
    host = c.execute("SELECT * FROM hosts WHERE id = %s", (int(hid),)).fetchone()
    if host is None:
        raise Invalid(_("No such host."))
    probe = form.get("probe") or "ping"
    t = TYPES.get(probe)
    items = [(k, v) for k, v in form.multi_items() if k not in ("host", "name")]
    if t and t.target in HOST_TARGETS:
        items.append(("host", host["address"]))
    else:
        items.append(("host", form.get("host") or ""))
    name = (form.get("name") or "").strip() or f"{host['name']} {check_label(probe, form.get('port'))}"
    return FormData(items + [("name", name)])


def _save_channels(c, mid: int, ids: list[int]) -> None:
    c.execute("DELETE FROM monitor_channels WHERE monitor_id = %s", (mid,))
    for cid in sorted({int(i) for i in ids}):
        c.execute(
            "INSERT INTO monitor_channels (monitor_id, channel_id) SELECT %s, id FROM channels WHERE id = %s",
            (mid, cid),
        )


def _new_push_token(c, mid: int) -> str:
    token = push.new_token()
    c.execute("UPDATE monitors SET push_token_hash = %s WHERE id = %s", (hash_token(token), mid))
    return token


def create(c, actor: dict, form: Mapping, channel_ids: list[int] = ()) -> tuple[dict, str | None]:
    """Returns the new monitor, and for a push monitor the token of its push URL (shown once).
    ``channel_ids``: notification channels picked for this monitor itself."""
    d = _validate(_form(form), c)
    with c.transaction():
        mid = c.execute(
            f"INSERT INTO monitors ({', '.join(FIELDS)}, created_by) VALUES ({', '.join(['%s'] * len(FIELDS))}, %s)"
            " RETURNING id",
            [d[f] for f in FIELDS] + [actor.get("id")],
        ).fetchone()["id"]
        _save_channels(c, mid, channel_ids)
        token = _new_push_token(c, mid) if d["probe"] == "push" else None
        audit.record(c, actor, "create", "monitor", mid, d["name"])
        return get(c, mid), token


def update(c, actor: dict, mid: int, form: Mapping, channel_ids: list[int] | None = None) -> tuple[dict, str | None]:
    """``form`` holds every field (missing ones fall back to defaults, as in the web form; see
    ``merged_form`` for partial changes). ``channel_ids`` None keeps the monitor's channels."""
    with c.transaction():
        old = get(c, mid)
        d = _validate(_form(form), c)
        extra = ""
        # A window moved into the future again: a new summary should be sent.
        if d["mode"] == "scheduled" and d["ends_at"] and d["ends_at"] > datetime.now(UTC):
            extra += ", summary_sent = FALSE"
        if any(d[k] != old[k] for k in TARGET_FIELDS if k in d):
            extra += ", state = 'unknown', fail_count = 0, state_since = NULL"
        c.execute(
            f"UPDATE monitors SET {', '.join(f'{f} = %s' for f in FIELDS)}, updated_at = now(){extra} WHERE id = %s",
            [d[f] for f in FIELDS] + [mid],
        )
        if channel_ids is not None:
            _save_channels(c, mid, channel_ids)
        token = _new_push_token(c, mid) if d["probe"] == "push" and old["push_token_hash"] is None else None
        audit.record(c, actor, "update", "monitor", mid, d["name"], audit.diff(old, d, FIELDS))
        return get(c, mid), token


def merged_form(c, mid: int, changes: Mapping) -> dict:
    """The current values of a monitor with ``changes`` applied, for partial updates (API PATCH)."""
    old = get(c, mid)
    return {f: old[f] for f in FIELDS} | dict(changes)


def defaults(**overrides) -> dict:
    return dict(DEFAULTS) | overrides


def _delete_data(c, ids: list[int]) -> None:
    # measurements and hops have no foreign key (hypertables); rollups expire with retention.
    c.execute("DELETE FROM measurements WHERE monitor_id = ANY(%s)", (ids,))
    c.execute("DELETE FROM hops WHERE monitor_id = ANY(%s)", (ids,))


def delete(c, actor: dict, mid: int) -> dict:
    with c.transaction():
        m = get(c, mid)
        c.execute("DELETE FROM monitors WHERE id = %s", (mid,))
        _delete_data(c, [mid])
        audit.record(c, actor, "delete", "monitor", mid, m["name"])
        return m


def set_enabled(c, actor: dict, mid: int, enabled: bool | None = None) -> dict:
    """Pause (False) or resume (True); None toggles."""
    with c.transaction():
        m = get(c, mid)
        enabled = (not m["enabled"]) if enabled is None else enabled
        c.execute("UPDATE monitors SET enabled = %s, updated_at = now() WHERE id = %s", (enabled, mid))
        audit.record(c, actor, "resume" if enabled else "pause", "monitor", mid, m["name"])
        return get(c, mid)


def mute_until(choice: str, now: datetime) -> datetime | None:
    """'60' / '240' minutes (up to 30 days), 'morning' (next 08:00 local time), anything else = unmute."""
    choice = str(choice)
    if choice.isdigit() and 0 < int(choice) <= 60 * 24 * 30:
        return now + timedelta(minutes=int(choice))
    if choice == "morning":
        local_now = now.astimezone(settings.timezone)
        morning = local_now.replace(hour=8, minute=0, second=0, microsecond=0)
        if morning <= local_now:
            morning += timedelta(days=1)
        return morning
    return None


def mute(c, actor: dict, mid: int, until: datetime | None) -> dict:
    """Silence notifications until ``until``; None unmutes."""
    with c.transaction():
        m = get(c, mid)
        c.execute("UPDATE monitors SET muted_until = %s WHERE id = %s", (until, mid))
        audit.record(c, actor, "mute" if until else "unmute", "monitor", mid, m["name"],
                     {"until": until.isoformat() if until else None})  # fmt: skip
        return get(c, mid)


def acknowledge(c, actor: dict, mid: int) -> dict:
    """Mark the current alert as being handled. Only an alerting monitor can be acknowledged."""
    with c.transaction():
        m = get(c, mid)
        if m["state"] != "alert":
            raise Invalid(_("Only a monitor in alert can be acknowledged."))
        c.execute("UPDATE monitors SET acked_at = now(), acked_by = %s WHERE id = %s", (actor.get("id"), mid))
        audit.record(c, actor, "acknowledge", "monitor", mid, m["name"])
        return get(c, mid)


def new_push_url(c, actor: dict, mid: int) -> str:
    """A new push URL for a push monitor; the old one stops working. Returns the URL (shown once)."""
    with c.transaction():
        m = get(c, mid)
        if m["probe"] != "push":
            raise Invalid(_("Only push monitors have a push URL."))
        token = _new_push_token(c, mid)
        audit.record(c, actor, "new_push_url", "monitor", mid, m["name"])
        return push.push_url(token)


def bulk(c, actor: dict, ids: list[int], action: str, tags=(), until: datetime | None = None) -> int:
    """Apply one action to several monitors; returns how many changed."""
    ids = sorted({int(i) for i in ids})
    tags = parse_tags(",".join(tags)) if not isinstance(tags, str) else parse_tags(tags)
    if not ids or action not in BULK_ACTIONS:
        raise Invalid(_("Pick one or more monitors and an action."))
    if action in ("add_tag", "remove_tag") and not tags:
        raise Invalid(_("Type the tag to add or remove."))
    with c.transaction():
        if action in ("pause", "resume"):
            n = c.execute(
                "UPDATE monitors SET enabled = %s, updated_at = now() WHERE id = ANY(%s)", (action == "resume", ids)
            )
        elif action == "delete":
            n = c.execute("DELETE FROM monitors WHERE id = ANY(%s)", (ids,))
            _delete_data(c, ids)
        elif action == "add_tag":
            n = c.execute(
                """UPDATE monitors
                   SET tags = (SELECT array_agg(DISTINCT t ORDER BY t) FROM unnest(tags || %s::text[]) t)
                   WHERE id = ANY(%s)""",
                (tags, ids),
            )
        elif action == "remove_tag":
            n = c.execute(
                """UPDATE monitors SET tags = coalesce((SELECT array_agg(t ORDER BY t) FROM unnest(tags) t
                                                         WHERE NOT t = ANY(%s::text[])), '{}')
                   WHERE id = ANY(%s)""",
                (tags, ids),
            )
        elif action == "mute":
            until = until or datetime.now(UTC) + timedelta(hours=1)
            n = c.execute("UPDATE monitors SET muted_until = %s WHERE id = ANY(%s)", (until, ids))
        else:
            n = c.execute("UPDATE monitors SET muted_until = NULL WHERE id = ANY(%s)", (ids,))
        audit.record(c, actor, action, "monitor", ",".join(map(str, ids)), _("{n} monitor(s)", n=n.rowcount),
                     {"ids": ids, "tags": tags} if tags else {"ids": ids})  # fmt: skip
        return n.rowcount


def quick_watch(
    c,
    actor: dict,
    target: str,
    hours: float = 8,
    start: datetime | None = None,
    emails: str = "",
    name: str = "",
    notes: str = "",
    alerts: bool = False,
    share_in_summary: bool = False,
) -> dict:
    """A time-limited watch: starts at ``start`` (now if None), runs ``hours`` and emails a summary.
    ``target`` is a host or IP (ping), host:port (TCP) or an http(s):// URL."""
    errors = []
    try:
        t = parse_target(target or "")
    except ValueError:
        t = None
        errors.append(_("Enter a host or IP (ping), host:port (TCP) or an http(s):// URL."))
    if t and t["probe"] != "ping" and (reason := netguard.refusal(t["host"])):
        errors.append(reason)
    try:
        hours = float(hours)
        if not 0 < hours <= 24 * 31:
            raise ValueError
    except (TypeError, ValueError):
        errors.append(_("Pick a valid duration."))
    recipients = parse_recipients(emails or "")
    if not recipients:
        errors.append(_("Add at least one email address for the report."))
    if errors:
        raise Invalid(errors=errors)
    start = start or datetime.now(UTC)
    with c.transaction():
        mid = c.execute(
            """INSERT INTO monitors (name, host, probe, port, url, pings, mode, starts_at, ends_at,
                                     notify_emails, alerts_enabled, loss_threshold, consecutive, notes, created_by,
                                     share_in_summary)
               VALUES (%s, %s, %s, %s, %s, %s, 'scheduled', %s, %s, %s, %s, 10, 3, %s, %s, %s) RETURNING id""",
            (
                (name or "").strip() or display_target(t),
                t["host"], t["probe"], t["port"], t["url"], DEFAULT_ATTEMPTS[t["probe"]],
                start, start + timedelta(hours=hours),
                ", ".join(recipients), alerts, (notes or "").strip(), actor.get("id"), share_in_summary,
            ),
        ).fetchone()["id"]  # fmt: skip
        m = get(c, mid)
        audit.record(c, actor, "create", "monitor", mid, m["name"], {"quick_watch_hours": hours})
        return m


def path(c, mid: int, probe_id: int, at: datetime | None = None) -> tuple[datetime | None, list[dict]]:
    """The traceroute (MTR) of one round from one probe: the latest, or the one at or before ``at``."""
    get(c, mid)
    at = at or datetime.now(UTC)
    when = c.execute(
        "SELECT max(time) AS t FROM hops WHERE monitor_id = %s AND probe_id = %s AND time <= %s", (mid, probe_id, at)
    ).fetchone()["t"]
    if not when:
        return None, []
    hops = c.execute(
        "SELECT * FROM hops WHERE monitor_id = %s AND probe_id = %s AND time = %s ORDER BY hop", (mid, probe_id, when)
    ).fetchall()
    return when, hops
