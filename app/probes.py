# SPDX-License-Identifier: AGPL-3.0-or-later
"""Probes.

Every probe works the same way as SmokePing: a *round* consists of N attempts
spaced one second apart, and each attempt yields a round-trip time in ms or
``None`` (failed). The worker turns a round into median / spread / loss.

- ``ping``: ICMP echo via fping (``fping -C N`` prints N RTTs per target, '-' = lost)
- ``tcp``:  time to complete a TCP handshake to host:port (DNS resolved once per round)
- ``http``: time for a full HTTP(S) request on a fresh connection (TCP + TLS + response),
            checking the status code and optionally a keyword or a JSON field in the body
- ``dns``:  time for a DNS query, checking an answer comes back (and optionally contains a value)
- ``tls``:  time for a TLS handshake, failing when the certificate is invalid or expires soon
- ``mtr``:  a ping round plus a traceroute with per-hop loss and latency (needs ``mtr``)
- ``push``: not measured by a probe: another system calls a URL (a heartbeat), see app/push.py

Probe types are plugins: ``register()`` adds one, with the function that runs a round. Ping is
special only in that rounds for many targets share fping invocations.
"""

import asyncio
import json
import logging
import re
import socket
import ssl
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from . import __version__, netguard
from .config import settings

log = logging.getLogger(__name__)

HOST_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,253}$")
_LINE_RE = re.compile(r"^(\S+)\s+:\s+(.*)$")
MAX_BODY = 1024 * 1024  # bytes read per HTTP response (for timing + keyword search)
USER_AGENT = f"PingObserve/{__version__} (+https://github.com/jongautur/pingobserve)"


@dataclass
class ProbeResult:
    sent: int
    rtts: list[float | None]  # one entry per attempt, None = failed
    error: str | None = None  # why attempts failed, e.g. "3× timeout"
    hops: list[dict] | None = None  # mtr: one per hop, see probe_mtr()


@dataclass
class ProbeType:
    name: str
    run: Callable[[dict, float], Awaitable[ProbeResult]]  # (monitor row, spacing between attempts)
    needs_port: bool = False
    needs_url: bool = False


REGISTRY: dict[str, ProbeType] = {}


def register(name: str, **kw):
    """Decorator: make an async ``run(monitor, spacing)`` available as a probe type."""

    def deco(fn):
        REGISTRY[name] = ProbeType(name, fn, **kw)
        return fn

    return deco


class ProbeFailure(Exception):
    """An attempt completed but didn't meet expectations (wrong status, missing keyword)."""


# --------------------------------------------------------------------------- #
# Validation / parsing helpers (also used by the web forms)
# --------------------------------------------------------------------------- #
def valid_host(host: str) -> bool:
    # Leading '-' would be parsed as an fping option.
    return bool(HOST_RE.match(host)) and not host.startswith("-")


def validate_url(url: str) -> str:
    """Return the URL's hostname, or raise ValueError."""
    if not url or len(url) > 2048 or any(ch.isspace() for ch in url):
        raise ValueError("invalid URL")
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("URL must start with http:// or https://")
    try:
        parts.port  # noqa: B018 – raises ValueError for an invalid port
    except ValueError as e:
        raise ValueError("invalid port in URL") from e
    return parts.hostname


def parse_status_spec(spec: str) -> list[tuple[int, int]]:
    """'200-399', '200,204', '2xx' -> list of inclusive ranges. Raises ValueError."""
    ranges = []
    for part in (spec or "").replace(" ", "").split(","):
        if not part:
            continue
        if re.fullmatch(r"[1-5]xx", part, re.IGNORECASE):
            lo = int(part[0]) * 100
            ranges.append((lo, lo + 99))
        elif m := re.fullmatch(r"(\d{3})-(\d{3})", part):
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo > hi:
                raise ValueError(part)
            ranges.append((lo, hi))
        elif re.fullmatch(r"\d{3}", part):
            ranges.append((int(part), int(part)))
        else:
            raise ValueError(part)
    if not ranges or any(lo < 100 or hi > 599 for lo, hi in ranges):
        raise ValueError(spec)
    return ranges


