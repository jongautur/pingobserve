# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every monitor type, described once.

Adding a type means: an entry here, a probe in probes.py (``@register(name)``)
unless it is measured some other way, and, if it has settings of its own, a
form partial ``templates/monitor/types/<name>.html``. The form, its defaults,
validation and the list of valid types all read from this table.
"""

from dataclasses import dataclass

from .i18n import N_


@dataclass(frozen=True)
class MonitorType:
    name: str
    label: str  # marked with N_, translated where shown
    target: str  # what is measured: "host", "host_port", "url" or "none"
    default_attempts: int
    timeout: bool = True  # has a per-attempt timeout setting
    measured: bool = True  # False: nothing is probed, the target reports to us (push)
    default_port: int | None = None
    max_interval: int = 86400  # seconds
    settings: bool = False  # has its own form partial, templates/monitor/types/<name>.html
    hint: str = ""  # shown under the target fields


# fmt: off
MTR_HINT = N_("Pings the target like an ICMP monitor and traces the path to it each round, with loss and latency per hop (like PingPlotter).")  # noqa: E501
PUSH_HINT = N_("A push monitor isn't measured: another system (a backup job, a cron task, a device) calls its URL when it has run. You get the URL once the monitor is saved. If no call comes within the interval, that counts as a failed round.")  # noqa: E501
# fmt: on

TYPES: dict[str, MonitorType] = {
    t.name: t
    for t in (
        MonitorType("ping", N_("ICMP ping"), "host", 20, timeout=False),
        MonitorType("tcp", N_("TCP connect"), "host_port", 10),
        MonitorType("http", N_("HTTP(S) request"), "url", 5, settings=True),
        MonitorType("dns", N_("DNS lookup"), "none", 5, settings=True),
        MonitorType("tls", N_("TLS certificate"), "host_port", 1, default_port=443, settings=True),
        MonitorType("mtr", N_("Ping + traceroute (MTR)"), "host", 10, timeout=False, hint=MTR_HINT),
        MonitorType(
            "push",
            N_("Push (heartbeat)"),
            "none",
            1,
            timeout=False,
            measured=False,
            max_interval=7 * 86400,
            hint=PUSH_HINT,
        ),
    )
}

PROBES = tuple(TYPES)
DEFAULT_ATTEMPTS = {t.name: t.default_attempts for t in TYPES.values()}


def names(**match) -> str:
    """Comma-separated type names whose attributes match, for data-show-when in templates.

    ``names(target=("host", "host_port"))`` or ``names(timeout=True)``.
    """
    out = []
    for t in TYPES.values():
        ok = True
        for key, want in match.items():
            have = getattr(t, key)
            ok &= have in want if isinstance(want, tuple) else have == want
        if ok:
            out.append(t.name)
    return ",".join(out)
