"""gps_fix and gps_sats follow every GGA, with or without a position in it.

Runs the sketch's own nmea_checksum_ok() and nmea_gga_position(), compiled on the host from
hear_node.ino's text, against GGA sentences. A receiver that loses its fix sends GGA with fix 0,
its satellite count, and EMPTY position, HDOP and height fields. The parser used to take fix and
satellites only together with a whole position, so after a fix was lost both kept the last fixed
epoch's values: /status, the 30 s log and the health record (dama-hear#316) reported a fix that
was gone.
"""
from __future__ import annotations

import ctypes
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CODE = (ROOT / "firmware" / "hear_node" / "hear_node.ino").read_text(encoding="utf-8")


def _between(start: str, end: str) -> str:
    i = CODE.index(start)
    return CODE[i:CODE.index(end, i)]


SRC = r"""
#include <climits>
#include <cmath>
using std::isfinite;
#include <cstdint>
#include <cstdlib>
#include <cstring>
static volatile int gps_fix = 0, gps_sats = 0;
static volatile int32_t pos_lat_e7 = 0, pos_lon_e7 = 0, pos_hell_mm = 0, pos_hmsl_mm = 0;
static volatile uint32_t pos_hacc_mm = 0, pos_vacc_mm = 0;
static double pos_sum_lat = 0, pos_sum_lon = 0, pos_sum_hell = 0, pos_sum_hmsl = 0;
static uint32_t pos_n = 0;
#define POS_HACC_MAX_MM 25000u
%(checksum)s
%(gga)s
extern "C" {
int w_gga(const char *s) { return nmea_gga_position(s) ? 1 : 0; }
void w_state(long *o) {
  o[0] = gps_fix; o[1] = gps_sats; o[2] = pos_lat_e7; o[3] = (long)pos_n;
}
}
"""


@pytest.fixture()
def gga(tmp_path):
    cxx = shutil.which("c++") or shutil.which("g++")
    if cxx is None:
        pytest.skip("no C++ compiler on PATH: the GGA parser was NOT executed by this run")
    src = SRC % {
        "checksum": _between("static bool nmea_checksum_ok(", "static long long civil_to_unix_s("),
        "gga": _between("static bool nmea_gga_position(", "static void nmea_line("),
    }
    c, so = tmp_path / "gga.cpp", tmp_path / "gga.so"
    c.write_text(src, encoding="utf-8")
    r = subprocess.run([cxx, "-std=c++17", "-O1", "-fPIC", "-shared", "-w", str(c), "-o", str(so)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-3000:]
    return ctypes.CDLL(str(so))


def _sentence(body: str) -> bytes:
    cs = 0
    for ch in body.encode():
        cs ^= ch
    return ("$%s*%02X" % (body, cs)).encode()


FIXED = _sentence("GPGGA,023010.000,4807.038,N,01131.000,E,1,08,0.8,545.4,M,46.9,M,,")
NO_FIX = _sentence("GPGGA,023018.000,,,,,0,00,,,M,,M,,")
NO_FIX_TRACKING = _sentence("GPGGA,023019.000,,,,,0,03,,,M,,M,,")


def _state(lib):
    out = (ctypes.c_long * 4)()
    lib.w_state(out)
    return {"fix": out[0], "sats": out[1], "lat_e7": out[2], "pos_n": out[3]}


def test_a_fixed_gga_sets_fix_satellites_and_position(gga):
    assert gga.w_gga(FIXED) == 1
    assert _state(gga) == {"fix": 1, "sats": 8, "lat_e7": 481173000, "pos_n": 1}


def test_losing_the_fix_clears_fix_and_satellites_and_keeps_the_last_position(gga):
    assert gga.w_gga(FIXED) == 1
    assert gga.w_gga(NO_FIX) == 0                     # still no position in it
    assert _state(gga) == {"fix": 0, "sats": 0, "lat_e7": 481173000, "pos_n": 1}


def test_twin_satellites_tracked_without_a_fix_are_reported(gga):
    assert gga.w_gga(NO_FIX_TRACKING) == 0
    assert _state(gga) == {"fix": 0, "sats": 3, "lat_e7": 0, "pos_n": 0}


@pytest.mark.parametrize("bad", [
    NO_FIX[:-2] + b"00",                                # checksum
    _sentence("GPGGA,023018.000,,,,,x,00,,,M,,M,,"),     # fix not a number
    _sentence("GPGGA,023018.000,,,,,0,,,,M,,M,,"),       # satellites empty
    _sentence("GPGGA,023018.000,,,,,0,00"),              # too few fields
])
def test_a_gga_whose_fix_or_satellites_cannot_be_read_changes_nothing(gga, bad):
    assert gga.w_gga(FIXED) == 1
    assert gga.w_gga(bad) == 0
    assert _state(gga) == {"fix": 1, "sats": 8, "lat_e7": 481173000, "pos_n": 1}
