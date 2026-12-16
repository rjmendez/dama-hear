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
