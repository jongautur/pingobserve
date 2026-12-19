# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pull mode: the server calls the probe, for probes the server can't be reached from.

The probe listens on PROBE_LISTEN (see app/probe_agent.py) and the core process calls
``POST <pull_url>/exchange`` every couple of seconds with ``Authorization: Bearer <pull secret>``:

    request:  {"ack": <last sequence stored>, "session": <the probe run that ack is for>,
               "config": <same as GET /api/probe/v1/config, or null>}
    response: {"revision": <config revision the probe runs>, "rounds": [[seq, round], …],
               "session": <this probe run>, "version": "…"}

Config is only sent when it changed since the probe last confirmed it. The probe forgets rounds up
to ``ack``, so rounds are only dropped once they are stored: if a reply is lost the same rounds come
again and are ignored as duplicates. Sequence numbers start over when the probe restarts, so an ack
names the probe run (session) it is for, and the probe ignores acks for another run.
"""

import logging

import httpx
from fastapi.encoders import jsonable_encoder

from . import __version__, db, probe_api

log = logging.getLogger(__name__)

TIMEOUT = 10
MAX_ROUNDS_PER_CALL = 5  # calls per probe per tick while it has a backlog
BACKLOG = 1000  # a full batch from the probe: there may be more

# probe id -> (probe session, last sequence stored). Memory only: after a core restart nothing is acked
# until the first answer, and the rounds the probe sends again are ignored as duplicates.
_acked: dict[int, tuple[str, int]] = {}


def exchange(c, p: dict, client: httpx.Client) -> bool:
    """One exchange with one probe. Returns True if another should follow at once: the probe has a
    backlog, or runs an older config (e.g. it just restarted)."""
    revision = probe_api.config_revision(c)
    config = None
    if p["pull_revision"] != revision:
        config = jsonable_encoder({"revision": revision, "probe": p["name"], "server_version": __version__,
                                   "monitors": probe_api.monitors_for(c, p["id"])})  # fmt: skip
    r = client.post(
        f"{p['pull_url']}/exchange",
        json={"ack": _acked.get(p["id"], ("", 0))[1], "session": _acked.get(p["id"], ("", 0))[0], "config": config},
        headers={"Authorization": f"Bearer {p['pull_secret']}", "User-Agent": f"pingobserve-core/{__version__}"},
    )
    r.raise_for_status()
    data = r.json()
    pairs = data.get("rounds") or []
    session = str(data.get("session") or "")
    if session != _acked.get(p["id"], ("", 0))[0]:
        _acked[p["id"]] = (session, 0)  # a new probe run: its numbers start over
    if pairs:
        batch = probe_api.Batch(rounds=[rnd for _seq, rnd in pairs])
        probe_api.store(p, batch)
        _acked[p["id"]] = (session, max(seq for seq, _rnd in pairs))
    probe_revision = int(data.get("revision") or 0)
    c.execute(
        "UPDATE probes SET last_seen = now(), version = %s, pull_revision = %s, pull_error = NULL WHERE id = %s",
        (str(data.get("version", ""))[:100] or None, probe_revision, p["id"]),
    )
    return len(pairs) >= BACKLOG or probe_revision != revision


def exchange_all(transport: httpx.BaseTransport | None = None) -> None:
    with db.conn() as c:
        probes = c.execute(
            "SELECT * FROM probes WHERE enabled AND pull_url <> '' AND pull_secret IS NOT NULL"
        ).fetchall()
    if not probes:
        return
    with httpx.Client(timeout=TIMEOUT, transport=transport) as client:
        for p in probes:
            with db.conn() as c:
                try:
                    for _i in range(MAX_ROUNDS_PER_CALL):
                        if not exchange(c, p, client):
                            break
                        p = c.execute("SELECT * FROM probes WHERE id = %s", (p["id"],)).fetchone()
                except Exception as e:  # noqa: BLE001 – one unreachable probe mustn't stop the others
                    msg = f"{type(e).__name__}: {e}"[:300]
                    if msg != p["pull_error"]:
                        log.warning("Pull from probe %s failed: %s", p["name"], msg)
                    c.execute("UPDATE probes SET pull_error = %s WHERE id = %s", (msg, p["id"]))
