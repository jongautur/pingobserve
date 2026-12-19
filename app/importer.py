# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bulk import of monitors from CSV or a SmokePing Targets file, with a preview first.

CSV: a header row names the columns (``target`` is required; also name, tags, interval,
attempts, loss_threshold, latency_threshold, consecutive, notify_emails, notes). Without a
header, each line is ``target[,name[,tags]]``. The target is written as in Quick watch:
``host`` (ping), ``host:port`` (TCP) or an ``http(s)://`` URL.

SmokePing: every node with a ``host`` becomes a monitor, named after its title or menu, and
tagged with the names of the sections above it (``+ Customers`` / ``++ acme`` -> customers).
"""

import csv
import io
import re
from dataclasses import dataclass, field

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from . import audit, db
from .i18n import _
from .monitor_form import DEFAULTS, FIELDS, parse_monitor_form, parse_tags
from .monitor_types import DEFAULT_ATTEMPTS
from .probes import parse_target
from .web import current_user, flash, render

MAX_ROWS = 5000
MAX_BYTES = 2_000_000
CSV_COLUMNS = {
    "target", "name", "tags", "interval", "attempts", "loss_threshold", "latency_threshold",
    "consecutive", "notify_emails", "notes",
}  # fmt: skip


class FormLike(dict):
    """Just enough of Starlette's FormData for parse_monitor_form."""

    def getlist(self, key):
        v = self.get(key)
        return [] if v is None else [v]


@dataclass
class Row:
    line: int
    target: str
    data: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    duplicate: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors and not self.duplicate


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
def is_smokeping(text: str) -> bool:
    return "*** Targets ***" in text or bool(re.search(r"^\s*\+\s*\w", text, re.M))


def parse_smokeping(text: str) -> list[dict]:
    """[{line, target, name, tags}] from a SmokePing Targets file."""
    out = []
    stack: list[dict] = []  # one dict of properties per level; level 0 = the Targets section itself
    current: dict = {"_line": 0}
    stack.append(current)

    def flush(node: dict, parents: list[dict]):
        host = node.get("host", "")
        if not host or host.startswith("/") or " " in host.strip():  # multi-host graphs aren't targets
            return
        probe = next((p["probe"] for p in [node, *reversed(parents)] if "probe" in p), "FPing")
        host = host.strip()
        if "TCPPing" in probe or "EchoPingSmtp" in probe or "EchoPingSsh" in probe:
            port = node.get("port") or {"EchoPingSmtp": "25", "EchoPingSsh": "22"}.get(probe, "")
            target = f"{host}:{port}" if port else host
        elif "Http" in probe or "Curl" in probe:
            target = node.get("url") or f"{'https' if 'Https' in probe else 'http'}://{host}/"
        else:
            target = host
        tags = [p["_id"] for p in parents[1:] if p.get("_id")]
        out.append(
            {
                "line": node["_line"],
                "target": target,
                "name": node.get("title") or node.get("menu") or node.get("_id") or host,
                "tags": ", ".join(tags),
            }
        )

    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("***"):
            continue
        m = re.match(r"^(\++)\s*(\S+)", line)
        if m:
            depth = len(m.group(1))
            while len(stack) > depth:
                done = stack.pop()
                flush(done, stack)
            current = {"_id": m.group(2), "_line": i}
            stack.append(current)
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            current[k.strip()] = v.strip()
    while len(stack) > 1:
        done = stack.pop()
        flush(done, stack)
    return sorted(out, key=lambda r: r["line"])


def parse_csv(text: str) -> list[dict]:
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines:
        return []
    dialect = csv.excel_tab if "\t" in lines[0] and "," not in lines[0] else csv.excel
    if ";" in lines[0] and "," not in lines[0]:
        dialect = type("semi", (csv.excel,), {"delimiter": ";"})
    reader = list(csv.reader(io.StringIO("\n".join(lines)), dialect))
    header = [h.strip().lower() for h in reader[0]]
    out = []
    if "target" in header:
        for n, cells in enumerate(reader[1:], 2):
            rec = {h: (cells[i].strip() if i < len(cells) else "") for i, h in enumerate(header) if h in CSV_COLUMNS}
            out.append({"line": n} | rec)
    else:
        for n, cells in enumerate(reader, 1):
            cells = [c.strip() for c in cells]
            out.append({"line": n, "target": cells[0], "name": cells[1] if len(cells) > 1 else "",
                        "tags": " ".join(cells[2:])})  # fmt: skip
    return out


