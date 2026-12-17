"""The scene-row queue, compiled from the sketch: scene_emit() runs inside audio_pump(), so it may
only queue; loop() hands the queue to a card job (sd_run) that writes it off the audio path.

Measured 2026-12-16 on nyquist (a369fee): 1-2 dropped seconds in every 30 s health interval,
~3,300 samples per interval, with pushes already off the audio path; kasami, same build, no card:
1 dropped second in 1,432 s. The scene reopen after each health tick ran inside the pump.

The two sections between "scene rows, off the audio path" / "end scene rows" and "scene rows,
the card side" / "end scene rows, the card side" are the sketch's own text. scene_write_row() (the
card write) and sd_run() (the worker hand-off) are recording stand-ins.
"""
import ctypes
import shutil
import subprocess

import pytest

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CODE = (ROOT / "firmware" / "hear_node" / "hear_node.ino").read_text(encoding="utf-8")
RULE = "// ---------------------------------------------------------------- "


def _section(start, end):
    i = CODE.index(RULE + start + "\n")
    j = CODE.index(RULE + end + "\n", i)
    return CODE[i:j]


HARNESS = r"""
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#define MALLOC_CAP_SPIRAM (1u << 10)
#define MALLOC_CAP_8BIT   (1u << 2)
static int sim_psram_ok = 1, sim_allocs = 0;
static void *heap_caps_malloc(size_t n, unsigned) { sim_allocs++; return sim_psram_ok ? malloc(n) : NULL; }

// ---- the card write, recorded: utc, bytes, and whether a card job was out when it happened ----
struct Row { int64_t utc; std::string line; int busy; };
static std::vector<Row> written;
static volatile bool sd_job_busy_seen = false;
static void scene_write_row(int64_t utc, const char *line, int m);

%(queue)s

static void scene_write_row(int64_t utc, const char *line, int m) {
  written.push_back(Row{utc, std::string(line, (size_t)m), sd_job_busy ? 1 : 0});
}

// ---- sd_run, recorded: marks the job out, and lets the test queue rows "from the pump" while it is
enum { SDJ_SCENE = 0 };
static int sim_jobs = 0, sim_during = 0, sim_during_len = 0;
static int64_t sim_during_utc = 0;
static void sim_queue(int64_t utc, int len);
static bool sd_run(uint8_t kind, bool (*fn)(void *), void *arg) {
  sim_jobs++;
  sd_job_busy = true;
  for (int i = 0; i < sim_during; i++) sim_queue(sim_during_utc + i, sim_during_len);
  bool ok = fn(arg);
  sd_job_busy = false;
  return ok && kind == SDJ_SCENE;
}

%(pump)s

static void sim_queue(int64_t utc, int len) {
  std::string s(len, 'a' + (int)(utc %% 26));
  scene_queue_row(utc, s.data(), len);
}

extern "C" {
void sim_set_psram(int ok) { sim_psram_ok = ok; }
void sim_row(long long utc, int len) { sim_queue(utc, len); }
void sim_during_job(int n, long long utc, int len) { sim_during = n; sim_during_utc = utc; sim_during_len = len; }
void sim_pump(void) { scene_q_pump(); }
int sim_written(void) { return (int)written.size(); }
long long sim_written_utc(int i) { return (long long)written[i].utc; }
int sim_written_len(int i) { return (int)written[i].line.size(); }
int sim_written_char(int i) { return written[i].line[0]; }
int sim_written_busy(int i) { return written[i].busy; }
int sim_jobs_run(void) { return sim_jobs; }
int sim_alloc_calls(void) { return sim_allocs; }
unsigned sim_q(int which) {
  const uint32_t v[] = {scene_q_rows_now, scene_q_rows_max, scene_q_direct, scene_q_drop,
                        scene_q_len[0], scene_q_len[1], scene_q_fill};
  return v[which];
}
unsigned sim_cap(void) { return SCENE_Q_B; }
}
"""


