# Logo

The eye of the graph: Ping Observe's smoke bands (the spread of ping replies) form an eye around the median
line, and the pupil is the dot you are watching.

| File | Use |
|---|---|
| `mark.svg` | The mark on a dark background, 64×64 |
| `mark-mono.svg` | One colour (`currentColor`), for print, stamps and single-colour UIs |
| `favicon-32.svg` | Drawn for 32×32 |
| `lockup-dark.svg`, `lockup-light.svg` | Mark and name, for dark and light backgrounds (the README header) |

The app's favicon is `app/static/img/favicon.svg` (drawn for 16×16) with `favicon-32.png` as a fallback; the
sidebar draws the mark inline in `app/templates/_logo.html`, coloured by the theme.

The lockups set "Ping Observe" in the system font, so their width varies a little between systems. Colours:
green `#22c55e` (dark) / `#16a34a` (light), smoke `rgba(160,170,185,…)` (dark) / `rgba(90,100,120,…)` (light).

Licensed with the rest of the project (AGPL-3.0-or-later).