def build_rows(text: str, defaults: dict, existing: set[tuple]) -> list[Row]:
    records = parse_smokeping(text) if is_smokeping(text) else parse_csv(text)
    rows, seen = [], set(existing)
    for rec in records[:MAX_ROWS]:
        row = Row(line=rec["line"], target=rec.get("target", ""))
        try:
            t = parse_target(row.target)
        except ValueError:
            row.errors.append(_("Not a host, host:port or http(s):// URL."))
            rows.append(row)
            continue
        attempts = rec.get("attempts") or str(DEFAULT_ATTEMPTS[t["probe"]])
        form = FormLike(
            probe=t["probe"],
            host=t["host"] if t["probe"] != "http" else "",
            url=t["url"] or "",
            port=str(t["port"] or ""),
            name=rec.get("name") or "",
            tags=" ".join([rec.get("tags") or "", defaults["tags"]]),
            interval_s=rec.get("interval") or str(defaults["interval_s"]),
            pings=attempts,
            loss_threshold=rec.get("loss_threshold") if "loss_threshold" in rec else str(DEFAULTS["loss_threshold"]),
            latency_threshold=rec.get("latency_threshold") or "",
            consecutive=rec.get("consecutive") or str(DEFAULTS["consecutive"]),
            notify_emails=rec.get("notify_emails") or defaults["notify_emails"],
            notes=rec.get("notes") or "",
            mode="continuous",
            enabled="on",
            alerts_enabled="on" if defaults["alerts_enabled"] else "",
            verify_tls="on",
            http_method="GET",
            expected_status="200-399",
            timeout_ms=str(DEFAULTS["timeout_ms"]),
        )
        row.data, row.errors = parse_monitor_form(form)
        key = (row.data["probe"], row.data["host"], row.data["port"], row.data["url"])
        if not row.errors:
            row.duplicate = key in seen
            seen.add(key)
        rows.append(row)
    return rows


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
router = APIRouter(prefix="/monitors/import")


def _existing(c) -> set[tuple]:
    return {
        (r["probe"], r["host"], r["port"], r["url"]) for r in c.execute("SELECT probe, host, port, url FROM monitors")
    }


@router.get("")
def import_page(request: Request, user: dict = Depends(current_user)):
    form = {"text": "", "tags": "", "notify_emails": user["email"], "interval_s": 60, "alerts_enabled": True}
    return render(request, "import.html", user, form=form, rows=None)


@router.post("")
async def import_submit(request: Request, user: dict = Depends(current_user)):
    f = await request.form()
    text = f.get("text") or ""
    upload = f.get("file")
    if upload is not None and getattr(upload, "filename", ""):
        data = await upload.read(MAX_BYTES + 1)
        text = data.decode("utf-8-sig", errors="replace")
    form = {
        "text": text,
        "tags": " ".join(parse_tags(f.get("tags") or "")),
        "notify_emails": f.get("notify_emails") or "",
        "interval_s": int(f.get("interval_s") or 60) if (f.get("interval_s") or "60").isdigit() else 60,
        "alerts_enabled": f.get("alerts_enabled") == "on",
    }
    if len(text.encode()) > MAX_BYTES:
        flash(request, _("That's too much at once: import at most 2 MB."), "error")
        return render(request, "import.html", user, form=form | {"text": ""}, rows=None, status_code=400)
    with db.conn() as c:
        rows = build_rows(text, form, _existing(c))
    if f.get("action") != "create" or not any(r.ok for r in rows):
        if f.get("action") == "create":
            flash(request, _("Nothing to import."), "error")
        fmt = "smokeping" if is_smokeping(text) else "csv"
        return render(request, "import.html", user, form=form, rows=rows, fmt=fmt, too_many=len(rows) >= MAX_ROWS)

    cols = ", ".join(FIELDS)
    ph = ", ".join(["%s"] * len(FIELDS))
    created = 0
    with db.conn() as c:
        with c.transaction():
            for r in rows:
                if r.ok:
                    c.execute(
                        f"INSERT INTO monitors ({cols}, created_by) VALUES ({ph}, %s)",
                        [r.data[k] for k in FIELDS] + [user["id"]],
                    )
                    created += 1
    audit.log(user, "import", "monitor", None, _("{n} monitor(s)", n=created))
    flash(request, _("Imported {n} monitor(s).", n=created), "success")
    return RedirectResponse("/", status_code=303)