def parse_target(text: str) -> dict:
    """Guess the probe from free text (used by Quick watch).

    'https://example.com/health' -> http,  'mail.example.com:25' / '[2001:db8::1]:443' -> tcp,
    '1.1.1.1' / '2001:db8::1' / 'router.example.net' -> ping.  Raises ValueError.
    """
    text = (text or "").strip()
    if text.lower().startswith(("http://", "https://")):
        return {"probe": "http", "url": text, "host": validate_url(text), "port": None}
    m = re.fullmatch(r"\[([0-9A-Fa-f:.]+)\]:(\d{1,5})", text) or re.fullmatch(r"([^:\s]+):(\d{1,5})", text)
    if m:
        host, port = m.group(1), int(m.group(2))
        if valid_host(host) and 1 <= port <= 65535:
            return {"probe": "tcp", "host": host, "port": port, "url": None}
        raise ValueError(text)
    if valid_host(text):
        return {"probe": "ping", "host": text, "port": None, "url": None}
    raise ValueError(text)


def display_target(m: dict) -> str:
    if m.get("probe") == "push":
        return "heartbeat"
    if m.get("probe") == "dns":
        return f"{m.get('dns_name') or m['host']} {m.get('dns_type') or 'A'}" + (
            f" @{m['dns_server']}" if m.get("dns_server") else ""
        )
    if m.get("probe") == "tls":
        return f"{m['host']}:{m.get('port') or 443}"
    if m.get("probe") == "http":
        return m.get("url") or m["host"]
    if m.get("probe") == "tcp" and m.get("port"):
        host = m["host"]
        return f"[{host}]:{m['port']}" if ":" in host else f"{host}:{m['port']}"
    return m["host"]


# --------------------------------------------------------------------------- #
# ICMP ping (fping)
# --------------------------------------------------------------------------- #
async def _fping_chunk(hosts: list[str], count: int) -> dict[str, ProbeResult]:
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
    results: dict[str, ProbeResult] = {}
    errors: dict[str, str] = {}
    for raw in stderr.decode(errors="replace").splitlines():
        m = _LINE_RE.match(raw.strip())
        if m:
            host, values = m.group(1), m.group(2).split()
            if values and all(v == "-" or _is_float(v) for v in values):
                rtts = [None if v == "-" else float(v) for v in values]
                results[host] = ProbeResult(sent=len(rtts), rtts=rtts)
                continue
        # e.g. "nosuchhost.example: Name or service not known"
        if ":" in raw:
            host, _, msg = raw.partition(":")
            errors[host.strip()] = msg.strip()
    for h in hosts:
        if h not in results:
            results[h] = ProbeResult(sent=count, rtts=[None] * count, error=errors.get(h, "no output from fping"))
    return results


def _is_float(v: str) -> bool:
    try:
        float(v)
        return True
    except ValueError:
        return False


_fping_sem: asyncio.Semaphore | None = None


async def ping_many(hosts: list[str], count: int) -> dict[str, ProbeResult]:
    """Ping many hosts in parallel chunks. Returns host -> result."""
    global _fping_sem
    if _fping_sem is None:
        _fping_sem = asyncio.Semaphore(settings.fping_concurrency)
    unique = sorted(set(hosts))
    size = max(1, settings.fping_chunk)
    chunks = [unique[i : i + size] for i in range(0, len(unique), size)]

    async def run(chunk):
        async with _fping_sem:
            try:
                return await _fping_chunk(chunk, count)
            except Exception as e:  # noqa: BLE001
                log.exception("fping failed")
                return {h: ProbeResult(count, [None] * count, str(e)) for h in chunk}

    out: dict[str, ProbeResult] = {}
    for part in await asyncio.gather(*(run(c) for c in chunks)):
        out.update(part)
    return out


# --------------------------------------------------------------------------- #
# Shared machinery for TCP / HTTP: N staggered attempts
# --------------------------------------------------------------------------- #
_attempt_sem: asyncio.Semaphore | None = None


