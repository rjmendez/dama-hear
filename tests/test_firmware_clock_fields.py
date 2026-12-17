"""Clock context in every pushed record: domain, holdover, fix, sats, sigma source and terms.

Compiles firmware/hear_node/clock_sigma.h and hear_push_payload.h -- the code the sketch runs --
and feeds what they emit to the receiver's own validators (tools/hear_heartbeat_receiver.py),
which is what the deployed receiver runs. The new keys are additive: the receiver that is already
deployed must take a record that carries them, and a record that does not must still be
byte-for-byte the old shape.
"""
import ctypes
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import hear_heartbeat_receiver as RX  # noqa: E402

FW = ROOT / "firmware" / "hear_node"


class Sigma(ctypes.Structure):
    _fields_ = [("anchor_ns", ctypes.c_uint64), ("drift_ns", ctypes.c_uint64),
                ("total_ns", ctypes.c_uint64), ("source", ctypes.c_char_p)]


@pytest.fixture(scope="module")
def lib(tmp_path_factory):
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("no cc on PATH: clock_sigma.h / hear_push_payload.h were NOT executed")
    d = tmp_path_factory.mktemp("clock_fields")
    (d / "w.c").write_text(
        '#include "%s"\n#include "%s"\n' % (FW / "clock_sigma.h", FW / "hear_push_payload.h")
        + "clock_sigma_t w_sigma(unsigned long long age, unsigned tacc)"
          "{return clock_sigma_terms(age, tacc);}\n"
          "const char *w_domain(int v){return clock_domain(v);}\n"
          "long long w_hold(int v,int h,unsigned long long a){return clock_holdover_s(v,h,a);}\n"
          # A heartbeat filled the way push_fill_heartbeat()+push_fill_clock() fill it.
          "int w_hb(int valid, int holdover, unsigned long long age_us, unsigned tacc,\n"
          "         int with_clk, char *out, size_t n){\n"
          "  clock_sigma_t s = clock_sigma_terms(age_us, tacc);\n"
          "  hear_push_heartbeat_t hb = {\n"
          '    .device_id = "nyquist", .node_class = "xiao-s3-pps", .fw_version = "abc1234",\n'
          "    .uptime_s = 7200, .gps_fix = 3, .time_valid = valid,\n"
          "    .utc_us = valid ? 1789256584000000LL : 0,\n"
          '    .clock_state = valid ? (holdover ? "HOLDOVER" : "LOCKED") : "FAULT",\n'
          "    .sync_sigma_ns = valid ? s.total_ns : 0, .anchor_age_us = valid ? age_us : 0,\n"
          "    .boot_epoch_us = valid ? 1789249384000000LL : 0,\n"
          '    .boot_id = "0011223344556677", .discontinuity_flags = 0,\n'
          "    .wifi_has_rssi = 1, .wifi_rssi_dbm = -60};\n"
          "  if (with_clk) {\n"
          "    hb.clk.domain = clock_domain(valid);\n"
          "    hb.clk.holdover_s = clock_holdover_s(valid, holdover, age_us);\n"
          "    hb.clk.fix = 3; hb.clk.sats = 11;\n"
          "    hb.clk.sigma_source = valid ? s.source : 0;\n"
          "    hb.clk.sigma_anchor_ns = valid ? s.anchor_ns : 0;\n"
          "    hb.clk.sigma_drift_ns = valid ? s.drift_ns : 0;\n"
          "  }\n"
          "  return hear_push_heartbeat_json(&hb, out, n);}\n"
          "int w_ev(int with_clk, char *out, size_t n){\n"
          "  clock_sigma_t s = clock_sigma_terms(30000000ull, 0);\n"
          "  hear_push_event_t ev = {\n"
          '    .device_id = "nyquist", .node_class = "xiao-s3-pps", .fw_version = "abc1234",\n'
          '    .uptime_s = 7201, .event_type = "clip_written", .event_seq = 9,\n'
          '    .time_valid = 1, .utc_us = 1789256584000000LL, .clock_state = "HOLDOVER",\n'
          "    .sync_sigma_ns = s.total_ns, .anchor_age_us = 30000000ull,\n"
          '    .boot_epoch_us = 1789249384000000LL, .boot_id = "0011223344556677",\n'
          '    .clip_basename = "nyquist-00000aabbcc-0000001234.wav",\n'
          "    .clips_written = 9, .clips_evicted = 0};\n"
          "  if (with_clk) {\n"
          "    ev.clk.domain = clock_domain(1); ev.clk.holdover_s = clock_holdover_s(1,1,30000000ull);\n"
          "    ev.clk.fix = 0; ev.clk.sats = 0; ev.clk.sigma_source = s.source;\n"
          "    ev.clk.sigma_anchor_ns = s.anchor_ns; ev.clk.sigma_drift_ns = s.drift_ns;\n"
          "  }\n"
          "  return hear_push_event_json(&ev, out, n);}\n"
          # A caller that hands the encoder sigma terms and a holdover with an INVALID time:
          # the encoder itself must still write them null, as the receiver demands of sigma.
          "int w_clk_untrusted(char *out, size_t n){\n"
          '  hear_push_clock_t c = {.domain = "monotonic", .holdover_s = 42, .fix = 1,\n'
          '                         .sats = 4, .sigma_source = "gps_tacc",\n'
          "                         .sigma_anchor_ns = 9, .sigma_drift_ns = 9};\n"
          "  return hear_push_clock_json(0, &c, out, n);}\n"
          "int w_clk_trusted(char *out, size_t n){\n"
          '  hear_push_clock_t c = {.domain = "gps_pps", .holdover_s = 42, .fix = 1,\n'
          '                         .sats = 4, .sigma_source = "gps_tacc",\n'
          "                         .sigma_anchor_ns = 9, .sigma_drift_ns = 9};\n"
          "  return hear_push_clock_json(1, &c, out, n);}\n")
    so = d / "w.so"
    r = subprocess.run([cc, "-std=gnu99", "-O2", "-fPIC", "-shared", "-Wall", "-Werror",
                        str(d / "w.c"), "-o", str(so)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lib = ctypes.CDLL(str(so))
    lib.w_sigma.argtypes = [ctypes.c_ulonglong, ctypes.c_uint]
    lib.w_sigma.restype = Sigma
    lib.w_domain.argtypes = [ctypes.c_int]
    lib.w_domain.restype = ctypes.c_char_p
    lib.w_hold.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_ulonglong]
    lib.w_hold.restype = ctypes.c_longlong
    lib.w_hb.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_ulonglong, ctypes.c_uint,
                         ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t]
    lib.w_ev.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t]
    for name in ("w_clk_untrusted", "w_clk_trusted"):
        getattr(lib, name).argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    return lib


