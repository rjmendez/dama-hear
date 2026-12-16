"""The tools that read node data routes send the admin token as a HEADER, per node.

Since 2026-12-16 a node refuses /detections, /sd, /ls and /audio without `X-Hear-Auth` and drops
its measured position from /status. hear_drain and node_survey are the readers; these tests run
their real request path against a recording urlopen.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import hear_drain as HD  # noqa: E402
from tools import node_survey as NS  # noqa: E402


class _Resp:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body


@pytest.fixture()
def recorded(monkeypatch):
    seen = []

    def recording_urlopen(req, timeout=None):
        seen.append(req)
        return _Resp(b"ok")

    monkeypatch.setattr(HD.urllib.request, "urlopen", recording_urlopen)
    monkeypatch.setattr(NS.urllib.request, "urlopen", recording_urlopen)
    yield seen
    HD._ADMIN_TOKENS.clear()


class TestHearDrain:
    def test_a_per_node_token_wins_over_the_fleet_one(self):
        env = {"HEAR_ADMIN_TOKEN_KASAMI": "k-tok", "HEAR_ADMIN_TOKEN": "fleet"}
        assert HD.admin_token_for("kasami", env) == "k-tok"

    def test_the_fleet_token_is_the_fallback(self):
        assert HD.admin_token_for("ageev", {"HEAR_ADMIN_TOKEN": "fleet"}) == "fleet"

    def test_a_dashed_name_maps_to_an_underscored_variable(self):
        assert HD.admin_token_for("node-7", {"HEAR_ADMIN_TOKEN_NODE_7": "n7"}) == "n7"

    def test_no_token_anywhere_is_empty(self):
        assert HD.admin_token_for("gold", {}) == ""

    def test_the_get_sends_the_hosts_token_in_the_header_not_the_url(self, recorded):
        missing = HD.set_admin_tokens([("kasami", "10.0.0.9"), ("gold", "10.0.0.8")],
                                      {"HEAR_ADMIN_TOKEN_KASAMI": "k-tok"})
        assert missing == ["gold"]
        assert HD._get("http://10.0.0.9/sd?file=/dets.csv", timeout=5.0) == b"ok"
        req = recorded[-1]
        assert req.get_header("X-hear-auth") == "k-tok"
        assert req.full_url == "http://10.0.0.9/sd?file=/dets.csv"

    def test_twin_a_host_without_a_token_gets_a_bare_url(self, recorded):
        HD.set_admin_tokens([("gold", "10.0.0.8")], {})
        HD._get("http://10.0.0.8/status", timeout=5.0)
        assert recorded[-1] == "http://10.0.0.8/status"


class TestNodeSurvey:
    def test_the_survey_read_carries_the_nodes_token(self):
        req = NS.survey_request("kasami", {"HEAR_ADMIN_TOKEN_KASAMI": "k-tok"})
        assert (req.full_url, req.get_header("X-hear-auth")) == (
            "http://kasami.local/sd?file=/health.csv", "k-tok")

    def test_an_explicit_url_uses_the_fleet_token(self):
        req = NS.survey_request("http://10.0.0.9/sd?file=/health.csv",
                                {"HEAR_ADMIN_TOKEN": "fleet", "HEAR_ADMIN_TOKEN_KASAMI": "x"})
        assert req.get_header("X-hear-auth") == "fleet"

    def test_twin_no_token_sends_no_header(self):
        req = NS.survey_request("kasami", {})
        assert req.get_header("X-hear-auth") is None

    def test_fetch_goes_through_the_request(self, recorded, monkeypatch):
        monkeypatch.setenv("HEAR_ADMIN_TOKEN_GOLD", "g-tok")
        assert NS.fetch("gold", timeout=1.0) == "ok"
        assert recorded[-1].get_header("X-hear-auth") == "g-tok"
