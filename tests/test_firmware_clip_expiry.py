"""24 h expiry of the clips on the node's card, EXECUTED.

firmware/hear_node/clip_expiry.h is the decision hear_node.ino's clip_expiry_tick() makes for
every clip: it is compiled here with cc and called through ctypes, so each value below is what
the node computes, not a Python re-derivation. Owner rule: audio is kept 24 h at most; nothing is
deleted until the node's own time is trustworthy; a clip whose time cannot be established counts
as expired once it is.
"""
import ctypes
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HDR = ROOT / "firmware" / "hear_node" / "clip_expiry.h"
INO = ROOT / "firmware" / "hear_node" / "hear_node.ino"

H = 3600 * 1000000
DAY = 24 * H
NOW = 1797465600000000          # 2026-12-16T00:00:00Z
DETS_HDR = ("node_id,utc_us,uptime_s,sample,pps_n,us_since_pps,trigger,flags,fs_hz,sketch_back,"
            "frame_hex,clip,clip_why,sync_sigma_ns,clock_state,anchor_age_us,boot_epoch_us,"
            "boot_id,clock_discontinuity_flags")
CLIP = "nyquist-00000ca1b2c3-0000160000.wav"
OTHER_BOOT = "nyquist-00000bffeedd-0000160000.wav"


@pytest.fixture(scope="module")
def ce(tmp_path_factory):
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("no cc on PATH: clip_expiry.h could not be compiled, so the expiry decision "
                    "was NOT executed by this run")
    d = tmp_path_factory.mktemp("clip_expiry")
    (d / "w.c").write_text(
        '#include "%s"\n' % HDR
        + "int w_judge(int t,long long now,int tb,long long ru,long long su,long long max)"
          "{return ce_judge(t,now,tb,ru,su,max);}\n"
          "int w_name(const char*n){return ce_is_clip_name(n);}\n"
          "int w_cols(const char*h,int*u,int*c){return ce_header_cols(h,u,c);}\n"
          "int w_row(const char*l,int u,int c,long long*t,char*b,unsigned long n)"
          "{int64_t v=0;int r=ce_row(l,u,c,&v,b,n);*t=v;return r;}\n"
          "int w_boot(const char*n,const char*r){return ce_this_boot(n,r);}\n"
          "long long w_max(void){return CE_MAX_AGE_US;}\n")
    so = d / "ce.so"
    subprocess.run([cc, "-std=c99", "-Wall", "-Werror", "-shared", "-fPIC", "-o", str(so),
                    str(d / "w.c")], check=True)
    lib = ctypes.CDLL(str(so))
    lib.w_judge.argtypes = [ctypes.c_int, ctypes.c_longlong, ctypes.c_int, ctypes.c_longlong,
                            ctypes.c_longlong, ctypes.c_longlong]
    lib.w_name.argtypes = [ctypes.c_char_p]
    lib.w_cols.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_int),
                           ctypes.POINTER(ctypes.c_int)]
    lib.w_row.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int,
                          ctypes.POINTER(ctypes.c_longlong), ctypes.c_char_p, ctypes.c_ulong]
    lib.w_boot.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    lib.w_max.restype = ctypes.c_longlong
    return lib


WAIT, KEEP, EXPIRE = 0, 1, 2


def _decide(ce, *, time_ok=1, now=NOW, this_boot=0, clip_utc=0, sample_utc=0):
    """ce_judge(), the one call clip_expiry_tick() makes per clip: row date, sample date."""
    return ce.w_judge(time_ok, now, this_boot, clip_utc, sample_utc, DAY)


class TestTheBoundary:
    def test_the_compiled_maximum_is_exactly_24_hours(self, ce):
        assert ce.w_max() == 86400000000

    def test_a_clip_exactly_24_h_old_expires(self, ce):
        assert _decide(ce, clip_utc=NOW - DAY) == EXPIRE

    def test_a_clip_one_microsecond_younger_than_24_h_stays(self, ce):
        assert _decide(ce, clip_utc=NOW - DAY + 1) == KEEP

    def test_october_expires(self, ce):
        assert _decide(ce, clip_utc=NOW - 60 * DAY) == EXPIRE

    def test_today_stays(self, ce):
        assert _decide(ce, clip_utc=NOW - 3 * H) == KEEP