def _json(fn, *args):
    buf = ctypes.create_string_buffer(1024)
    n = fn(*args, buf, len(buf))
    assert n > 0
    return buf.value.decode()


class TestSigmaTerms:
    def test_a_good_fix_keeps_the_envelope_and_the_old_total(self, lib):
        s = lib.w_sigma(1_000_000, 30)   # 1 s from the anchor, tAcc 30 ns (live fleet value)
        assert (s.anchor_ns, s.drift_ns, s.total_ns, s.source) == (
            25000, 20000, 45000, b"pps_envelope")

    def test_a_measured_tacc_above_the_envelope_is_the_anchor_term(self, lib):
        s = lib.w_sigma(1_000_000, 80000)
        assert (s.anchor_ns, s.drift_ns, s.total_ns, s.source) == (
            80000, 20000, 100000, b"gps_tacc")

    def test_tacc_exactly_at_the_envelope_is_still_the_envelope(self, lib):
        s = lib.w_sigma(0, 25000)
        assert (s.anchor_ns, s.source) == (25000, b"pps_envelope")

    def test_twin_one_nanosecond_over_is_measured(self, lib):
        s = lib.w_sigma(0, 25001)
        assert (s.anchor_ns, s.total_ns, s.source) == (25001, 25001, b"gps_tacc")

    def test_no_tacc_reported_is_the_envelope(self, lib):
        s = lib.w_sigma(3_600_000_000, 0)   # an hour of free run, PMTK module
        assert (s.anchor_ns, s.drift_ns, s.source) == (25000, 72_000_000, b"pps_envelope")

    def test_drift_rounds_half_up(self, lib):
        assert lib.w_sigma(25, 0).drift_ns == 1      # 0.5 ns
        assert lib.w_sigma(24, 0).drift_ns == 0      # 0.48 ns


class TestDomainAndHoldover:
    def test_domain_names_are_the_ingest_clock_tiers(self, lib):
        assert (lib.w_domain(1), lib.w_domain(0)) == (b"gps_pps", b"monotonic")

    def test_holdover_is_the_anchor_age_in_whole_seconds(self, lib):
        assert lib.w_hold(1, 1, 90_999_999) == 90

    def test_twin_locked_is_zero(self, lib):
        assert lib.w_hold(1, 0, 90_999_999) == 0

    def test_no_anchor_is_unknown(self, lib):
        assert lib.w_hold(0, 1, 90_999_999) == -1


