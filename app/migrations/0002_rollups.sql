-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Compression and pre-computed rollups (TimescaleDB continuous aggregates).
--
-- Rollups store sums and counts rather than averages, so each level can be built from the one
-- below it and any coarser bucket can still be averaged correctly: avg = sum_x / n.
-- Refresh, compression and retention schedules depend on settings and are applied at startup
-- (app/db.py: sync_policies), not here.

ALTER TABLE measurements SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'monitor_id, probe_id',
    timescaledb.compress_orderby = 'time DESC'
);

CREATE MATERIALIZED VIEW measurements_5m
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT time_bucket(INTERVAL '5 minutes', time) AS bucket,
       monitor_id,
       probe_id,
       count(*)                                 AS rounds,
       count(*) FILTER (WHERE ok IS NOT NULL)   AS rated_rounds,
       count(*) FILTER (WHERE ok)               AS ok_rounds,
       count(*) FILTER (WHERE loss > 0)         AS loss_rounds,
       sum(loss::float8)                        AS sum_loss,
       max(loss)                                AS max_loss,
       min(min)                                 AS min,
       max(max)                                 AS max,
       count(median)                            AS n,
       sum(p10::float8)                         AS sum_p10,
       sum(p25::float8)                         AS sum_p25,
       sum(median::float8)                      AS sum_median,
       sum(p75::float8)                         AS sum_p75,
       sum(p90::float8)                         AS sum_p90
FROM measurements
GROUP BY bucket, monitor_id, probe_id
WITH NO DATA;

CREATE MATERIALIZED VIEW measurements_1h
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT time_bucket(INTERVAL '1 hour', bucket) AS bucket,
       monitor_id,
       probe_id,
       sum(rounds)::bigint       AS rounds,
       sum(rated_rounds)::bigint AS rated_rounds,
       sum(ok_rounds)::bigint    AS ok_rounds,
       sum(loss_rounds)::bigint  AS loss_rounds,
       sum(sum_loss)             AS sum_loss,
       max(max_loss)             AS max_loss,
       min(min)                  AS min,
       max(max)                  AS max,
       sum(n)::bigint            AS n,
       sum(sum_p10)              AS sum_p10,
       sum(sum_p25)              AS sum_p25,
       sum(sum_median)           AS sum_median,
       sum(sum_p75)              AS sum_p75,
       sum(sum_p90)              AS sum_p90
FROM measurements_5m
GROUP BY 1, monitor_id, probe_id
WITH NO DATA;

CREATE MATERIALIZED VIEW measurements_1d
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT time_bucket(INTERVAL '1 day', bucket) AS bucket,
       monitor_id,
       probe_id,
       sum(rounds)::bigint       AS rounds,
       sum(rated_rounds)::bigint AS rated_rounds,
       sum(ok_rounds)::bigint    AS ok_rounds,
       sum(loss_rounds)::bigint  AS loss_rounds,
       sum(sum_loss)             AS sum_loss,
       max(max_loss)             AS max_loss,
       min(min)                  AS min,
       max(max)                  AS max,
       sum(n)::bigint            AS n,
       sum(sum_p10)              AS sum_p10,
       sum(sum_p25)              AS sum_p25,
       sum(sum_median)           AS sum_median,
       sum(sum_p75)              AS sum_p75,
       sum(sum_p90)              AS sum_p90
FROM measurements_1h
GROUP BY 1, monitor_id, probe_id
WITH NO DATA;

ALTER MATERIALIZED VIEW measurements_5m SET (timescaledb.compress = true);
ALTER MATERIALIZED VIEW measurements_1h SET (timescaledb.compress = true);
ALTER MATERIALIZED VIEW measurements_1d SET (timescaledb.compress = true);
