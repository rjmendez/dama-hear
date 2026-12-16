"""GPS silence accounting (firmware/hear_node/gps_silence.h), compiled and executed.

The silence run drives HOLDOVER: clock_raw_state() returns HOLDOVER while ubx_silent_run > 0.
Before this header, the run counted NAV-PVT messages on every receiver. A PMTK (MediaTek L86)
receiver never sends UBX, so every esp32s3-i2s-gps node sat in HOLDOVER for its whole uptime.
Live evidence, 2026-12-16 12:45Z: ageev uptime_s 1542384, pps.edges 1542336,
time.ubx_silent_s 1542326, gps.ubx_pvt 0, gps.fix 1, time.state HOLDOVER.
"""
import ctypes
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HDR = ROOT / "firmware" / "hear_node" / "gps_silence.h"
INO = ROOT / "firmware" / "hear_node" / "hear_node.ino"


class Silence(ctypes.Structure):
    _fields_ = [("seen", ctypes.c_uint32), ("total", ctypes.c_uint32),
                ("run", ctypes.c_uint32), ("max", ctypes.c_uint32)]


@pytest.fixture(scope="module")
def lib(tmp_path_factory):
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("no cc on PATH: gps_silence.h could not be compiled")
    d = tmp_path_factory.mktemp("gps_silence")
    (d / "w.c").write_text(
        '#include "%s"\n' % HDR
        + "typedef struct { uint32_t seen, total, run, max; } w_s;\n"
          "uint32_t w_reports(int pmtk, uint32_t pvt, uint32_t rmc)"
          "{ return gps_time_reports(pmtk != 0, pvt, rmc); }\n"
          "void w_step(w_s *s, uint32_t reports, uint32_t span, int probed)"
          "{ gps_silence_step(&s->seen, &s->total, &s->run, &s->max, reports, span, probed != 0); }\n")
    so = d / "w.so"
    r = subprocess.run([cc, "-O2", "-fPIC", "-shared", "-Wall", "-Werror",
                        str(d / "w.c"), "-o", str(so)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lib = ctypes.CDLL(str(so))
    lib.w_reports.argtypes = [ctypes.c_int, ctypes.c_uint32, ctypes.c_uint32]
    lib.w_reports.restype = ctypes.c_uint32
    lib.w_step.argtypes = [ctypes.POINTER(Silence), ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int]
    lib.w_step.restype = None
    return lib


def _run(lib, pmtk, seconds, pvt_per_s, rmc_per_s, probed_at=()):
    """One pass per PPS second, the way loop() calls it."""
    s = Silence()
    pvt = rmc = 0
    for t in range(seconds):
        pvt += pvt_per_s
        rmc += rmc_per_s
        lib.w_step(ctypes.byref(s), lib.w_reports(pmtk, pvt, rmc), 1, 1 if t in probed_at else 0)
    return s.total, s.run, s.max


# ---------------------------------------------------------------- the bug, and its twin


def test_a_pmtk_receiver_sending_rmc_every_second_is_never_silent(lib):
    # The ageev case: RMC every second, NAV-PVT never. Before the fix this returned (600, 600, 600).
    assert _run(lib, pmtk=1, seconds=600, pvt_per_s=0, rmc_per_s=1) == (0, 0, 0)


def test_a_pmtk_receiver_whose_rmc_stopped_is_silent(lib):
    # Positive twin: the same receiver, nothing on the UART, is charged every second.
    assert _run(lib, pmtk=1, seconds=600, pvt_per_s=0, rmc_per_s=0) == (600, 600, 600)


def test_a_ubx_receiver_sending_nav_pvt_every_second_is_never_silent(lib):
    assert _run(lib, pmtk=0, seconds=600, pvt_per_s=1, rmc_per_s=0) == (0, 0, 0)


def test_a_ubx_receiver_is_not_rescued_by_nmea_it_happens_to_send(lib):
    # A u-blox module left in NMEA mode emits RMC-shaped text but no NAV-PVT: still silent.
    assert _run(lib, pmtk=0, seconds=600, pvt_per_s=0, rmc_per_s=1) == (600, 600, 600)


def test_the_run_resets_when_a_report_lands_and_max_keeps_the_record(lib):
    s = Silence()
    for reports in (0, 0, 0, 0, 1, 1, 2):         # 4 silent, report, 1 silent, report
        lib.w_step(ctypes.byref(s), reports, 1, 0)
    assert (s.seen, s.total, s.run, s.max) == (2, 5, 0, 4)


def test_a_span_is_charged_whole(lib):
    s = Silence()
    lib.w_step(ctypes.byref(s), 0, 32, 0)          # one blocking handler straddled 32 edges
    assert (s.total, s.run, s.max) == (32, 32, 32)


def test_probed_seconds_are_not_charged(lib):
    assert _run(lib, pmtk=1, seconds=20, pvt_per_s=0, rmc_per_s=0,
                probed_at=range(0, 11)) == (9, 9, 9)


def test_unprobed_seconds_are_charged(lib):
    # Twin of the probe exclusion: the same 20 s with no probe is charged in full.
    assert _run(lib, pmtk=1, seconds=20, pvt_per_s=0, rmc_per_s=0) == (20, 20, 20)


# ---------------------------------------------------------------- the sketch uses the header


def _code():
    src = INO.read_text(encoding="utf-8")
    src = re.sub(r"/\*.*?\*/", " ", src, flags=re.S)
    return re.sub(r"//.*", "", src)


def test_the_sketch_charges_silence_through_the_header_with_the_protocol_counter():
    code = _code()
    calls = re.findall(r"gps_silence_step\(([^;]*)\);", code)
    assert len(calls) == 1, calls
    assert re.search(r"gps_time_reports\(\s*GPS_PROTO\s*==\s*GPS_PMTK\s*,\s*ubx_pvt\s*,\s*pmtk_rmc\s*\)",
                     calls[0]), calls[0]
    assert re.search(r"\bspan\s*,\s*probed\s*$", calls[0].strip()), calls[0]
    assert "ubx_silent_run += span" not in code, "a second, inline silence counter came back"


def test_rmc_is_counted_after_the_checksum_and_before_the_fix_check():
    code = _code()
    body = code[code.index("static void pmtk_parse_rmc("):]
    body = body[:body.index("\n}\n")]
    i_ck = body.index("if (!nmea_checksum_ok(s)) return;")
    i_n = body.index("pmtk_rmc++")
    i_fix = body.index("if (status != 'A'")
    assert i_ck < i_n < i_fix


# ------------------------------------- the sketch's GPS restart watchdog, compiled and executed

_WD_PRE = r"""
#include <stdint.h>
#include "%(hdr)s"

#define GPS_UBX 0
#define GPS_PMTK 1
#define CLOCK_DISC_PROBE_RESYNC 0
static int GPS_PROTO;
static uint32_t now_ms, boot_ms, gps_bringup_ms, nmea_valid, ubx_pvt, pmtk_rmc, pps_count;
static volatile uint32_t seen, ubx_silent_s, ubx_silent_run, ubx_silent_max;
static bool pps_resync;
static uint32_t pps_resyncs, fs_clean_secs, pps_int_min, pps_int_max, gps_baud;
static const char *gps_pin_src = "";
static int gps_rx_pin, bringups;
static uint32_t millis() { return now_ms; }
static void logf(const char *, ...) {}
static void clock_mark_settle(uint32_t, int) {}
static void gps_bringup() { bringups++; gps_bringup_ms = now_ms; }
"""

_WD_API = r"""
extern "C" {
/* A link that delivered `good_s` one-per-second reports and then `quiet_s` PPS edges without one.
   Returns how many times the watchdog re-ran bring-up. The watchdog's retry count is a static in
   the sketch block, so it carries over between calls; the 60 s silence threshold dominates it
   only up to the 60 s retry wait, which is why each scenario restarts the clock far ahead. */
int w_link(int pmtk, uint32_t good_s, uint32_t quiet_s) {
  static uint32_t epoch = 0;
  epoch += 10000000u;
  GPS_PROTO = pmtk ? GPS_PMTK : GPS_UBX;
  now_ms = epoch; gps_bringup_ms = epoch; nmea_valid = 0; ubx_pvt = 0; pmtk_rmc = 0;
  seen = 0; ubx_silent_s = 0; ubx_silent_run = 0; ubx_silent_max = 0; bringups = 0;
  for (uint32_t t = 0; t < good_s + quiet_s; t++) {
    now_ms += 1000;
    if (t < good_s) { nmea_valid++; if (pmtk) pmtk_rmc++; else ubx_pvt++; }
    gps_silence_step(&seen, &ubx_silent_s, &ubx_silent_run, &ubx_silent_max,
                     gps_time_reports(pmtk != 0, ubx_pvt, pmtk_rmc), 1, false);
    watchdog_pass();
  }
  return bringups;
}
}
"""


def _watchdog_block():
    """The sketch's own watchdog: the brace block that declares gps_retries."""
    src = INO.read_text(encoding="utf-8")
    i = src.rindex("{", 0, src.index("static uint32_t gps_retries"))
    depth = 0
    for j in range(i, len(src)):
        if src.startswith("//", j) or src[j] not in "{}":
            continue
        depth += 1 if src[j] == "{" else -1
        if depth == 0:
            return src[i:j + 1]
    raise AssertionError("unbalanced braces in the GPS watchdog")


@pytest.fixture(scope="module")
def watchdog(tmp_path_factory):
    cxx = shutil.which("c++")
    if cxx is None:
        pytest.skip("no c++ on PATH: the GPS watchdog could not be compiled")
    d = tmp_path_factory.mktemp("gps_watchdog")
    (d / "w.cpp").write_text(
        _WD_PRE % {"hdr": HDR} + "static void watchdog_pass()\n" + _watchdog_block() + "\n" + _WD_API,
        encoding="utf-8")
    so = d / "w.so"
    r = subprocess.run([cxx, "-O1", "-fPIC", "-shared", str(d / "w.cpp"), "-o", str(so)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    w = ctypes.CDLL(str(so))
    w.w_link.argtypes = [ctypes.c_int, ctypes.c_uint32, ctypes.c_uint32]
    return w


def test_a_pmtk_link_that_goes_quiet_is_restarted_at_sixty_seconds_of_rmc_silence(watchdog):
    assert watchdog.w_link(1, 100, 59) == 0
    assert watchdog.w_link(1, 100, 60) == 1


def test_a_pmtk_link_still_sending_rmc_is_never_restarted(watchdog):
    assert watchdog.w_link(1, 600, 0) == 0


def test_a_ubx_link_that_goes_quiet_is_still_restarted_at_sixty_seconds(watchdog):
    assert watchdog.w_link(0, 100, 59) == 0
    assert watchdog.w_link(0, 100, 60) == 1