class TestTheRecordCarriesItAndTheReceiverTakesIt:
    def test_a_holdover_heartbeat_carries_the_clock_context(self, lib):
        got = json.loads(_json(lib.w_hb, 1, 1, 600_000_000, 30, 1))
        assert got["time"] == {
            "valid": True, "state": "HOLDOVER", "sync_sigma_ns": 12_025_000,
            "anchor_age_us": 600_000_000, "boot_epoch_us": 1789249384000000,
            "boot_id": "0011223344556677", "discontinuity_flags": 0,
            "domain": "gps_pps", "holdover_s": 600, "fix": 3, "sats": 11,
            "sigma_source": "pps_envelope",
            "sigma_terms_ns": {"anchor": 25000, "drift": 12_000_000},
        }

    def test_the_terms_add_up_to_the_sigma_every_record_already_carries(self, lib):
        t = json.loads(_json(lib.w_hb, 1, 0, 2_000_000, 90000, 1))["time"]
        assert t["sigma_terms_ns"]["anchor"] + t["sigma_terms_ns"]["drift"] == t["sync_sigma_ns"]
        assert (t["sigma_source"], t["sync_sigma_ns"], t["holdover_s"]) == ("gps_tacc", 130000, 0)

    def test_no_fix_heartbeat_is_monotonic_with_null_sigma(self, lib):
        t = json.loads(_json(lib.w_hb, 0, 0, 0, 0, 1))["time"]
        assert {k: t[k] for k in ("domain", "holdover_s", "sigma_source", "sigma_terms_ns",
                                  "fix", "sats")} == {
            "domain": "monotonic", "holdover_s": None, "sigma_source": None,
            "sigma_terms_ns": None, "fix": 3, "sats": 11}

    @pytest.mark.parametrize("valid,holdover", [(1, 1), (1, 0), (0, 0)])
    def test_the_receiver_accepts_the_new_heartbeat(self, lib, valid, holdover):
        body = json.loads(_json(lib.w_hb, valid, holdover, 600_000_000, 30, 1))
        checked = RX.validate_heartbeat_payload(body)
        assert checked["time"]["domain"] == ("gps_pps" if valid else "monotonic")

    def test_the_receiver_accepts_the_new_event(self, lib):
        body = json.loads(_json(lib.w_ev, 1))
        checked = RX.validate_event_payload(body)
        assert (checked["time"]["holdover_s"], checked["time"]["sigma_source"]) == (
            30, "pps_envelope")

    def test_twin_without_the_clock_context_the_time_object_is_the_old_one(self, lib):
        t = json.loads(_json(lib.w_hb, 1, 1, 600_000_000, 30, 0))["time"]
        assert sorted(t) == ["anchor_age_us", "boot_epoch_us", "boot_id",
                             "discontinuity_flags", "state", "sync_sigma_ns", "valid"]
        assert RX.validate_heartbeat_payload(
            json.loads(_json(lib.w_hb, 1, 1, 600_000_000, 30, 0)))["time"]["state"] == "HOLDOVER"

    def test_twin_the_receiver_still_refuses_a_bad_time_block(self, lib):
        body = json.loads(_json(lib.w_hb, 1, 1, 600_000_000, 30, 1))
        body["time"]["state"] = "FAULT"
        with pytest.raises(RX.RequestError, match="time.state FAULT requires time.valid false"):
            RX.validate_heartbeat_payload(body)


class TestTheEncoderEnforcesTheNullRule:
    def test_untrusted_time_writes_holdover_and_sigma_null_whatever_it_is_handed(self, lib):
        got = json.loads("{" + _json(lib.w_clk_untrusted)[1:] + "}")
        assert got == {"domain": "monotonic", "holdover_s": None, "fix": 1, "sats": 4,
                       "sigma_source": None, "sigma_terms_ns": None}

    def test_twin_trusted_time_writes_them(self, lib):
        got = json.loads("{" + _json(lib.w_clk_trusted)[1:] + "}")
        assert got == {"domain": "gps_pps", "holdover_s": 42, "fix": 1, "sats": 4,
                       "sigma_source": "gps_tacc", "sigma_terms_ns": {"anchor": 9, "drift": 9}}
