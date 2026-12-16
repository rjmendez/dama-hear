"""spool_pump()'s send gate (hear_spool_send_due in spool_push.h), compiled and executed.

Live evidence for the bug, nyquist 2026-12-16: backlog 5167, endpoint answering 404,
spool.failures 405 at uptime 488 s and 1183 at 1362 s -- about 0.9 retries a second, because a
backlog of at least one full batch bypassed the failure backoff as well as the flush timer.
"""
import ctypes
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HDR = ROOT / "firmware" / "hear_node" / "spool_push.h"
INO = ROOT / "firmware" / "hear_node" / "hear_node.ino"
FULL = 8          # HEAR_SPOOL_BATCH_MAX_ITEMS, asserted against the header below


@pytest.fixture(scope="module")
def lib(tmp_path_factory):
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("no cc on PATH: spool_push.h could not be compiled")
    d = tmp_path_factory.mktemp("spool_gate")
    (d / "w.c").write_text(
        '#include "%s"\n' % HDR
        + "int w_due(uint32_t now, uint32_t next, uint32_t backlog, uint32_t failures)"
          "{ return hear_spool_send_due(now, next, backlog, failures) ? 1 : 0; }\n"
          "unsigned w_full(void){ return HEAR_SPOOL_BATCH_MAX_ITEMS; }\n")
    so = d / "w.so"
    r = subprocess.run([cc, "-O2", "-fPIC", "-shared", "-Wall", "-Werror",
                        str(d / "w.c"), "-o", str(so)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lib = ctypes.CDLL(str(so))
    lib.w_due.argtypes = [ctypes.c_uint32] * 4
    lib.w_due.restype = ctypes.c_int
    lib.w_full.restype = ctypes.c_uint
    return lib


def test_the_full_batch_size_is_the_one_this_file_assumes(lib):
    assert lib.w_full() == FULL


def test_a_failing_endpoint_with_a_large_backlog_waits_out_the_backoff(lib):
    # The nyquist case: 5167 records, one failure, next attempt 20 s away. Before the fix: 1.
    assert lib.w_due(100_000, 120_000, 5167, 1) == 0


def test_a_healthy_endpoint_with_a_full_batch_skips_the_flush_timer(lib):
    # Positive twin: no failures, a full batch waiting, the flush timer 30 s away -> send now.
    assert lib.w_due(100_000, 130_000, 5167, 0) == 1


def test_a_partial_batch_waits_for_the_flush_timer(lib):
    assert lib.w_due(100_000, 130_000, FULL - 1, 0) == 0


def test_once_the_deadline_passes_any_backlog_is_sent(lib):
    assert lib.w_due(120_000, 120_000, 1, 7) == 1
    assert lib.w_due(120_001, 120_000, 5167, 7) == 1


def test_an_empty_spool_never_sends(lib):
    assert lib.w_due(120_001, 120_000, 0, 0) == 0


def test_the_deadline_comparison_survives_millis_wraparound(lib):
    # millis() wraps at 2^32 ms (~49.7 days); ageev has run 17.8 days on one boot.
    assert lib.w_due(5, 0xFFFF_FFF0, 5167, 3) == 1             # deadline was 21 ms ago
    assert lib.w_due(0xFFFF_FFF0, 5, 5167, 3) == 0             # deadline is 21 ms ahead


def test_spool_pump_gates_on_the_header_with_the_live_failure_count():
    src = re.sub(r"//.*", "", re.sub(r"/\*.*?\*/", " ", INO.read_text(encoding="utf-8"), flags=re.S))
    body = src[src.index("static void spool_pump()"):]
    body = body[:body.index("hear_spool_batch_plan_t plan")]
    assert re.search(r"if\s*\(\s*!hear_spool_send_due\(\s*millis\(\)\s*,\s*spool_next_send_ms\s*,"
                     r"\s*spool_backlog_records\s*,\s*spool_failures\s*\)\s*\)\s*return;", body), body
    assert "HEAR_SPOOL_BATCH_MAX_ITEMS" not in body, "a second, inline bypass came back"


# ------------------------------------------- the sketch's own append and pump, compiled and run

_HARNESS_PRE = r"""
#include <stdarg.h>
#include "%(hdr)s"

static uint32_t now_ms = 100000;
static uint32_t millis() { return now_ms; }
static long random(long n) { return n - 1; }        /* full jitter at its upper bound */
static void logf(const char *, ...) {}
#define WL_CONNECTED 3
static struct { int status() { return WL_CONNECTED; } } WiFi;
#define FILE_APPEND "a"
struct File {
  operator bool() const { return true; }
  size_t write(const uint8_t *, size_t n) { return n; }
  void flush() {}
  void close() {}
};
static struct { File open(const char *, const char *) { return File(); } } SD;
"""

_HARNESS_STUBS = r"""
struct HearPushEvent {};
static bool spool_enabled = true, sd_ok = true, sta_ok = true;
static uint32_t spool_next_seq = 1, spool_oldest_seq = 1, spool_backlog_records = 0;
static uint32_t spool_next_send_ms = 0, spool_failures = 0, spool_sends_ok = 0;
static uint32_t spool_last_attempt_s = 0, spool_last_ok_s = 0, spool_last_fail_log_ms = 0;
static int spool_last_code = 0;
static uint16_t spool_gen = 1, spool_next_segment_idx = 1;
static size_t spool_segment_count = 0;
static struct HearSpoolSegmentInfo spool_segments[HEAR_SPOOL_MAX_SEGMENTS];
static uint8_t spool_record_buf[HEAR_SPOOL_RECORD_STAGE_MAX];
static char spool_event_json[HEAR_SPOOL_EVENT_JSON_MAX];
static char spool_batch_body[HEAR_SPOOL_BATCH_BODY_MAX];
static uint8_t spool_receipt_buf[64];

static int posts = 0, post_ok = 1, apply_ok = 1;
static void push_fill_event(const struct HearPushEvent *, hear_push_event_t *ev) {
  ev->device_id = "n"; ev->node_class = "c"; ev->fw_version = "f"; ev->event_type = "clip_written";
  ev->clock_state = "FAULT"; ev->boot_id = "0011223344556677"; ev->clip_basename = "a.wav";
}
static bool sd_cache_prune(size_t, const char *) { return true; }
static bool sd_cache_above_target(size_t) { return true; }
static bool spool_scan_segments(bool) { return true; }
static const char *push_token_runtime() { return "t"; }
static unsigned long push_uptime_s() { return now_ms / 1000; }
static bool spool_collect_batch(hear_spool_batch_plan_t *plan, size_t *n) {
  plan->item_count = 8; *n = 2; return true;
}
static bool spool_post_batch(const char *, size_t, const char *, int *code, size_t *len) {
  posts++; *code = post_ok ? 200 : 404; *len = 0; return post_ok;
}
static bool spool_apply_watermark(const hear_spool_batch_plan_t *, const uint8_t *, size_t,
                                  uint32_t *acked) {
  if (apply_ok) *acked = 8;
  return apply_ok;
}
static void spool_drop_acked(uint32_t acked) { spool_backlog_records -= acked; }
"""

_HARNESS_API = r"""
extern "C" {
void h_reset(uint32_t backlog, uint32_t failures, uint32_t next_in_ms, int pok, int aok) {
  now_ms = 100000; posts = 0; post_ok = pok; apply_ok = aok;
  spool_backlog_records = backlog; spool_failures = failures;
  spool_next_send_ms = now_ms + next_in_ms; spool_segment_count = 0; spool_next_seq = 1;
}
int h_append() {
  HearPushEvent ev;
  return spool_append_event(&ev);
}
void h_run(uint32_t passes, uint32_t step_ms) {       /* one pump per loop() pass */
  for (uint32_t i = 0; i < passes; i++) { spool_pump(); now_ms += step_ms; }
}
int h_posts() { return posts; }
uint32_t h_failures() { return spool_failures; }
uint32_t h_backlog() { return spool_backlog_records; }
int32_t h_next_in() { return (int32_t)(spool_next_send_ms - now_ms); }
}
"""


def _definition(src, signature):
    """The sketch's own text for one brace-delimited definition."""
    i = src.index(signature)
    depth = 0
    for j in range(src.index("{", i), len(src)):
        depth += {"{": 1, "}": -1}.get(src[j], 0)
        if depth == 0:
            return src[i:j + 1]
    raise AssertionError("unbalanced braces after %s" % signature)


@pytest.fixture(scope="module")
def sketch(tmp_path_factory):
    cxx = shutil.which("c++")
    if cxx is None:
        pytest.skip("no c++ on PATH: the sketch's spool functions could not be compiled")
    src = INO.read_text(encoding="utf-8")
    defines = "\n".join(re.findall(
        r"^#define (?:HEAR_PUSH_BODY_MAX|HEAR_PUSH_RETRY_BASE_MS|HEAR_PUSH_HEARTBEAT_MAX_MS|HEAR_PUSH_FAIL_LOG_MS|"
        r"HEAR_SPOOL_(?:FLUSH_MS|SEGMENT_MAX_BYTES|MAX_SEGMENTS|SEG_PATH_MAX|RECORD_STAGE_MAX))\b.*$",
        src, flags=re.M))
    code = "\n".join([
        _HARNESS_PRE % {"hdr": HDR}, defines,
        _definition(src, "struct HearSpoolSegmentInfo {") + ";",
        _HARNESS_STUBS,
        _definition(src, "static uint32_t spool_backoff_ms()"),
        _definition(src, "static void spool_schedule_send("),
        _definition(src, "static bool spool_append_event("),
        _definition(src, "static void spool_pump()"),
        _HARNESS_API])
    d = tmp_path_factory.mktemp("spool_sketch")
    (d / "w.cpp").write_text(code, encoding="utf-8")
    so = d / "w.so"
    r = subprocess.run([cxx, "-O1", "-fPIC", "-shared", str(d / "w.cpp"), "-o", str(so)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    h = ctypes.CDLL(str(so))
    h.h_reset.argtypes = [ctypes.c_uint32] * 3 + [ctypes.c_int] * 2
    h.h_run.argtypes = [ctypes.c_uint32] * 2
    h.h_failures.restype = h.h_backlog.restype = ctypes.c_uint32
    h.h_next_in.restype = ctypes.c_int32
    return h


def test_appending_during_a_failure_backoff_does_not_move_the_deadline(sketch):
    sketch.h_reset(100, 3, 4000, 0, 1)
    assert sketch.h_append() == 1
    assert (sketch.h_backlog(), sketch.h_next_in()) == (101, 4000)
    sketch.h_run(400, 10)                                  # 3.99 s: still inside the backoff
    assert sketch.h_posts() == 0


def test_appending_the_eighth_record_to_a_healthy_spool_sends_at_once(sketch):
    sketch.h_reset(FULL - 1, 0, 30_000, 1, 1)
    assert sketch.h_append() == 1
    assert (sketch.h_backlog(), sketch.h_next_in()) == (FULL, 1)
    sketch.h_run(2, 1)
    assert sketch.h_posts() == 1


def test_an_accepted_send_whose_watermark_will_not_apply_backs_off(sketch):
    sketch.h_reset(100, 0, 0, 1, 0)
    sketch.h_run(1000, 10)                                 # 10 s of loop passes
    # Posts at 0, 1, 3 and 7 s: the 1/2/4/8 s backoff. Before the fix: 1000 posts.
    assert (sketch.h_posts(), sketch.h_failures(), sketch.h_backlog()) == (4, 4, 100)


def test_an_accepted_send_whose_watermark_applies_drains_without_waiting(sketch):
    sketch.h_reset(80, 2, 0, 1, 1)
    sketch.h_run(100, 10)
    assert (sketch.h_posts(), sketch.h_failures(), sketch.h_backlog()) == (10, 0, 0)
