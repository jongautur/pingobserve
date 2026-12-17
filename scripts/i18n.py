#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep translation files in sync with the source code.

    python scripts/i18n.py check    # exit 1 if a locale is missing strings or has stale ones
    python scripts/i18n.py update   # add missing strings (empty = falls back to English), drop stale ones

Translatable strings are the first literal argument of _("...") or N_("...") in
app/**/*.py and app/templates/**/*.html.
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
LOCALES = APP / "locales"

CALL = re.compile(r"""\bN?_\(\s*(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)')""")


def extract() -> list[str]:
    found: set[str] = set()
    files = [p for p in APP.rglob("*.py")] + [p for p in (APP / "templates").rglob("*.html")]
    for path in files:
        if path.name == "i18n.py":
            continue
        for m in CALL.finditer(path.read_text(encoding="utf-8")):
            raw = m.group(1) if m.group(1) is not None else m.group(2)
            found.add(raw.encode().decode("unicode_escape").encode("latin-1").decode("utf-8"))
    return sorted(found, key=str.lower)


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ("check", "update"):
        print(__doc__)
        return 2
    keys = extract()
    status = 0
    for path in sorted(LOCALES.glob("*.json")):
        catalog = json.loads(path.read_text(encoding="utf-8"))
        missing = [k for k in keys if k not in catalog]
        untranslated = [k for k in keys if k in catalog and not catalog[k]]
        stale = [k for k in catalog if k not in keys]
        print(
            f"{path.name}: {len(keys)} strings, {len(missing)} missing, "
            f"{len(untranslated)} untranslated, {len(stale)} stale"
        )
        if sys.argv[1] == "update":
            new = {k: catalog.get(k, "") for k in keys}
            path.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            for k in missing:
                print(f"  missing: {k!r}")
            for k in stale:
                print(f"  stale:   {k!r}")
            if missing or stale:
                status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