@pytest.fixture()
def q(tmp_path):
    cxx = shutil.which("c++") or shutil.which("g++")
    if cxx is None:
        pytest.skip("no C++ compiler on PATH: the scene queue was NOT executed by this run")
    src = tmp_path / "q.cpp"
    src.write_text(HARNESS % {
        "queue": _section("scene rows, off the audio path", "end scene rows"),
        "pump": _section("scene rows, the card side", "end scene rows, the card side"),
    }, encoding="utf-8")
    so = tmp_path / "q.so"
    r = subprocess.run([cxx, "-std=c++17", "-O1", "-fPIC", "-shared", "-w", str(src), "-o", str(so)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-4000:]
    return ctypes.CDLL(str(so))


def rows(lib):
    return [(lib.sim_written_utc(i), lib.sim_written_len(i), chr(lib.sim_written_char(i)),
             lib.sim_written_busy(i)) for i in range(lib.sim_written())]


ROW = 352 + 20          # a scene row is at most MELS_BANDS * SCENE_SLICES * 2 + 192 B; 372 here


def _fits(lib, length=ROW):
    return lib.sim_cap() // (10 + length)


class TestTheProducerOnlyQueues:
    def test_queued_rows_reach_the_card_only_through_one_card_job_in_order(self, q):
        for utc in (100, 101, 102):
            q.sim_row(utc, ROW)
        assert q.sim_written() == 0
        q.sim_pump()
        assert rows(q) == [(100, ROW, "w", 1), (101, ROW, "x", 1), (102, ROW, "y", 1)]
        assert q.sim_jobs_run() == 1

    def test_twin_without_psram_each_row_is_written_at_once_as_before(self, q):
        q.sim_set_psram(0)
        q.sim_row(100, ROW)
        assert rows(q) == [(100, ROW, "w", 0)]
        q.sim_row(101, ROW)
        q.sim_pump()
        assert (q.sim_written(), q.sim_jobs_run(), q.sim_alloc_calls()) == (2, 0, 2)

    def test_an_empty_queue_runs_no_job(self, q):
        q.sim_row(100, ROW)
        q.sim_pump()
        q.sim_pump()
        assert q.sim_jobs_run() == 1

    def test_rows_queued_while_the_job_writes_go_to_the_other_buffer_and_follow_in_order(self, q):
        q.sim_row(100, ROW)
        q.sim_row(101, ROW)
        q.sim_during_job(2, 102, ROW)
        q.sim_pump()
        assert [r[0] for r in rows(q)] == [100, 101]
        assert (q.sim_q(4), q.sim_q(5), q.sim_q(6)) == (0, 2 * (10 + ROW), 1)
        q.sim_during_job(0, 0, 0)
        q.sim_pump()
        assert [r[0] for r in rows(q)] == [100, 101, 102, 103]


class TestAFullBuffer:
    def test_with_no_card_job_out_it_is_written_in_place_in_order_then_the_row_queues(self, q):
        n = _fits(q)
        for utc in range(n):
            q.sim_row(utc, ROW)
        assert q.sim_written() == 0
        q.sim_row(n, ROW)
        assert [r[0] for r in rows(q)] == list(range(n))
        assert all(r[3] == 0 for r in rows(q))
        assert (q.sim_q(2), q.sim_q(3), q.sim_q(0)) == (1, 0, 1)
        q.sim_pump()
        assert rows(q)[-1][:2] == (n, ROW) and q.sim_written() == n + 1

    def test_while_a_card_job_is_out_the_row_is_dropped_and_counted_not_written(self, q):
        n = _fits(q)
        q.sim_row(0, ROW)
        q.sim_during_job(n + 1, 1000, ROW)    # the job's own buffer is not the one filling
        q.sim_pump()
        assert [r[0] for r in rows(q)] == [0]
        assert (q.sim_q(2), q.sim_q(3)) == (0, 1)
        q.sim_during_job(0, 0, 0)
        q.sim_pump()
        assert [r[0] for r in rows(q)] == [0] + list(range(1000, 1000 + n))

    def test_twin_one_row_short_of_full_nothing_is_dropped(self, q):
        n = _fits(q)
        q.sim_row(0, ROW)
        q.sim_during_job(n, 1000, ROW)
        q.sim_pump()
        q.sim_during_job(0, 0, 0)
        q.sim_pump()
        assert (q.sim_q(3), q.sim_written()) == (0, 1 + n)

    def test_the_most_rows_ever_waiting_is_kept(self, q):
        for utc in range(5):
            q.sim_row(utc, ROW)
        q.sim_pump()
        q.sim_row(9, ROW)
        assert (q.sim_q(0), q.sim_q(1)) == (1, 5)
