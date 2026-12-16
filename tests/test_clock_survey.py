"""tools/clock_survey.py. Every coordinate below is invented near survey.json's fictional origin."""
import json

import pytest

from tools import clock_survey as cs

EPOCH = 1_000_000_000_000_000  # node boot, UTC us
BOOT = "0123456789abcdef"


def status(second, local_us, age_us=1_300_000, state="LOCKED", boot=BOOT, **time_over):
    """A /status reply whose labelled edge is `second` after EPOCH, latched at local_us."""
    edge_utc = EPOCH + second * 1_000_000
    t = {"valid": True, "state": state, "utc_us": edge_utc + age_us, "since_edge_us": age_us,
         "sync_sigma_ns": 25_000 + age_us * 20 // 1000, "anchor_age_us": age_us,
         "boot_epoch_us": edge_utc - local_us, "boot_id": boot,
         "discontinuity_flags": 0, "label_rejects": 0}
    t.update(time_over)
    return {
        "node": "n", "fw": "v1", "uptime_s": second,
        "pos": {"lat": 40.2925, "lon": -79.1221, "mean_lat": 40.2925, "hacc_m": 2.5},
        "net": {"bssid": "00:00:00:00:00:00"},
        "gps": {"fix": 1, "sats": 9, "tacc_ns": 0, "pmtk_glitch": 3, "utc": "00:00:00"},
        "pps": {"edges": second, "glitches": 0, "probe_resyncs": 0, "gaps": 0,
                "interval_min_us": 1_000_020, "interval_max_us": 1_000_030, "spread_us": 10},
        "acq": {"drop_s": 5 + second, "drop_samples": 100 * second, "over_s": 0},
        "esp_clock": {"ppm_vs_gps": 25.0, "pps_intervals": second},
        "time": t,
    }


def record(second, local_us, t_send=None, rtt=0.04, **kw):
    r = cs.reduce_status(status(second, local_us, **kw))
    send = (EPOCH + second * 1_000_000) / 1e6 + 1.28 if t_send is None else t_send
    r["host"] = {"t_send": send, "t_recv": send + rtt}
    return r


def series(intervals, **kw):
    local, out = 5_000_000, [record(0, 5_000_000, **kw)]
    for i, iv in enumerate(intervals, 1):
        local += iv
        out.append(record(i, local, **kw))
    return out


def test_parse_arp_reads_bsd_lines_and_lowercases_mac():
    text = ("? (192.0.2.7) at AA:BB:CC:DD:EE:01 on x0 expires in 9 seconds [ethernet]\n"
            "? (192.0.2.8) at (incomplete) on x0 [ethernet]\n")
    assert cs.parse_arp(text) == {"aa:bb:cc:dd:ee:01": "192.0.2.7"}


def test_resolve_mac_and_plain_host():
    arp = {"aa:bb:cc:dd:ee:01": "192.0.2.7"}
    assert cs.resolve("k=AA:BB:CC:DD:EE:01", arp) == ("k", "192.0.2.7")
    assert cs.resolve("k=node.local", arp) == ("k", "node.local")


def test_resolve_unknown_mac_and_bad_spec():
    with pytest.raises(LookupError, match="aa:bb:cc:dd:ee:02 not in the ARP table"):
        cs.resolve("k=aa:bb:cc:dd:ee:02", {})
    with pytest.raises(ValueError, match="name=mac-or-host"):
        cs.resolve("kasami", {})


def test_reduce_status_keeps_clock_fields_and_drops_position():
    out = cs.reduce_status(status(1, 6_000_000))
    assert out["pos"] == {"hacc_m": 2.5}
    assert "net" not in out
    assert out["gps"] == {"fix": 1, "sats": 9, "tacc_ns": 0, "pmtk_glitch": 3}
    assert out["time"]["boot_epoch_us"] == EPOCH + 1_000_000 - 6_000_000
    assert "40.29" not in json.dumps(out) and "79.12" not in json.dumps(out)


