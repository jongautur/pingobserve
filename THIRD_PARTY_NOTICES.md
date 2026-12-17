# Third-party notices

Ping Observe bundles the following front-end libraries in `app/static/vendor/`. Each keeps its own license:

| Library | Version | License | License text |
|---|---|---|---|
| [uPlot](https://github.com/leeoniya/uPlot) | 1.6.31 | MIT, © 2022 Leon Sorokin | [`app/static/vendor/LICENSE-uPlot.txt`](app/static/vendor/LICENSE-uPlot.txt) |
| [htmx](https://github.com/bigskysoftware/htmx) | 2.0.4 | Zero-Clause BSD | [`app/static/vendor/LICENSE-htmx.txt`](app/static/vendor/LICENSE-htmx.txt) |

Ping Observe also installs these at runtime, but doesn't bundle them:

- Python packages listed in [`requirements.txt`](requirements.txt), each under its own license.
- [fping](https://fping.org/) (BSD-style license), installed in the Docker image from Debian.
- [TimescaleDB](https://github.com/timescale/timescaledb) (Apache-2.0 for the parts this project uses), run as a separate container.

Ping Observe isn't affiliated with or derived from [SmokePing](https://oss.oetiker.ch/smokeping/).
It borrows the measurement idea of sending several pings per round and plotting the median plus the spread, but the code was written from scratch.
