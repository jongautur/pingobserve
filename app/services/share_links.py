# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-only share links for one monitor's graph: make, list, revoke. The public side is app/share.py."""

from .. import audit
from ..i18n import _
from . import Invalid, NotFound
from .monitors import get as get_monitor


def create(c, actor: dict, mid: int, period: str = "live", days: int = 7, show_target: bool = False,
           note: str = "") -> str:  # fmt: skip
    """``period``: window (a quick watch's time window), 24h, 7d or live; ``days`` until it expires
    (1, 7, 30 or 90). Returns the full URL, which can't be shown again."""
    from .. import share as links  # here: that module imports this one

    if period not in links.PERIODS:
        raise Invalid(_("Unknown period: use window, 24h, 7d or live."))
    if days not in links.EXPIRY_DAYS:
        raise Invalid(_("A link can last 1, 7, 30 or 90 days."))
    with c.transaction():
        m = get_monitor(c, mid)
        url = links.create(c, m, period, days, show_target, (note or "").strip(), actor.get("id"))
        audit.record(c, actor, "create", "share_link", mid, m["name"])
        return url


def list_for(c, mid: int) -> list[dict]:
    """Links that still work (not expired or revoked), newest first, without their tokens."""
    from .. import share as links  # here: that module imports this one

    get_monitor(c, mid)
    return [{k: v for k, v in r.items() if k != "token_hash"} for r in links.links_for(c, mid)]


def revoke(c, actor: dict, mid: int, lid: int) -> None:
    with c.transaction():
        row = c.execute(
            """UPDATE share_links SET revoked_at = now()
               WHERE id = %s AND monitor_id = %s AND revoked_at IS NULL RETURNING id""",
            (lid, mid),
        ).fetchone()
        if not row:
            raise NotFound(_("No such share link."))
        audit.record(c, actor, "revoke", "share_link", lid)
