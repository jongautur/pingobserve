# SPDX-License-Identifier: AGPL-3.0-or-later
"""Probes. For now: ICMP ping via fping (same approach as SmokePing).

fping -C N prints, per target, N round-trip times (or '-' for a lost packet):
    1.1.1.1 : 12.31 12.05 - 11.98 ...
"""

import asyncio
import logging
import re
from dataclasses import dataclass

from .config import settings

log = logging.getLogger(__name__)

HOST_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,253}$")
_LINE_RE = re.compile(r"^(\S+)\s+:\s+(.*)$")


def valid_host(host: str) -> bool:
    # Leading '-' would be parsed as an fping option.
    return bool(HOST_RE.match(host)) and not host.startswith("-")


@dataclass
class PingResult:
    sent: int
    rtts: list[float | None]  # one entry per packet, None = lost
    error: str | None = None


async def _fping_chunk(hosts: list[str], count: int) -> dict[str, PingResult]:
    cmd = [
        "fping",
        "-C",
        str(count),
        "-q",
        "-B1",
        "-r0",
        "-i",
        "10",  # ms between packets (any target)
        "-p",
        "1000",  # ms between packets to the same target
        *hosts,
    ]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    _, stderr = await proc.communicate()
    results: dict[str, PingResult] = {}
    errors: dict[str, str] = {}
    for raw in stderr.decode(errors="replace").splitlines():
        m = _LINE_RE.match(raw.strip())
        if m:
            host, values = m.group(1), m.group(2).split()
            if values and all(v == "-" or _is_float(v) for v in values):
                rtts = [None if v == "-" else float(v) for v in values]
                results[host] = PingResult(sent=len(rtts), rtts=rtts)
                continue
        # e.g. "nosuchhost.example: Name or service not known"
        if ":" in raw:
            host, _, msg = raw.partition(":")
            errors[host.strip()] = msg.strip()
    for h in hosts:
        if h not in results:
            results[h] = PingResult(sent=count, rtts=[None] * count, error=errors.get(h, "no output from fping"))
    return results


def _is_float(v: str) -> bool:
    try:
        float(v)
        return True
    except ValueError:
        return False


_sem: asyncio.Semaphore | None = None


async def ping_many(hosts: list[str], count: int) -> dict[str, PingResult]:
    """Ping many hosts in parallel chunks. Returns host -> result."""
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(settings.fping_concurrency)
    unique = sorted(set(hosts))
    size = max(1, settings.fping_chunk)
    chunks = [unique[i : i + size] for i in range(0, len(unique), size)]

    async def run(chunk):
        async with _sem:
            try:
                return await _fping_chunk(chunk, count)
            except Exception as e:  # noqa: BLE001
                log.exception("fping failed")
                return {h: PingResult(count, [None] * count, str(e)) for h in chunk}

    out: dict[str, PingResult] = {}
    for part in await asyncio.gather(*(run(c) for c in chunks)):
        out.update(part)
    return out


def summarize(res: PingResult) -> dict:
    """Compute SmokePing-style statistics from a set of RTTs."""
    got = sorted(r for r in res.rtts if r is not None)
    sent = res.sent or len(res.rtts)
    loss = 100.0 * (sent - len(got)) / sent if sent else 100.0

    def pct(p: float):
        if not got:
            return None
        k = (len(got) - 1) * p
        lo = int(k)
        hi = min(lo + 1, len(got) - 1)
        return got[lo] + (got[hi] - got[lo]) * (k - lo)

    return {
        "sent": sent,
        "received": len(got),
        "loss": round(loss, 2),
        "min": got[0] if got else None,
        "p10": pct(0.10),
        "p25": pct(0.25),
        "median": pct(0.50),
        "p75": pct(0.75),
        "p90": pct(0.90),
        "max": got[-1] if got else None,
        "avg": sum(got) / len(got) if got else None,
        "rtts": [r for r in res.rtts],
        "error": res.error,
    }