class TestNothingIsDeletedOnAnUntrustedClock:
    def test_untrusted_time_waits_even_for_a_clip_dated_months_ago(self, ce):
        assert _decide(ce, time_ok=0, clip_utc=NOW - 60 * DAY) == WAIT

    def test_untrusted_time_waits_for_an_undated_clip(self, ce):
        assert _decide(ce, time_ok=0, clip_utc=0) == WAIT

    def test_a_clock_reading_before_2026_is_not_trusted_even_when_flagged_ok(self, ce):
        assert _decide(ce, now=1700000000000000, clip_utc=0) == WAIT

    def test_twin_trusted_time_does_decide(self, ce):
        assert _decide(ce, time_ok=1, clip_utc=0) == EXPIRE


class TestUnknownTimeCountsAsExpired:
    def test_no_row_expires(self, ce):
        assert _decide(ce, clip_utc=0) == EXPIRE

    def test_a_stamp_more_than_60_s_in_the_future_is_unknown(self, ce):
        assert _decide(ce, clip_utc=NOW + 60 * 1000000 + 1) == EXPIRE

    def test_twin_a_stamp_60_s_ahead_is_still_a_time(self, ce):
        assert _decide(ce, clip_utc=NOW + 60 * 1000000) == KEEP


class TestTheRunningBootsClips:
    """A clip written seconds ago has no dets row yet (rows wait for the clip to resolve). Dated
    by uptime alone, a node up past 24 h deleted its newest clip; it is dated from its sample."""

    def test_a_fresh_clip_with_no_row_on_a_node_up_30_h_stays(self, ce):
        assert _decide(ce, this_boot=1, clip_utc=0, sample_utc=NOW - 5 * 1000000) == KEEP

    def test_a_this_boot_clip_whose_sample_dates_it_24_h_back_expires(self, ce):
        assert _decide(ce, this_boot=1, clip_utc=0, sample_utc=NOW - DAY) == EXPIRE

    def test_twin_one_microsecond_younger_by_sample_stays(self, ce):
        assert _decide(ce, this_boot=1, clip_utc=0, sample_utc=NOW - DAY + 1) == KEEP

    def test_the_row_date_wins_over_the_sample_date(self, ce):
        assert _decide(ce, this_boot=1, clip_utc=NOW - DAY, sample_utc=NOW - H) == EXPIRE

    def test_a_sample_date_means_nothing_for_another_boots_clip(self, ce):
        assert _decide(ce, this_boot=0, clip_utc=0, sample_utc=NOW - H) == EXPIRE

    def test_an_undated_clip_of_this_boot_is_kept(self, ce):
        assert _decide(ce, this_boot=1, clip_utc=0, sample_utc=0) == KEEP

    def test_a_future_sample_date_is_no_date(self, ce):
        assert _decide(ce, this_boot=1, sample_utc=NOW + 61 * 1000000) == KEEP
        assert _decide(ce, this_boot=0, clip_utc=NOW + 61 * 1000000) == EXPIRE

    def test_the_boot_tag_identifies_this_boots_clips(self, ce):
        assert ce.w_boot(CLIP.encode(), b"a1b2c3") == 1

    def test_twin_another_boots_tag_is_not_this_boot(self, ce):
        assert ce.w_boot(OTHER_BOOT.encode(), b"a1b2c3") == 0

    def test_a_legacy_name_is_never_this_boot(self, ce):
        assert ce.w_boot(b"clip-0001.wav", b"a1b2c3") == 0


class TestOnlyClipWavsAreDeletable:
    @pytest.mark.parametrize("name", [CLIP, "clip-0001.wav"])
    def test_a_flat_wav_is_a_clip(self, ce, name):
        assert ce.w_name(name.encode()) == 1

    @pytest.mark.parametrize("name", ["dets.csv", "gate.cfg", "health-prev.csv", "seg-0001.spl",
                                      "sub/x.wav", ".wav", ".hidden.wav", "x.wav.tmp", ""])
    def test_nothing_else_is(self, ce, name):
        assert ce.w_name(name.encode()) == 0


