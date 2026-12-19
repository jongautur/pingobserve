# SPDX-License-Identifier: AGPL-3.0-or-later
"""Monitor fields: defaults and validation, shared by the form, bulk import and the JSON API."""

from datetime import datetime

from .config import settings
from .i18n import _
from .mailer import parse_recipients
from .probes import DNS_TYPES, PROBES, parse_status_spec, valid_host, validate_url

DEFAULTS = {
    "name": "",
    "host": "",
    "mode": "continuous",
    "interval_s": 60,
    "pings": 20,
    "loss_threshold": 10.0,
    "latency_threshold": None,
    "consecutive": 3,
    "notify_emails": "",
    "alerts_enabled": True,
    "notes": "",
    "enabled": True,
    "starts_at": None,
    "ends_at": None,
    "probe": "ping",
    "port": None,
    "url": "",
    "http_method": "GET",
    "expected_status": "200-399",
    "http_keyword": "",
    "verify_tls": True,
    "timeout_ms": 5000,
    "tags": [],
    "probe_ids": [1],
    "min_bad_probes": 1,
    "dns_name": None,
    "dns_type": "A",
    "dns_server": "",
    "expect_value": "",
    "tls_warn_days": 14,
    "http_json_path": "",
    "http_json_value": "",
}

# Sensible attempts-per-round defaults (the form switches between them)
DEFAULT_ATTEMPTS = {"ping": 20, "tcp": 10, "http": 5, "dns": 5, "tls": 1, "mtr": 10, "push": 1}
NO_TARGET = ("push",)  # types without a target to measure


MAX_TAGS = 20


def parse_tags(text: str) -> list[str]:
    """'core, Upstream  pop:rvk' -> ['core', 'pop:rvk', 'upstream']: lower case, sorted, no duplicates."""
    parts = text.replace(",", " ").split()
    return sorted({p.strip().lower()[:50] for p in parts if p.strip()})


def _opt_float(v):
    v = (v or "").strip()
    return float(v) if v else None


def parse_local_dt(v):
    v = (v or "").strip()
    if not v:
        return None
    dt = datetime.fromisoformat(v)
    # The form sends local time without a zone; the API may send a zone of its own.
    return dt if dt.tzinfo else dt.replace(tzinfo=settings.timezone)


