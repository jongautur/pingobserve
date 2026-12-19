# SPDX-License-Identifier: AGPL-3.0-or-later
"""Addresses this server won't connect to for monitors (HTTP, TCP, TLS, DNS) and webhooks.

Link-local addresses (169.254.0.0/16, fe80::/10) are always refused: they hold cloud metadata
services (169.254.169.254) and are never a real monitoring target. With BLOCK_PRIVATE_TARGETS=true,
private, loopback and other internal ranges are refused too, for installs where accounts are given
to people who shouldn't reach the internal network. Ping and MTR are not limited: they only send
packets and read nothing back.

Addresses typed in are checked when a monitor or webhook is saved; names are checked each time they
are resolved, since a name can point somewhere new.
"""

import asyncio
import ipaddress
import socket

from .config import settings
from .i18n import _

CGNAT = ipaddress.ip_network("100.64.0.0/10")


class Refused(Exception):
    """The target resolves to an address this server doesn't connect to."""


def refusal(address: str) -> str | None:
    """Why this IP address is refused, or None if it is allowed. Names are not resolved here."""
    try:
        ip = ipaddress.ip_address(address.split("%")[0].strip("[]"))
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_link_local:
        return _("{address} is a link-local address (such as cloud metadata), which is never monitored.", address=ip)
    if settings.block_private_targets and (
        ip.is_private or ip.is_loopback or ip.is_unspecified or ip.is_reserved or ip.is_multicast or ip in CGNAT
    ):
        return _("{address} is an internal address, and this server is set not to connect to those.", address=ip)
    return None


def check(addresses) -> None:
    for a in addresses:
        if reason := refusal(a):
            raise Refused(reason)


async def resolve(host: str, port: int = 0) -> list[str]:
    """The host's addresses, refusing the lot if any is refused (so a name can't mix in one)."""
    if refusal(host) is None and _is_ip(host):
        return [host]
    check([host])
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(i[4][0] for i in infos))
    check(addresses)
    return addresses


def resolve_sync(host: str, port: int = 0) -> list[str]:
    check([host])
    addresses = list(dict.fromkeys(i[4][0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
    check(addresses)
    return addresses


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False