class TestTheDetsRowsAreTheTimeBase:
    def _cols(self, ce, hdr):
        u, c = ctypes.c_int(), ctypes.c_int()
        ok = ce.w_cols(hdr.encode(), ctypes.byref(u), ctypes.byref(c))
        return ok, u.value, c.value

    def test_columns_are_found_by_name_in_the_current_header(self, ce):
        assert self._cols(ce, DETS_HDR) == (1, 1, 11)

    def test_columns_are_found_in_an_older_layout_too(self, ce):
        assert self._cols(ce, "node_id,clip,utc_us\r") == (1, 2, 1)

    def test_a_header_without_a_clip_column_dates_nothing(self, ce):
        assert self._cols(ce, "node_id,utc_us,uptime_s")[0] == 0

    def _row(self, ce, line, u=1, c=11):
        t = ctypes.c_longlong()
        b = ctypes.create_string_buffer(64)
        ok = ce.w_row(line.encode(), u, c, ctypes.byref(t), b, 64)
        return ok, t.value, b.value.decode()

    def _line(self, utc, clip):
        return "nyquist,%s,10,160000,9,12,1,0,16000.000,64,ab,%s,ok,25000,locked,1,2,b,0" % (
            utc, clip)

    def test_a_row_dates_its_clip(self, ce):
        assert self._row(ce, self._line(NOW - H, "/clips/" + CLIP)) == (1, NOW - H, CLIP)

    def test_a_row_stamped_zero_names_the_clip_undated(self, ce):
        assert self._row(ce, self._line(0, "/clips/" + CLIP)) == (1, 0, CLIP)

    def test_a_row_without_a_clip_names_nothing(self, ce):
        assert self._row(ce, self._line(NOW, ""))[0] == 0

    def test_a_row_naming_a_non_wav_names_nothing(self, ce):
        assert self._row(ce, self._line(NOW, "/dets.csv"))[0] == 0

    def test_a_stamp_from_before_2026_is_undated(self, ce):
        # 2025-12-31T23:59:59.999999Z: a clock that never locked, not a date.
        assert self._row(ce, self._line(1767225599999999, "/clips/" + CLIP)) == (1, 0, CLIP)

    def test_twin_the_first_microsecond_of_2026_is_a_date(self, ce):
        assert self._row(ce, self._line(1767225600000000, "/clips/" + CLIP)) == (
            1, 1767225600000000, CLIP)

    def test_a_stamp_past_2100_is_undated(self, ce):
        assert self._row(ce, self._line(4102444800000001, "/clips/" + CLIP)) == (1, 0, CLIP)

    def test_twin_2100_itself_is_a_date(self, ce):
        assert self._row(ce, self._line(4102444800000000, "/clips/" + CLIP)) == (
            1, 4102444800000000, CLIP)

    def test_a_negative_stamp_is_undated(self, ce):
        assert self._row(ce, self._line(-5, "/clips/" + CLIP)) == (1, 0, CLIP)


def _code():
    src = INO.read_text()
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return "\n".join(l.split("//")[0] for l in src.splitlines())


def test_the_sketch_runs_the_sweep_every_loop_pass_and_reports_it():
    code = _code()
    loop = code[code.index("void loop()"):]
    assert "clip_expiry_tick();" in loop
    tick = code[code.index("static void clip_expiry_tick()"):]
    tick = tick[:tick.index("\n}\n")]
    # the decision is ce_judge with the clip's row date AND, for this boot, its sample date
    assert "ce_judge(1, now, tb, c.utc, tb ? ce_sample_utc(c.k.legacy, c.k.sample) : 0, " \
           "CE_MAX_AGE_US)" in tick
    assert '\\"expired\\":%lu,\\"expired_unknown\\":%lu,\\"expiry\\":\\"%s\\"' in code