def parse_monitor_form(form) -> tuple[dict, list[str]]:
    errors: list[str] = []
    d = dict(DEFAULTS)
    d["probe"] = form.get("probe") or "ping"
    d["host"] = (form.get("host") or "").strip()
    d["url"] = (form.get("url") or "").strip()
    d["http_method"] = (form.get("http_method") or "GET").upper()
    d["expected_status"] = (form.get("expected_status") or "200-399").strip()
    d["http_keyword"] = (form.get("http_keyword") or "").strip()
    d["verify_tls"] = form.get("verify_tls") == "on"
    d["mode"] = form.get("mode") or "continuous"
    d["notify_emails"] = ", ".join(parse_recipients(form.get("notify_emails") or ""))
    d["notes"] = (form.get("notes") or "").strip()
    d["enabled"] = form.get("enabled") == "on"
    d["alerts_enabled"] = form.get("alerts_enabled") == "on"
    d["tags"] = parse_tags(form.get("tags") or "")
    d["dns_name"] = (form.get("dns_name") or "").strip().rstrip(".") or None
    d["dns_type"] = (form.get("dns_type") or "A").upper()
    d["dns_server"] = (form.get("dns_server") or "").strip()
    d["expect_value"] = (form.get("expect_value") or "").strip()
    d["http_json_path"] = (form.get("http_json_path") or "").strip()
    d["http_json_value"] = (form.get("http_json_value") or "").strip()
    picked = form.getlist("probe_ids") if hasattr(form, "getlist") else form.get("probe_ids") or []
    d["probe_ids"] = sorted({int(p) for p in picked if str(p).isdigit()}) or [1]
    if len(d["tags"]) > MAX_TAGS:
        errors.append(_("At most {n} tags.", n=MAX_TAGS))
    try:
        d["interval_s"] = int(form.get("interval_s") or 60)
        d["pings"] = int(form.get("pings") or 20)
        d["consecutive"] = int(form.get("consecutive") or 3)
        d["loss_threshold"] = _opt_float(form.get("loss_threshold"))
        d["latency_threshold"] = _opt_float(form.get("latency_threshold"))
        d["timeout_ms"] = int(form.get("timeout_ms") or 5000)
        port = (form.get("port") or "").strip()
        d["port"] = int(port) if port else None
        d["tls_warn_days"] = int(form.get("tls_warn_days") or 14)
        d["min_bad_probes"] = int(form.get("min_bad_probes") or 1)
    except ValueError:
        errors.append(_("Numbers must be numbers."))
    try:
        d["starts_at"] = parse_local_dt(form.get("starts_at"))
        d["ends_at"] = parse_local_dt(form.get("ends_at"))
    except ValueError:
        errors.append(_("Invalid date/time."))

    if d["probe"] not in PROBES:
        errors.append(_("Unknown probe type."))
    elif d["probe"] == "http":
        try:
            d["host"] = validate_url(d["url"])
        except ValueError:
            errors.append(_("URL must start with http:// or https:// and contain a host name."))
        if d["http_method"] not in ("GET", "HEAD"):
            errors.append(_("HTTP method must be GET or HEAD."))
        try:
            parse_status_spec(d["expected_status"])
        except ValueError:
            errors.append(_("Expected status must look like 200-399, 200,204 or 2xx."))
    elif d["probe"] == "dns":
        if not d["dns_name"] or not valid_host(d["dns_name"]):
            errors.append(_("Enter the name to look up, e.g. example.com."))
        if d["dns_type"] not in DNS_TYPES:
            errors.append(_("Unknown DNS record type."))
        if d["dns_server"] and not valid_host(d["dns_server"]):
            errors.append(_("The DNS server must be an IP address."))
        d["host"] = d["dns_name"] or ""
    elif d["probe"] == "push":
        d["host"] = "push"
        d["pings"] = 1
    elif not valid_host(d["host"]):
        errors.append(_("Target must be a hostname or IP address."))
    if d["probe"] == "tls" and d["port"] is None:
        d["port"] = 443
    if d["probe"] in ("tcp", "tls") and not (d["port"] and 1 <= d["port"] <= 65535):
        errors.append(_("TCP probes need a port between 1 and 65535."))
    if d["probe"] not in ("tcp", "tls"):
        d["port"] = None
    if d["probe"] != "dns":
        d["dns_name"] = None
    if not 0 <= d["tls_warn_days"] <= 365:
        errors.append(_("Warn about certificates 0–365 days ahead."))
    if d["min_bad_probes"] < 1:
        d["min_bad_probes"] = 1
    if d["probe"] != "http":
        d["url"] = None
    if d["probe"] not in ("ping", "mtr", "push") and not 100 <= d["timeout_ms"] <= 30000:
        errors.append(_("Timeout must be between 100 and 30000 ms."))
    if d["mode"] not in ("continuous", "scheduled"):
        errors.append(_("Unknown mode."))
    if d["probe"] == "push" and not 10 <= d["interval_s"] <= 7 * 86400:
        errors.append(_("A heartbeat can be expected every 10 seconds to every 7 days."))
    elif d["probe"] != "push" and not 10 <= d["interval_s"] <= 86400:
        errors.append(_("Interval must be between 10 and 86400 seconds."))
    if not 1 <= d["pings"] <= 100:
        errors.append(_("Pings per round must be 1–100."))
    elif d["probe"] == "push":
        pass  # the interval is how often a heartbeat is expected
    elif d["probe"] in ("ping", "mtr") and d["pings"] + 5 > d["interval_s"]:
        errors.append(_("Pings are sent 1 per second – interval must be at least pings + 5 seconds."))
    elif d["probe"] not in ("ping", "mtr") and d["pings"] + d["timeout_ms"] / 1000 + 5 > d["interval_s"]:
        errors.append(_("Attempts start 1 per second – interval must be at least attempts + timeout + 5 seconds."))
    if not 1 <= d["consecutive"] <= 100:
        errors.append(_("Consecutive bad rounds must be 1–100."))
    if d["loss_threshold"] is not None and not 0 < d["loss_threshold"] <= 100:
        errors.append(_("Loss threshold must be 1–100 %."))
    for addr in parse_recipients(d["notify_emails"]):
        if "@" not in addr:
            errors.append(_("'{addr}' is not an email address.", addr=addr))
    if d["mode"] == "scheduled":
        if not d["starts_at"] or not d["ends_at"]:
            errors.append(_("Scheduled monitors need a start and end time."))
        elif d["ends_at"] <= d["starts_at"]:
            errors.append(_("End time must be after start time."))
    else:
        d["starts_at"] = d["ends_at"] = None
    d["name"] = (form.get("name") or "").strip() or (d["url"] if d["probe"] == "http" else d["host"])
    return d, errors


FIELDS = [
    "name",
    "host",
    "mode",
    "interval_s",
    "pings",
    "loss_threshold",
    "latency_threshold",
    "consecutive",
    "notify_emails",
    "alerts_enabled",
    "notes",
    "enabled",
    "starts_at",
    "ends_at",
    "probe",
    "port",
    "url",
    "http_method",
    "expected_status",
    "http_keyword",
    "verify_tls",
    "timeout_ms",
    "tags",
    "probe_ids",
    "min_bad_probes",
    "dns_name",
    "dns_type",
    "dns_server",
    "expect_value",
    "tls_warn_days",
    "http_json_path",
    "http_json_value",
]
