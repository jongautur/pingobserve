-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Export the continuous monitors of a Ping Observe 0.3 database as CSV for 0.4's import
-- (Monitors → Import). See docs/upgrading.md.
--
--   docker compose exec -T db psql -U pingobserve -d pingobserve -f - < export-0.3-monitors.sql > monitors.csv
--
-- Not carried over: quick watches (they have ended), HTTP method / expected status / keyword /
-- TLS verification (0.4's defaults apply: GET, 200-399, verified), paused state, and history.
\copy (SELECT CASE probe WHEN 'http' THEN url WHEN 'tcp' THEN CASE WHEN host LIKE '%:%' THEN '[' || host || ']:' || port ELSE host || ':' || port END ELSE host END AS target, name, '' AS tags, interval_s AS interval, pings AS attempts, loss_threshold, latency_threshold, consecutive, notify_emails, replace(notes, E'\n', ' ') AS notes FROM monitors WHERE mode = 'continuous' ORDER BY name) TO STDOUT WITH (FORMAT csv, HEADER)
