#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep the endpoint list in docs/api.md in step with the API's OpenAPI description.

    python scripts/api_docs.py check    # exit 1 if docs/api.md is out of date
    python scripts/api_docs.py update   # rewrite the list between the markers

The list is generated from app.api: one table per tag, with each operation's summary and the scope
its token needs. Describe an endpoint in its summary and docstring, not here.
"""

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "api.md"
START, END = "<!-- endpoints:start -->", "<!-- endpoints:end -->"
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SECRET_KEY", "api-docs")


def scope_of(route) -> str:
    from app.api import admin, token_auth, writer

    deps = {d.call for d in route.dependant.dependencies}
    return "admin" if admin in deps else "write" if writer in deps else "read" if token_auth in deps else ""


def render() -> str:
    from fastapi.routing import iter_route_contexts

    from app.api import TAGS, api

    by_tag: dict[str, list[str]] = {t["name"]: [] for t in TAGS}
    # api.routes holds included routers as a whole since FastAPI 0.168; this walks into them.
    for ctx in iter_route_contexts(api.routes):
        route = ctx.route
        if not getattr(route, "include_in_schema", False) or not hasattr(route, "dependant"):
            continue
        for method in sorted(ctx.methods - {"HEAD", "OPTIONS"}):
            by_tag[route.tags[-1]].append(f"| `{method} {ctx.path}` | {route.summary} | {scope_of(route)} |")
    out = [START, ""]
    for t in TAGS:
        out += [f"### {t['name'].capitalize()}", "", t["description"], "", "| | | scope |", "|---|---|---|"]
        out += by_tag[t["name"]] + [""]
    return "\n".join(out + [END])


def main(cmd: str) -> int:
    text = DOC.read_text(encoding="utf-8")
    pattern = re.compile(re.escape(START) + r".*?" + re.escape(END), re.S)
    if not pattern.search(text):
        print(f"{DOC}: markers {START} … {END} not found")
        return 1
    new = pattern.sub(lambda _m: render(), text)
    if cmd == "update":
        DOC.write_text(new, encoding="utf-8")
        return 0
    if new != text:
        print("docs/api.md is out of date: run python scripts/api_docs.py update")
        return 1
    print("docs/api.md is up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "check"))