def _chain(exc: BaseException | None):
    """The exception and its causes (httpx wraps the underlying OSError)."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def _describe(exc: BaseException) -> str:
    """Short, human-readable reason for a failed attempt."""
    if isinstance(exc, ProbeFailure | netguard.Refused):
        return str(exc)
    for e in _chain(exc):
        if isinstance(e, TimeoutError | httpx.TimeoutException):
            return "timeout"
        if isinstance(e, ConnectionRefusedError):
            return "connection refused"
        if isinstance(e, socket.gaierror):
            return "DNS lookup failed"
        if isinstance(e, ssl.SSLCertVerificationError):
            return "TLS certificate error"
    text = str(exc)
    if "CERTIFICATE_VERIFY_FAILED" in text or "certificate verify failed" in text:
        return "TLS certificate error"
    if "Connection refused" in text:
        return "connection refused"
    if isinstance(exc, OSError) and exc.strerror:
        text = exc.strerror
    return (text or type(exc).__name__)[:120]


def summarize_errors(errors: list[str]) -> str | None:
    if not errors:
        return None
    counts = Counter(errors).most_common()
    if len(counts) == 1 and counts[0][1] == 1:
        return counts[0][0]
    return ", ".join(f"{n}× {msg}" for msg, n in counts)


async def _run_attempts(
    count: int, timeout: float, spacing: float, attempt: Callable[[], Awaitable[float]]
) -> ProbeResult:
    global _attempt_sem
    if _attempt_sem is None:
        _attempt_sem = asyncio.Semaphore(settings.probe_concurrency)

    async def one(i: int) -> tuple[float | None, str | None]:
        await asyncio.sleep(i * spacing)
        async with _attempt_sem:
            try:
                return await asyncio.wait_for(attempt(), timeout), None
            except Exception as e:  # noqa: BLE001 – any failure is a lost attempt
                return None, _describe(e)

    outcomes = await asyncio.gather(*(one(i) for i in range(count)))
    return ProbeResult(
        sent=count,
        rtts=[rtt for rtt, _err in outcomes],
        error=summarize_errors([err for _rtt, err in outcomes if err]),
    )


# --------------------------------------------------------------------------- #
# TCP connect
# --------------------------------------------------------------------------- #
async def probe_tcp(host: str, port: int, count: int, timeout_ms: int, spacing: float = 1.0) -> ProbeResult:
    timeout = timeout_ms / 1000
    loop = asyncio.get_running_loop()
    try:
        # Resolve once so DNS time isn't counted as connect time.
        infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout)
        ip = infos[0][4][0]
        netguard.check([i[4][0] for i in infos])
    except Exception as e:  # noqa: BLE001
        return ProbeResult(sent=count, rtts=[None] * count, error=_describe(e))

    async def attempt() -> float:
        start = time.perf_counter()
        _reader, writer = await asyncio.open_connection(ip, port)
        elapsed = (time.perf_counter() - start) * 1000
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        return elapsed

    return await _run_attempts(count, timeout, spacing, attempt)


# --------------------------------------------------------------------------- #
# HTTP(S)
# --------------------------------------------------------------------------- #
async def probe_http(
    url: str,
    count: int,
    timeout_ms: int,
    method: str = "GET",
    expected_status: str = "200-399",
    keyword: str = "",
    verify_tls: bool = True,
    spacing: float = 1.0,
    json_path: str = "",
    json_value: str = "",
) -> ProbeResult:
    timeout = timeout_ms / 1000
    ranges = parse_status_spec(expected_status)
    needle = keyword.encode() if keyword else b""
    try:
        parts = urlparse(url)
        await asyncio.wait_for(netguard.resolve(parts.hostname or "", parts.port or 0), timeout)
    except Exception as e:  # noqa: BLE001
        return ProbeResult(sent=count, rtts=[None] * count, error=_describe(e))

    async with httpx.AsyncClient(
        verify=verify_tls,
        timeout=timeout,
        follow_redirects=False,
        limits=httpx.Limits(max_keepalive_connections=0),  # new connection per attempt
        headers={"User-Agent": USER_AGENT},
    ) as client:

        async def attempt() -> float:
            start = time.perf_counter()
            async with client.stream(method, url) as resp:
                body = b""
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) >= MAX_BODY:
                        break
                elapsed = (time.perf_counter() - start) * 1000
            if not any(lo <= resp.status_code <= hi for lo, hi in ranges):
                raise ProbeFailure(f"HTTP {resp.status_code}")
            if needle and needle not in body:
                raise ProbeFailure("keyword not found")
            if json_path:
                check_json(body, json_path, json_value)
            return elapsed

        return await _run_attempts(count, timeout, spacing, attempt)


def json_lookup(data, path: str):
    """'status', 'checks.db.ok', 'items.0.state' -> the value there; raises KeyError."""
    for part in path.split("."):
        if isinstance(data, list) and part.lstrip("-").isdigit():
            data = data[int(part)]
        elif isinstance(data, dict) and part in data:
            data = data[part]
        else:
            raise KeyError(path)
    return data


def check_json(body: bytes, path: str, expected: str) -> None:
    try:
        value = json_lookup(json.loads(body), path)
    except (ValueError, KeyError, IndexError) as e:
        raise ProbeFailure(f"no JSON field {path}") from e
    text = json.dumps(value) if isinstance(value, bool) or value is None else str(value)
    if expected and text != expected:
        raise ProbeFailure(f"{path} = {text[:40]}")


@register("tcp", needs_port=True)
async def _run_tcp(m: dict, spacing: float) -> ProbeResult:
    return await probe_tcp(m["host"], m["port"], m["pings"], m["timeout_ms"], spacing)


@register("http", needs_url=True)
async def _run_http(m: dict, spacing: float) -> ProbeResult:
    return await probe_http(
        m["url"],
        m["pings"],
        m["timeout_ms"],
        method=m["http_method"],
        expected_status=m["expected_status"],
        keyword=m["http_keyword"],
        verify_tls=m["verify_tls"],
        spacing=spacing,
        json_path=m.get("http_json_path") or "",
        json_value=m.get("http_json_value") or "",
    )


# --------------------------------------------------------------------------- #
# DNS
# --------------------------------------------------------------------------- #
DNS_TYPES = ("A", "AAAA", "CNAME", "MX", "NS", "TXT", "SOA", "PTR", "SRV", "CAA")


@register("dns")
async def probe_dns(m: dict, spacing: float = 1.0) -> ProbeResult:
    """Query ``dns_name`` (type ``dns_type``) at ``dns_server``, or the system resolver if empty.

    An attempt fails on a timeout, an error answer (NXDOMAIN, SERVFAIL), an empty answer, or if
    ``expect_value`` is set and no record contains it."""
    import dns.asyncresolver
    import dns.exception
    import dns.resolver

    name, rtype = m.get("dns_name") or m["host"], m.get("dns_type") or "A"
    expect = (m.get("expect_value") or "").lower()
    if m.get("dns_server") and (reason := netguard.refusal(m["dns_server"])):
        return ProbeResult(sent=m["pings"], rtts=[None] * m["pings"], error=reason)
    resolver = dns.asyncresolver.Resolver(configure=not m.get("dns_server"))
    if m.get("dns_server"):
        resolver.nameservers = [m["dns_server"]]
    resolver.cache = None
    resolver.lifetime = m["timeout_ms"] / 1000

    async def attempt() -> float:
        start = time.perf_counter()
        try:
            answer = await resolver.resolve(name, rtype, raise_on_no_answer=True, search=False)
        except dns.resolver.NXDOMAIN as e:
            raise ProbeFailure("NXDOMAIN") from e
        except dns.resolver.NoAnswer as e:
            raise ProbeFailure(f"no {rtype} record") from e
        except dns.resolver.NoNameservers as e:
            raise ProbeFailure("SERVFAIL") from e
        except dns.exception.Timeout as e:
            raise TimeoutError from e
        elapsed = (time.perf_counter() - start) * 1000
        if expect and not any(expect in r.to_text().lower() for r in answer):
            raise ProbeFailure(f"answer lacks {expect[:40]}")
        return elapsed

    return await _run_attempts(m["pings"], m["timeout_ms"] / 1000 + 0.5, spacing, attempt)


# --------------------------------------------------------------------------- #
# TLS certificate
# --------------------------------------------------------------------------- #
def cert_days_left(cert: dict, now: float | None = None) -> float:
    return (ssl.cert_time_to_seconds(cert["notAfter"]) - (now or time.time())) / 86400


@register("tls", needs_port=True)
async def probe_tls(m: dict, spacing: float = 1.0) -> ProbeResult:
    """TLS handshake time to host:port (default 443). An attempt fails if the certificate doesn't
    verify, or expires within ``tls_warn_days``; the detail says how many days are left."""
    host, port = m["host"], m.get("port") or 443
    warn = m.get("tls_warn_days", 14)
    ctx = ssl.create_default_context()
    days: list[float] = []
    try:
        await asyncio.wait_for(netguard.resolve(host, port), m["timeout_ms"] / 1000)
    except Exception as e:  # noqa: BLE001
        return ProbeResult(sent=m["pings"], rtts=[None] * m["pings"], error=_describe(e))

    async def attempt() -> float:
        start = time.perf_counter()
        _reader, writer = await asyncio.open_connection(host, port, ssl=ctx, server_hostname=host)
        elapsed = (time.perf_counter() - start) * 1000
        cert = writer.get_extra_info("peercert")
        writer.close()
        try:
            await writer.wait_closed()
        except (OSError, ssl.SSLError):
            pass
        left = cert_days_left(cert)
        days.append(left)
        if left < warn:
            raise ProbeFailure(f"certificate expires in {max(left, 0):.0f} days")
        return elapsed

    res = await _run_attempts(m["pings"], m["timeout_ms"] / 1000, spacing, attempt)
    if days and res.error is None:
        res.error = f"certificate valid {min(days):.0f} more days"  # informational, the round is fine
    return res


# --------------------------------------------------------------------------- #
# MTR: ping the target and trace the path (PingPlotter style)
# --------------------------------------------------------------------------- #
def parse_mtr(text: str) -> list[dict]:
    """``mtr --json`` output -> [{hop, host, sent, loss, best, avg, worst}]."""
    hubs = json.loads(text)["report"]["hubs"]
    hops = []
    for h in hubs:
        lost = h.get("Loss%", 100.0) >= 100.0
        hops.append(
            {
                "hop": int(h["count"]),
                "host": h.get("host") or "???",
                "sent": int(h.get("Snt", 0)),
                "loss": float(h.get("Loss%", 100.0)),
                "best": None if lost else float(h.get("Best", 0)),
                "avg": None if lost else float(h.get("Avg", 0)),
                "worst": None if lost else float(h.get("Wrst", 0)),
            }
        )
    return hops


async def trace(host: str, count: int, timeout: float) -> list[dict]:
    proc = await asyncio.create_subprocess_exec(
        "mtr", "--json", "--no-dns", "-c", str(count), "-i", "1", host,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        raise
    if proc.returncode != 0:
        raise RuntimeError((err.decode(errors="replace").strip() or "mtr failed")[:200])
    return parse_mtr(out.decode())


@register("mtr")
async def probe_mtr(m: dict, spacing: float = 1.0) -> ProbeResult:
    """The round itself is an ordinary ping round to the target; the hops come alongside."""
    count = m["pings"]
    ping, hops = await asyncio.gather(
        ping_many([m["host"]], count), trace(m["host"], count, count + 30), return_exceptions=True
    )
    res = ping[m["host"]] if isinstance(ping, dict) else ProbeResult(count, [None] * count, str(ping)[:200])
    if isinstance(hops, BaseException):
        res.error = res.error or f"traceroute failed: {_describe(hops)}"
    else:
        res.hops = hops
    return res


async def probe_monitor(m: dict, spacing: float = 1.0) -> ProbeResult:
    """Run one round for a monitor row (any type but ping and push)."""
    kind = REGISTRY.get(m["probe"])
    if kind is None:
        raise ValueError(f"unsupported probe {m['probe']!r}")
    return await kind.run(m, spacing)


# --------------------------------------------------------------------------- #
# Statistics
# --------------------------------------------------------------------------- #
def summarize(res: ProbeResult) -> dict:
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
        "rtts": list(res.rtts),
        "error": res.error,
    }
