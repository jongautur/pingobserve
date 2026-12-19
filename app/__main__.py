# SPDX-License-Identifier: AGPL-3.0-or-later
"""Start one role of Ping Observe:  python -m app [web|core|probe]   (or set MODE).

- web    UI, JSON API and the probe API. Stateless; run as many as you like behind a proxy.
- core   notifications, quick-watch summaries, housekeeping. Run one or more (one leads).
- probe  takes the measurements. Needs no database, only the web URL (and a token when remote).
"""

import os
import sys

ROLES = ("web", "core", "probe")


def main() -> None:
    role = sys.argv[1] if len(sys.argv) > 1 else os.getenv("MODE", "web")
    if role == "web":
        import uvicorn

        uvicorn.run(
            "app.main:app",
            host=os.getenv("WEB_HOST", "0.0.0.0"),  # noqa: S104 – it runs in a container
            port=int(os.getenv("WEB_LISTEN_PORT", "8000")),
            proxy_headers=True,
            forwarded_allow_ips="*",
        )
    elif role == "core":
        from .core import main as core_main

        core_main()
    elif role == "probe":
        from .probe_agent import main as probe_main

        probe_main()
    else:
        sys.exit(f"Unknown role {role!r}; use one of: {', '.join(ROLES)}")


if __name__ == "__main__":
    main()
