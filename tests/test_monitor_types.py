# SPDX-License-Identifier: AGPL-3.0-or-later
"""The monitor type table, the probe registry and the form partials agree."""

from pathlib import Path

from app.monitor_form import parse_monitor_form
from app.monitor_types import DEFAULT_ATTEMPTS, TYPES, names
from app.probes import REGISTRY

TEMPLATES = Path(__file__).parent.parent / "app" / "templates"


def test_every_measured_type_has_a_probe():
    # ping is batched through fping by the probe loop rather than registered per monitor
    measured = {t.name for t in TYPES.values() if t.measured} - {"ping"}
    assert measured == set(REGISTRY)


def test_settings_partials_exist_exactly_for_types_with_settings():
    partials = {p.stem for p in (TEMPLATES / "monitor" / "types").glob("*.html")}
    assert partials == {t.name for t in TYPES.values() if t.settings}


def test_names_filters_on_attributes():
    assert names(target="host_port") == "tcp,tls"
    assert names(target=("host", "host_port")) == "ping,tcp,tls,mtr"
    assert names(measured=False) == "push"
    assert set(DEFAULT_ATTEMPTS) == set(TYPES)


def test_parser_uses_the_table():
    d, errors = parse_monitor_form({"probe": "tls", "host": "example.com", "interval_s": "60", "pings": "1"})
    assert not errors and d["port"] == 443  # default_port
    d, errors = parse_monitor_form({"probe": "push", "interval_s": str(3 * 86400)})
    assert not errors and d["host"] == "push" and d["pings"] == 1  # max_interval of 7 days
    _, errors = parse_monitor_form({"probe": "tcp", "host": "example.com", "interval_s": str(3 * 86400)})
    assert any("86400" in e for e in errors)
    _, errors = parse_monitor_form({"probe": "nope", "host": "example.com"})
    assert errors
