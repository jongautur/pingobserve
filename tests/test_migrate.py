# SPDX-License-Identifier: AGPL-3.0-or-later
from datetime import UTC, datetime, timedelta

import pytest

from app import migrate, series


def test_shipped_migrations_are_valid():
    found = migrate.discover()
    assert [m.version for m in found] == list(range(1, len(found) + 1))
    assert found[0].name == "baseline"


@pytest.mark.parametrize(
    ("files", "error"),
    [
        (["0001_a.sql", "0003_b.sql"], "without gaps"),
        (["0001_a.sql", "0001_b.sql"], "share a version"),
        (["1_a.sql"], "Badly named"),
    ],
)
def test_discover_rejects_bad_sets(tmp_path, files, error):
    for f in files:
        (tmp_path / f).write_text("SELECT 1;")
    with pytest.raises(migrate.MigrationError, match=error):
        migrate.discover(tmp_path)


NOW = datetime(2026, 6, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("age", "bucket", "table", "result_bucket"),
    [
        (timedelta(hours=3), None, "measurements", None),  # recent, every round
        (timedelta(hours=24), timedelta(minutes=2), "measurements", timedelta(minutes=2)),
        (timedelta(days=7), timedelta(minutes=15), "measurements_5m", timedelta(minutes=15)),
        (timedelta(days=30), timedelta(hours=1), "measurements_1h", timedelta(hours=1)),
        (timedelta(days=365), timedelta(days=1), "measurements_1d", timedelta(days=1)),
        # an old quick watch: raw rounds have expired, so the 5-minute rollup stands in
        (timedelta(days=60), None, "measurements_5m", timedelta(minutes=5)),
        # older than the 5-minute rollups: hourly
        (timedelta(days=200), timedelta(minutes=2), "measurements_1h", timedelta(hours=1)),
        # older than anything kept: the daily rollup is the best there is
        (timedelta(days=5000), None, "measurements_1d", timedelta(days=1)),
    ],
)
def test_choose_source(age, bucket, table, result_bucket):
    src, b = series.choose(NOW - age, NOW, bucket)
    assert (src.table, b) == (table, result_bucket)
