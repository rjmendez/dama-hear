"""The push transport task, compiled from the sketch and run against a virtual clock.

Measured 2026-12-16 on every node: each 10 s heartbeat push cost 0.25-0.5 s of audio (4-6 %),
because push_post_json() / spool_post_batch() / clip_push_http() ran DNS + TCP + the TLS handshake
+ the write as blocking calls in loop(), and the I2S DMA holds 30 ms.

The block between "push transport, off the audio path" and "end push transport" in hear_node.ino,
and the three wrappers that route every exchange through net_run(), are the sketch's own text.
FreeRTOS is a real second thread here; the clock is virtual and advances only in loop()'s
delay(1), in lockstep with the transport thread, so every timing below is exact.
"""
import ctypes
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FW = ROOT / "firmware" / "hear_node"
INO = FW / "hear_node.ino"
CODE = INO.read_text(encoding="utf-8")


def _block_from(src, start):
    i = src.index("{", start)
    depth = 0
    for k in range(i, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[start:k + 1]
    return src[start:]   # unbalanced: the harness then fails to compile, naming the line


def _transport():
    i = CODE.index("// ---------------------------------------------------------------- push transport, off the audio path")
    j = CODE.index("// ---------------------------------------------------------------- end push transport")
    return CODE[i:j]


def _wrapper(sig):
    return _block_from(CODE, CODE.index(sig))


WRAPPERS = "\n\n".join(_wrapper(s) for s in (
    "static bool push_post_json(const char *path",
    "static bool spool_post_batch(const char *body",
    "static bool clip_push_http(const char *method",
))
JOB_MAX_MS = int(re.search(r"#define HEAR_NET_JOB_MAX_MS\s+(\d+)u", CODE).group(1))

HARNESS = r"""
#include <condition_variable>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <thread>

// ---- virtual clock, advanced only by loop()'s delay(), in lockstep with the transport thread --
// Never destroyed: the transport thread is still parked on cv when the process exits, and
// destroying a condition variable with a waiter blocks exit.
static std::mutex &mu = *new std::mutex;
static std::condition_variable &cv = *new std::condition_variable;
static uint64_t sim_ms = 1000;
static uint64_t job_wake = UINT64_MAX;
static bool job_busy = false;            // the transport thread is running, not waiting on time
static thread_local void *tl_self = nullptr;
static uint32_t millis(void) { std::lock_guard<std::mutex> l(mu); return (uint32_t)sim_ms; }
static void delay(uint32_t ms) {         // loop() only
  for (uint32_t i = 0; i < ms; i++) {
    std::unique_lock<std::mutex> l(mu);
    cv.wait(l, [] { return !job_busy; });
    sim_ms++;
    if (sim_ms >= job_wake) { job_wake = UINT64_MAX; job_busy = true; cv.notify_all(); }
    // lockstep: the transport runs until it blocks again or finishes before time moves on
    cv.wait(l, [] { return !job_busy; });
  }
}
// The exchange's own blocking time (connect, write, reply). On loop() itself (the inline
// fallback) nothing else runs, so the time simply passes.
static void sim_block(uint32_t ms) {
  std::unique_lock<std::mutex> l(mu);
  if (!tl_self) { sim_ms += ms; return; }
  uint64_t until = sim_ms + ms;
  job_wake = until; job_busy = false; cv.notify_all();
  cv.wait(l, [until] { return sim_ms >= until && job_busy; });
}

// ---- FreeRTOS, as much of it as net_run() uses -------------------------------------------------
typedef void *TaskHandle_t;
struct Sem { bool v = false; };
typedef Sem *SemaphoreHandle_t;
#define pdTRUE 1
#define pdPASS 1
#define portMAX_DELAY 0xffffffffu
static int sim_fail_create = 0, sim_task_core = -1;
static unsigned sim_task_stack = 0;
static int sim_tasks_created = 0;
static TaskHandle_t sim_task_handle = nullptr;
static Sem *sim_go_sem = nullptr;
// net_start() creates net_go first, then net_done.
static SemaphoreHandle_t xSemaphoreCreateBinary(void) {
  Sem *s = new Sem(); if (!sim_go_sem) sim_go_sem = s; return s;
}
static int xSemaphoreGive(SemaphoreHandle_t s) {
  std::lock_guard<std::mutex> l(mu);
  s->v = true;
  if (s == sim_go_sem) job_busy = true;            // the job starts running now
  else if (tl_self) job_busy = false;              // the job is done
  cv.notify_all();
  return pdTRUE;
}
static int xSemaphoreTake(SemaphoreHandle_t s, uint32_t to) {
  std::unique_lock<std::mutex> l(mu);
  if (to == 0) { if (!s->v) return 0; s->v = false; return pdTRUE; }
  cv.wait(l, [s] { return s->v; });
  s->v = false;
  return pdTRUE;
}
// Only the caps variant exists here: a build that falls back to an internal-RAM stack
// (xTaskCreatePinnedToCore) does not compile against this harness.
#define MALLOC_CAP_SPIRAM (1u << 10)
#define MALLOC_CAP_8BIT   (1u << 2)
static unsigned sim_task_caps = 0, sim_create_calls = 0;
static int sim_psram = 1;
static bool psramFound(void) { return sim_psram != 0; }
static int xTaskCreatePinnedToCoreWithCaps(void (*fn)(void *), const char *, unsigned stack,
                                           void *arg, unsigned, TaskHandle_t *out, int core,
                                           unsigned caps) {
  sim_create_calls++;
  if (sim_fail_create) return 0;
  sim_tasks_created++; sim_task_stack = stack; sim_task_core = core; sim_task_caps = caps;
  sim_task_handle = (void *)&sim_task_handle;
  *out = sim_task_handle;
  std::thread([fn, arg] { tl_self = sim_task_handle; fn(arg); }).detach();
  return pdPASS;
}
static TaskHandle_t xTaskGetCurrentTaskHandle(void) { return tl_self; }
static unsigned uxTaskGetStackHighWaterMark(TaskHandle_t) { return 4321; }

// ---- loop()'s side: audio pump, watchdog, drop accounting --------------------------------------
static bool i2s_up = true;
static uint32_t drop_samples = 0;
static uint64_t sim_last_pump = 0, sim_max_pump_gap = 0, sim_last_feed = 0;
static int sim_pumps_off_loop = 0;
static uint64_t sim_inject_at = 0; static uint32_t sim_inject_n = 0;   // audio lost to other causes
static uint64_t stream_start(void) { return 0; }
static void stream_pump(uint64_t *) {
  if (tl_self) { sim_pumps_off_loop++; return; }
  uint64_t now = millis(), gap = now - sim_last_pump;
  if (gap > sim_max_pump_gap) sim_max_pump_gap = gap;
  if (gap > 30) drop_samples += (uint32_t)(gap - 30) * 48;   // the DMA holds 30 ms at 48 kHz
  if (sim_inject_at && now >= sim_inject_at) { drop_samples += sim_inject_n; sim_inject_at = 0; }
  sim_last_pump = now;
}
static void boot_wdt_service(void) { if (!tl_self) sim_last_feed = millis(); }
static void logf(const char *, ...) {}
// Internal heap as the exchange would draw it down: sim_heap_base, minus sim_heap_dip while the
// transport is between its connect and write marks (the TLS session being set up).
#define MALLOC_CAP_INTERNAL (1u << 11)
static uint32_t sim_heap_base = 60000, sim_heap_dip = 0;
static volatile int sim_in_tls = 0;
static size_t heap_caps_get_free_size(unsigned) { return sim_heap_base - (sim_in_tls ? sim_heap_dip : 0); }

// Defined with the scene queue in the sketch (scene_queue_row reads it inside audio_pump()).
static volatile bool sd_job_busy = false;

%(transport)s

// ---- card jobs, scripted: a card operation that blocks for s_card ms ---------------------------
static uint32_t s_card = 0; static int s_card_ok = 1;
static int s_card_on_task = -1, s_card_saw_busy = -1;
static bool sim_card_job(void *arg) {
  s_card_on_task = net_on_task() ? 1 : 0;
  s_card_saw_busy = sd_job_busy ? 1 : 0;
  sim_block(*(uint32_t *)arg);
  return s_card_ok != 0;
}

// ---- the exchanges, scripted: they block for the phase times and report the code ------------
static uint32_t s_connect = 0, s_write = 0, s_reply = 0; static int s_code = 202, s_connect_fail = 0;
static int s_ran_on_task = -1;
static bool sim_exchange(int *code_out) {
  s_ran_on_task = net_on_task() ? 1 : 0;
  sim_in_tls = 1;
  sim_block(s_connect);
  if (s_connect_fail) { sim_in_tls = 0; if (code_out) *code_out = -4; return false; }
  net_mark(0);
  sim_block(s_write);
  net_mark(1);
  sim_in_tls = 0;
  sim_block(s_reply);
  if (code_out) *code_out = s_code;
  return s_code >= 200 && s_code < 300;
}
static bool push_post_json_now(const char *, const char *, size_t, int *c) { return sim_exchange(c); }
static bool spool_post_batch_now(const char *, size_t, const char *, int *c, size_t *) { return sim_exchange(c); }
static bool clip_push_http_now(const char *, const char *, const char *, const char *, const char *,
                               const uint8_t *, size_t, int *c) { return sim_exchange(c); }
#define HEAR_SPOOL 1

%(wrappers)s

extern "C" {
void sim_script(unsigned c, unsigned w, unsigned r, int code, int cfail) {
  s_connect = c; s_write = w; s_reply = r; s_code = code; s_connect_fail = cfail;
}
void sim_fail_task_create(int f) { sim_fail_create = f; }
void sim_set_psram(int p) { sim_psram = p; }
void sim_heap(unsigned base, unsigned dip) { sim_heap_base = base; sim_heap_dip = dip; }
unsigned sim_caps(void) { return sim_task_caps; }
unsigned sim_create_attempts(void) { return sim_create_calls; }
void sim_inject_drop(unsigned after_ms, unsigned n) { sim_inject_at = millis() + after_ms; sim_inject_n = n; }
void sim_clear_drops(void) { drop_samples = 0; }
// One push of the given kind from loop(): 0 heartbeat, 1 spool batch, 2 clip request.
int sim_push(int kind, int *code) {
  { std::lock_guard<std::mutex> l(mu); sim_last_pump = sim_ms; sim_max_pump_gap = 0; }
  int ok;
  if (kind == 0) ok = push_post_json("/hb", "{}", 2, code);
  else if (kind == 1) { size_t r = 0; ok = spool_post_batch("{}", 2, "k", code, &r); }
  else ok = clip_push_http("PUT", "/c", "x", NULL, NULL, (const uint8_t *)"ab", 2, code);
  uint64_t due = 0; stream_pump(&due);    // loop()'s next pass
  return ok;
}
unsigned sim_max_gap(void) { return (unsigned)sim_max_pump_gap; }
unsigned sim_drops(void) { return drop_samples; }
unsigned sim_now(void) { return millis(); }
unsigned sim_feed_at(void) { return (unsigned)sim_last_feed; }
int sim_ran_on_task(void) { return s_ran_on_task; }
int sim_pumps_off(void) { return sim_pumps_off_loop; }
int sim_created(void) { return sim_tasks_created; }
unsigned sim_stack(void) { return sim_task_stack; }
int sim_core(void) { return sim_task_core; }
unsigned sim_stat(int kind, int field) {
  const NetStat &s = net_stat[kind];
  const uint32_t v[] = {s.n, s.fail, s.connect_ms, s.write_ms, s.reply_ms, s.connect_max,
                        s.write_max, s.reply_max, s.park_max, s.drop_samples, s.heap_min};
  return v[field];
}
void sim_stats_max(void) {
  for (int k = 0; k < NET_KINDS; k++) memset(&net_stat[k], 0xff, sizeof net_stat[k]);
  net_inline_jobs = net_wedged = 0xffffffffu;
}
void sim_status(char *out, size_t cap) { net_status_json(out, cap); }
unsigned sim_wedged(void) { return net_wedged; }
// One card job of the given kind from loop(), blocking ms on the card.
int sim_card(int kind, unsigned ms, int ok) {
  { std::lock_guard<std::mutex> l(mu); sim_last_pump = sim_ms; sim_max_pump_gap = 0; }
  s_card = ms; s_card_ok = ok;
  int r = sd_run((uint8_t)kind, sim_card_job, &s_card);
  uint64_t due = 0; stream_pump(&due);
  return r;
}
int sim_card_on_task(void) { return s_card_on_task; }
int sim_card_saw_busy(void) { return s_card_saw_busy; }
int sim_busy_now(void) { return sd_job_busy ? 1 : 0; }
unsigned sim_sd_stat(int kind, int field) {
  const SdJobStat &s = sd_job_stat[kind];
  const uint32_t v[] = {s.n, s.fail, s.ms, s.max_ms, s.drop_samples};
  return v[field];
}
unsigned sim_sd_inline(void) { return sd_inline_jobs; }
void sim_sd_stats_max(void) {
  for (int k = 0; k < SDJ_KINDS; k++) memset(&sd_job_stat[k], 0xff, sizeof sd_job_stat[k]);
  sd_inline_jobs = 0xffffffffu;
}
void sim_sd_status(char *out, size_t cap, unsigned a, unsigned b, unsigned c, unsigned d) {
  sd_status_json(out, cap, a, b, c, d);
}
unsigned sim_inline(void) { return net_inline_jobs; }
}
"""

FIELDS = ("n", "fail", "connect_ms", "write_ms", "reply_ms", "connect_max", "write_max",
          "reply_max", "park_max", "drop_samples", "heap_min")


def _build(tmp_path, tag):
    cxx = shutil.which("c++") or shutil.which("g++")
    if cxx is None:
        pytest.skip("no C++ compiler on PATH: the push transport was NOT executed by this run")
    src = tmp_path / ("t_%s.cpp" % tag)
    src.write_text(HARNESS % {"transport": _transport(), "wrappers": WRAPPERS}, encoding="utf-8")
    so = tmp_path / ("t_%s.so" % tag)
    r = subprocess.run([cxx, "-std=c++17", "-O1", "-fPIC", "-shared", "-pthread", "-w",
                        str(src), "-o", str(so)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-4000:]
    lib = ctypes.CDLL(str(so))
    lib.sim_push.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    lib.sim_status.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    lib.sim_sd_status.argtypes = [ctypes.c_char_p, ctypes.c_size_t] + [ctypes.c_uint] * 4
    return lib


@pytest.fixture()
def net(tmp_path):
    return _build(tmp_path, "task")


@pytest.fixture()
def inline(tmp_path):
    lib = _build(tmp_path, "inline")
    lib.sim_fail_task_create(1)
    return lib


def push(lib, kind):
    code = ctypes.c_int()
    ok = lib.sim_push(kind, ctypes.byref(code))
    return ok, code.value


def stats(lib, kind):
    return {f: lib.sim_stat(kind, i) for i, f in enumerate(FIELDS)}


# A heartbeat as measured: ~120 ms connect + handshake, 30 ms write, 250 ms to the reply.
class TestEveryPushRunsOffTheAudioPath:
    @pytest.mark.parametrize("kind", [0, 1, 2])
    def test_the_microphone_is_drained_every_millisecond_of_a_400_ms_exchange(self, net, kind):
        net.sim_script(120, 30, 250, 202, 0)
        t0 = net.sim_now()
        assert push(net, kind) == (1, 202)
        assert (net.sim_now() - t0, net.sim_max_gap(), net.sim_drops()) == (400, 1, 0)
        assert net.sim_ran_on_task() == 1

    @pytest.mark.parametrize("kind", [0, 1, 2])
    def test_twin_inline_the_same_exchange_drops_the_audio_it_blocks(self, inline, kind):
        # The fallback when the task cannot be created is the old behaviour: what it costs.
        inline.sim_clear_drops()
        inline.sim_script(120, 30, 250, 202, 0)
        assert push(inline, kind) == (1, 202)
        assert (inline.sim_max_gap(), inline.sim_drops(), inline.sim_ran_on_task()) == (
            400, (400 - 30) * 48, 0)
        assert inline.sim_inline() == 1

    def test_the_task_is_created_once_on_core_0_with_its_stack_in_psram(self, net):
        # heap_min on the fleet is 3-9 KiB: the 12 KiB stack must not come from internal RAM.
        net.sim_script(1, 1, 1, 202, 0)
        for kind in (0, 1, 2, 0):
            push(net, kind)
        assert (net.sim_created(), net.sim_core(), net.sim_stack()) == (1, 0, 12288)
        assert net.sim_caps() == (1 << 10) | (1 << 2)          # MALLOC_CAP_SPIRAM | 8BIT

    def test_without_psram_no_task_is_made_and_exchanges_run_inline(self, tmp_path):
        lib = _build(tmp_path, "nopsram")
        lib.sim_set_psram(0)
        lib.sim_script(120, 30, 250, 202, 0)
        assert push(lib, 0) == (1, 202)
        assert (lib.sim_created(), lib.sim_create_attempts(), lib.sim_inline(),
                lib.sim_ran_on_task()) == (0, 0, 1, 0)

    def test_a_failed_psram_task_is_tried_once_then_every_push_runs_inline(self, inline):
        inline.sim_script(1, 1, 1, 202, 0)
        for kind in (0, 1, 2):
            assert push(inline, kind) == (1, 202)
        assert (inline.sim_create_attempts(), inline.sim_inline()) == (1, 3)

    def test_the_transport_thread_never_pumps_audio_itself(self, net):
        net.sim_script(120, 30, 250, 202, 0)
        push(net, 0)
        assert net.sim_pumps_off() == 0

    def test_the_result_and_code_come_back_from_the_task(self, net):
        net.sim_script(120, 30, 250, 503, 0)
        assert push(net, 1) == (0, 503)


class TestPhaseTimings:
    def test_each_phase_is_timed(self, net):
        net.sim_script(120, 30, 250, 202, 0)
        push(net, 0)
        assert stats(net, 0) == {"n": 1, "fail": 0, "connect_ms": 120, "write_ms": 30,
                                 "reply_ms": 250, "connect_max": 120, "write_max": 30,
                                 "reply_max": 250, "park_max": 400, "drop_samples": 0,
                                 "heap_min": 60000}

    def test_audio_lost_while_an_exchange_runs_is_charged_to_that_push_kind(self, net):
        net.sim_script(120, 30, 250, 202, 0)
        net.sim_inject_drop(200, 960)
        push(net, 1)
        assert (stats(net, 1)["drop_samples"], stats(net, 0)["drop_samples"]) == (960, 0)

    def test_twin_audio_lost_outside_an_exchange_is_not(self, net):
        net.sim_script(120, 30, 250, 202, 0)
        net.sim_inject_drop(450, 960)
        push(net, 1)
        assert stats(net, 1)["drop_samples"] == 0

    def test_the_internal_heap_low_during_the_tls_session_is_recorded_per_kind(self, net):
        net.sim_heap(60000, 51000)
        net.sim_script(120, 30, 250, 202, 0)
        push(net, 1)
        net.sim_heap(60000, 40000)
        push(net, 1)
        net.sim_heap(60000, 0)
        push(net, 1)
        assert (stats(net, 1)["heap_min"], stats(net, 0)["heap_min"]) == (9000, 0)

    def test_twin_no_dip_records_the_baseline(self, net):
        net.sim_heap(60000, 0)
        net.sim_script(120, 30, 250, 202, 0)
        push(net, 2)
        assert stats(net, 2)["heap_min"] == 60000

    def test_a_failed_connect_is_all_connect_time(self, net):
        net.sim_script(3000, 0, 0, 202, 1)
        assert push(net, 2) == (0, -4)
        s = stats(net, 2)
        assert (s["n"], s["fail"], s["connect_ms"], s["write_ms"], s["reply_ms"]) == (1, 1, 3000, 0, 0)

    def test_maxima_keep_the_worst_and_kinds_are_separate(self, net):
        net.sim_script(500, 40, 100, 202, 0)
        push(net, 1)
        net.sim_script(100, 10, 300, 202, 0)
        push(net, 1)
        s = stats(net, 1)
        assert (s["n"], s["connect_ms"], s["connect_max"], s["reply_max"], s["park_max"]) == (
            2, 100, 500, 300, 640)
        assert stats(net, 0)["n"] == 0

    def test_status_reports_them(self, net):
        net.sim_script(120, 30, 250, 202, 0)
        push(net, 0)
        buf = ctypes.create_string_buffer(920)
        net.sim_status(buf, 920)
        doc = json.loads(buf.value)
        assert (doc["task"], doc["stack_free"], doc["inline"], doc["wedged"]) == (True, 4321, 0, 0)
        assert doc["hb"] == {"n": 1, "fail": 0, "connect_ms": 120, "write_ms": 30,
                             "reply_ms": 250, "connect_max": 120, "write_max": 30,
                             "reply_max": 250, "park_max": 400, "drop_samples": 0,
                             "heap_min": 60000}
        assert doc["spool"]["n"] == doc["clip"]["n"] == 0

    def test_the_widest_status_fits_the_920_bytes_status_json_gives_it(self, net):
        net.sim_script(1, 1, 1, 202, 0)
        push(net, 0)
        net.sim_stats_max()
        buf = ctypes.create_string_buffer(920)
        net.sim_status(buf, 920)
        doc = json.loads(buf.value)
        assert doc["clip"]["drop_samples"] == 4294967295

    def test_twin_a_buffer_too_small_says_null_not_half_an_object(self, net):
        net.sim_stats_max()
        buf = ctypes.create_string_buffer(400)
        net.sim_status(buf, 400)
        assert buf.value == b"null"


class TestAWedgedTransportStillReboots:
    def test_the_watchdog_feed_stops_after_the_job_limit(self, net):
        net.sim_script(JOB_MAX_MS + 10_000, 0, 0, 202, 1)
        t0 = net.sim_now()
        assert push(net, 0) == (0, -4)
        assert JOB_MAX_MS == 60_000
        assert (net.sim_feed_at() - t0, net.sim_wedged()) == (JOB_MAX_MS - 1, 1)

    def test_twin_a_long_but_finished_job_is_fed_throughout(self, net):
        net.sim_script(JOB_MAX_MS - 1000, 0, 0, 202, 1)
        t0 = net.sim_now()
        push(net, 0)
        assert (net.sim_now() - net.sim_feed_at(), net.sim_wedged()) == (1, 0)
        assert net.sim_now() - t0 == JOB_MAX_MS - 1000


SD_FIELDS = ("n", "fail", "ms", "max_ms", "drop_samples")


def sd_stats(lib, kind):
    return {f: lib.sim_sd_stat(kind, i) for i, f in enumerate(SD_FIELDS)}


# The card jobs measured on nyquist: the health tick and the scene reopen each blocked the
# microphone for ~130 ms beyond the 30 ms DMA. 200 ms here.
class TestCardJobsRunOffTheAudioPath:
    @pytest.mark.parametrize("kind", [0, 1, 2, 3])
    def test_the_microphone_is_drained_through_a_200_ms_card_job(self, net, kind):
        t0 = net.sim_now()
        assert net.sim_card(kind, 200, 1) == 1
        assert (net.sim_now() - t0, net.sim_max_gap(), net.sim_drops()) == (200, 1, 0)
        assert (net.sim_card_on_task(), net.sim_card_saw_busy(), net.sim_busy_now()) == (1, 1, 0)

    def test_twin_inline_the_same_card_job_drops_what_it_blocks(self, inline):
        inline.sim_clear_drops()
        assert inline.sim_card(1, 200, 1) == 1
        assert (inline.sim_max_gap(), inline.sim_drops(), inline.sim_card_on_task()) == (
            200, (200 - 30) * 48, 0)
        assert (inline.sim_sd_inline(), inline.sim_card_saw_busy(), inline.sim_busy_now()) == (1, 1, 0)

    def test_card_jobs_and_pushes_share_one_task(self, net):
        net.sim_script(1, 1, 1, 202, 0)
        push(net, 0)
        net.sim_card(0, 5, 1)
        net.sim_card(3, 5, 1)
        assert net.sim_created() == 1

    def test_per_kind_stats_are_exact(self, net):
        net.sim_card(2, 40, 1)
        net.sim_card(2, 90, 0)
        net.sim_card(2, 10, 1)
        assert sd_stats(net, 2) == {"n": 3, "fail": 1, "ms": 10, "max_ms": 90, "drop_samples": 0}
        assert sd_stats(net, 0) == {"n": 0, "fail": 0, "ms": 0, "max_ms": 0, "drop_samples": 0}

    def test_audio_lost_to_another_cause_during_a_card_job_is_charged_to_its_kind(self, net):
        net.sim_inject_drop(50, 777)
        net.sim_card(3, 200, 1)
        assert (sd_stats(net, 3)["drop_samples"], sd_stats(net, 1)["drop_samples"]) == (777, 0)

    def test_twin_no_loss_charges_nothing(self, net):
        net.sim_card(3, 200, 1)
        assert sd_stats(net, 3)["drop_samples"] == 0

    def test_status_json_is_exact(self, net):
        net.sim_card(0, 12, 1)
        buf = ctypes.create_string_buffer(704)
        net.sim_sd_status(buf, 704, 3, 7, 1, 2)
        assert json.loads(buf.value.decode()) == {
            "inline": 0,
            "scene": {"n": 1, "fail": 0, "ms": 12, "max_ms": 12, "drop_samples": 0},
            "tick": {"n": 0, "fail": 0, "ms": 0, "max_ms": 0, "drop_samples": 0},
            "health": {"n": 0, "fail": 0, "ms": 0, "max_ms": 0, "drop_samples": 0},
            "dets": {"n": 0, "fail": 0, "ms": 0, "max_ms": 0, "drop_samples": 0},
            "clip": {"n": 0, "fail": 0, "ms": 0, "max_ms": 0, "drop_samples": 0},
            "queue": {"rows": 3, "rows_max": 7, "direct": 1, "drop": 2}}

    def test_the_widest_status_fits_the_buffer_status_json_gives_it(self, net):
        cap = int(re.search(r"char sd_json\[(\d+)\];", CODE).group(1))     # status_json's own size
        net.sim_sd_stats_max()
        buf = ctypes.create_string_buffer(cap)
        net.sim_sd_status(buf, cap, 0xffffffff, 0xffffffff, 0xffffffff, 0xffffffff)
        doc = json.loads(buf.value.decode())
        assert (doc["queue"]["drop"], doc["dets"]["max_ms"], doc["clip"]["drop_samples"],
                doc["inline"]) == (4294967295, 4294967295, 4294967295, 4294967295)

    def test_twin_a_buffer_too_small_says_null_rather_than_cut_json(self, net):
        net.sim_sd_stats_max()
        buf = ctypes.create_string_buffer(400)
        net.sim_sd_status(buf, 400, 0xffffffff, 0xffffffff, 0xffffffff, 0xffffffff)
        assert buf.value == b"null"