def test_interval_stats_recovers_the_injected_intervals():
    out = cs.analyse(series([1_000_020, 1_000_030, 1_000_022, 1_000_028]))
    m = out["measured_pps"]
    assert m["anchors"] == 5
    assert m["single_intervals"] == 4
    assert m["seconds_spanned"] == 4
    assert m["esp_ppm"] == pytest.approx(25.0)
    assert m["interval_p2p_us"] == 10
    assert m["interval_std_us"] == pytest.approx((68 / 3) ** 0.5)   # devs -5, 5, -3, 3
    assert m["interval_step_rms_us"] == pytest.approx((200 / 3) ** 0.5)  # steps 10, -8, 6
    assert out["holdover_to_500us_s"] == {
        "extrapolated_from_measured_ppm": pytest.approx(19.0),
        "declared_formula": pytest.approx(23.75)}


def test_skipped_second_counts_toward_rate_but_not_jitter():
    recs = [record(0, 5_000_000), record(2, 7_000_050), record(3, 8_000_070)]
    m = cs.analyse(recs)["measured_pps"]
    assert (m["seconds_spanned"], m["single_intervals"]) == (3, 1)
    assert m["esp_ppm"] == pytest.approx(70 / 3)
    assert m["interval_std_us"] is None


def test_repeated_polls_of_one_edge_count_once():
    recs = [record(0, 5_000_000), record(0, 5_000_000, age_us=1_900_000), record(1, 6_000_025)]
    m = cs.analyse(recs)["measured_pps"]
    assert (m["anchors"], m["single_intervals"]) == (2, 1)


def test_reboot_is_not_bridged():
    recs = [record(0, 5_000_000), record(1, 6_000_025),
            record(2, 40, boot="ffffffffffffffff")]
    out = cs.analyse(recs)
    assert out["rebooted"] is True
    assert out["measured_pps"]["seconds_spanned"] == 1
    assert out["counter_delta"] is None


def test_off_second_anchor_is_rejected():
    bad = record(1, 6_000_000)
    bad["time"]["since_edge_us"] += 7
    m = cs.analyse([record(0, 5_000_000), bad])["measured_pps"]
    assert (m["anchors"], m["anchors_off_second"]) == (1, 1)


def test_reduce_status_skips_the_trimmed_null_position():
    # A node asked without X-Hear-Auth answers "pos": null (#307). Was: TypeError in the poll
    # thread, which killed that node's survey.
    st = status(1, 6_000_000)
    st["pos"] = None
    out = cs.reduce_status(st)
    assert "pos" not in out
    assert out["gps"] == {"fix": 1, "sats": 9, "tacc_ns": 0, "pmtk_glitch": 3}


def test_twin_a_full_status_keeps_hacc():
    assert cs.reduce_status(status(1, 6_000_000))["pos"] == {"hacc_m": 2.5}


def test_a_survey_of_trimmed_statuses_runs_and_reports_no_hacc():
    st = [status(1 + k, 6_000_000 + k * 1_000_025) for k in range(3)]
    for x in st:
        x["pos"] = None
    now = [0.0]

    def fetch(host):
        return st.pop(0)

    def sleep(dt):
        now[0] += 1.0

    records, errors = cs.poll("h", 3.0, 1.0, fetch=fetch, clock=lambda: now[0], sleep=sleep)
    assert (len(records), errors) == (3, [])
    for r in records:
        r["host"] = {"t_send": 0.0, "t_recv": 0.0}
    assert cs.analyse(records)["declared"]["hacc_m"] is None


def test_the_admin_token_goes_in_the_header_never_the_url():
    req = cs.status_request("node.local", "tok-1")
    assert (req.full_url, req.get_header("X-hear-auth")) == ("http://node.local/status", "tok-1")


def test_twin_no_token_sends_no_header():
    req = cs.status_request("node.local", None)
    assert (req.full_url, req.header_items()) == ("http://node.local/status", [])


