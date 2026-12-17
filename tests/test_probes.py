# SPDX-License-Identifier: AGPL-3.0-or-later
import pytest

from app.probes import ProbeResult, summarize, valid_host


@pytest.mark.parametrize("host", ["1.1.1.1", "2001:db8::1", "router-1.example.net", "cpe_42.isp.local"])
def test_valid_hosts(host):
    assert valid_host(host)


@pytest.mark.parametrize("host", ["", "-rf", "--help", "1.1.1.1; rm -rf /", "a b", "$(id)", "x" * 300])
def test_invalid_hosts(host):
    assert not valid_host(host)


def test_summarize_all_replies():
    s = summarize(ProbeResult(sent=5, rtts=[10.0, 20.0, 30.0, 40.0, 50.0]))
    assert s["received"] == 5
    assert s["loss"] == 0
    assert s["min"] == 10.0
    assert s["max"] == 50.0
    assert s["median"] == 30.0
    assert s["p25"] == 20.0
    assert s["avg"] == 30.0


def test_summarize_partial_loss():
    s = summarize(ProbeResult(sent=4, rtts=[None, 5.0, None, 7.0]))
    assert s["received"] == 2
    assert s["loss"] == 50.0
    assert s["median"] == 6.0
    assert s["rtts"] == [None, 5.0, None, 7.0]


def test_summarize_total_loss():
    s = summarize(ProbeResult(sent=3, rtts=[None, None, None], error="unreachable"))
    assert s["loss"] == 100.0
    assert s["median"] is None
    assert s["error"] == "unreachable"