def test_counters_states_and_declared_sigma():
    recs = series([1_000_025] * 3)
    recs[2]["time"]["state"] = "HOLDOVER"
    recs[2]["time"]["sync_sigma_ns"] = 900_000_000
    out = cs.analyse(recs, [{"t": 0, "error": "TimeoutError"}])
    assert out["errors"] == 1
    assert out["states"] == {"LOCKED": 3, "HOLDOVER": 1}
    assert out["counter_delta"]["acq.drop_s"] == 3
    assert out["counter_delta"]["pps.edges"] == 3
    assert out["declared"]["samples_not_matching_formula"] == 1
    assert out["declared"]["sync_sigma_ns"] == {"min": 51_000, "median": 51_000,
                                                "max": 900_000_000}


def test_host_compare_uses_shortest_round_trip_and_exposes_a_whole_second():
    base = EPOCH / 1e6
    # utc_us is EPOCH+1.3 s; request midpoint EPOCH+0.3 s, so the node is 1 s ahead
    fast = record(0, 5_000_000, t_send=base + 0.29, rtt=0.02)
    slow = record(1, 6_000_025, t_send=base + 1.0, rtt=2.0)
    hc = cs.analyse([slow, fast])["host_compare"]
    assert hc["node_minus_host_ms"] == pytest.approx(1000.0, abs=0.01)
    assert hc["bound_ms"] == pytest.approx(10.0, abs=0.01)


def test_no_records_is_no_data_not_zero_jitter():
    out = cs.analyse([], [{"t": 0, "error": "URLError"}])
    assert (out["result"], out["samples"], out["errors"]) == ("no_data", 0, 1)
    assert "measured_pps" not in out


def test_poll_records_replies_and_errors():
    now = [100.0]
    calls = []

    def fetch(host):
        calls.append(host)
        now[0] += 0.25
        if len(calls) == 2:
            raise TimeoutError()
        return status(len(calls), 5_000_000)

    records, errors = cs.poll("h", 3.0, 1.0, fetch=fetch, clock=lambda: now[0],
                              sleep=lambda s: now.__setitem__(0, now[0] + s))
    assert calls == ["h", "h", "h"]
    assert [r["host"] for r in records] == [{"t_send": 100.0, "t_recv": 100.25},
                                            {"t_send": 102.0, "t_recv": 102.25}]
    assert errors == [{"t": 101.0, "error": "TimeoutError"}]
    assert "lat" not in records[0]["pos"]


@pytest.mark.parametrize("answers,code", [(True, 0), (False, 1)])
def test_main_exit_code_follows_whether_the_node_answered(monkeypatch, capsys, tmp_path,
                                                         answers, code):
    recs = series([1_000_025] * 2) if answers else []
    seen = []

    def fake_poll(host, duration, interval, fetch):
        seen.append((host, duration, interval))
        return recs, []

    monkeypatch.setattr(cs, "poll", fake_poll)
    path = tmp_path / "s.jsonl"
    assert cs.main(["k=192.0.2.9", "--duration", "3", "--samples", str(path)]) == code
    assert seen == [("192.0.2.9", 3.0, 0.9)]
    assert json.loads(capsys.readouterr().out)["k"]["samples"] == len(recs)
    lines = path.read_text().splitlines()
    assert [json.loads(x)["survey_name"] for x in lines] == ["k"] * len(recs)


@pytest.mark.parametrize("env,want", [
    ({"HEAR_ADMIN_TOKEN_K": "per-node", "HEAR_ADMIN_TOKEN": "fleet"}, "per-node"),
    ({"HEAR_ADMIN_TOKEN": "fleet"}, "fleet"),
    ({}, None),
])
def test_main_fetches_with_the_nodes_admin_token(monkeypatch, capsys, env, want):
    for k in ("HEAR_ADMIN_TOKEN_K", "HEAR_ADMIN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    tokens = []

    def fake_fetch(host, timeout=5.0, token=None):
        tokens.append((host, token))
        return status(1, 6_000_000)

    def fake_poll(host, duration, interval, fetch):
        fetch(host)
        return [], []

    monkeypatch.setattr(cs, "fetch_status", fake_fetch)
    monkeypatch.setattr(cs, "poll", fake_poll)
    assert cs.main(["k=192.0.2.9", "--duration", "1"]) == 1
    assert tokens == [("192.0.2.9", want)]
