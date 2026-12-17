"""The spool's accepted-batch path, compiled from the sketch and RUN against a simulated SD card
and a simulated 5 s task watchdog, because the defect is a timing property of real code paths.

Live evidence, nyquist (xiao-s3-pps, v0.1.10-3), 2026-12-16, the first hour box2's receiver
answered POST /v1/ingest/batches. The receiver stored exactly ONE batch per node boot, every one
with producer.batch_sequence 1; each was the next record range after the previous boot's (so the
receipt had been applied and the watermark written); and the next boot's boot_epoch_us came
4.76, 4.76, 5.01 and 5.16 s after the receiver stored the previous boot's batch, ~38 s per boot,
each boot ending in reset=task_wdt. With the endpoint answering 404 the same node ran 300+ POSTs a
boot without a reset (loop_max_boot_ms 1743). The one step after the watermark write was
spool_prune_acked_segments(), which re-read and re-parsed all 40 segments (2.6 MB) with nothing
feeding the watchdog.

The SD model is calibrated from that node: the same 2.6 MB scan at boot (spool_init, under the
same 5 s watchdog) finished, and the rescan after a POST did not finish in what the POST left, so
the scan costs between ~4.3 and 5.0 s; SD_US_PER_KB = 1800 puts it at 4.6 s.
"""
import ctypes
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FW = ROOT / "firmware" / "hear_node"
INO = FW / "hear_node.ino"

WDT_MS = 5000
SD_US_PER_KB = 1800         # see the module docstring
POST_MS = 500               # a TLS POST on nyquist: the 404 loop ran ~1.1 s per attempt
PAYLOAD = 574               # + 16 B header = 590 B, ~111 records per 64 KiB segment, as on nyquist
PER_SEG = 111


def _code():
    src = re.sub(r"/\*.*?\*/", "", INO.read_text(encoding="utf-8"), flags=re.S)
    return "\n".join(l.split("//")[0] for l in src.splitlines())


def _fn(src, sig):
    i = src.index(sig)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError("unbalanced block: " + sig)


def _block(src, start, end="#endif"):
    i = src.index(start)
    return src[i:src.index(end, i)]


def _define(src, name):
    m = re.search(r"#define\s+%s\s+(\S+)" % name, src)
    assert m, name
    return m.group(1)


CODE = _code()
FUNCS = [_fn(CODE, s) for s in (
    "static uint32_t spool_backoff_ms(", "static void spool_schedule_send(",
    "static bool spool_read_small_file(", "static bool spool_write_small_file(",
    "static bool spool_parse_segment_name(", "static void spool_sort_segments(",
    "static bool spool_rewrite_segment_prefix(", "static void spool_recount(",
    "static bool spool_scan_segments(",
    "static void spool_load_watermark(", "static bool spool_apply_watermark(",
    "static void spool_drop_acked(", "static bool spool_collect_batch(",
    "static bool spool_read_receipt(", "static bool spool_append_event(",
    "static void spool_pump(")]
# The real spool_post_batch, under another name: spool_pump() above is driven against a recording
# stand-in, and this one against a scripted socket.
REAL_POST = _fn(CODE, "static bool push_wait_response(") + "\n\n" + _fn(CODE, "static bool spool_post_batch_now(").replace(
    "static bool spool_post_batch_now(", "static bool real_spool_post_batch(", 1)
DEFINES = "".join("#define %s %s\n" % (n, _define(CODE, n)) for n in (
    "HEAR_PUSH_BODY_MAX", "HEAR_PUSH_READ_TIMEOUT_MS", "HEAR_PUSH_RESPONSE_WAIT_MS",
    "HEAR_PUSH_RETRY_BASE_MS", "HEAR_PUSH_HEARTBEAT_MAX_MS",
    "HEAR_PUSH_FAIL_LOG_MS"))
SPOOL_TYPES = _block(CODE, "#define HEAR_SPOOL_FLUSH_MS")
SPOOL_STATE = _block(CODE, "static bool spool_enabled = false;")
SKETCH_WDT_MS = int(re.search(r"loop_wdt_arm\((\d+)\);", CODE).group(1))

HARNESS = r"""
#include <map>
#include <string>
#include <vector>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include "spool_push.h"

// ---- virtual clock and task watchdog -------------------------------------------------------
static uint64_t sim_us, sim_last_feed_us, sim_max_gap_us;
static int sim_panic;
static void sim_charge_us(uint64_t us) {
  sim_us += us;
  uint64_t gap = sim_us - sim_last_feed_us;
  if (gap > sim_max_gap_us) sim_max_gap_us = gap;
  if (gap >= %(wdt)dULL * 1000ULL) sim_panic = 1;
}
static uint32_t millis(void) { return (uint32_t)(sim_us / 1000ULL); }
static void delay(uint32_t ms) { sim_charge_us((uint64_t)ms * 1000ULL); }
static void boot_wdt_service(void) { sim_last_feed_us = sim_us; }
// The audio pump as push_wait_response() sees it: each call drains the I2S DMA. The longest
// stretch without one is what the DMA has to hold.
static bool i2s_up = true;
// The exchange runs on the push transport task on the node (net_run); here it runs on the test's
// thread, which plays loop() unless sim_on_net_task says it is that task.
static bool sim_on_net_task = false;
static bool net_on_task(void) { return sim_on_net_task; }
static void net_mark(int) {}
static uint64_t sim_last_pump_us, sim_max_pump_gap_us;
static uint64_t stream_start(void) { return sim_us; }
static void stream_pump(uint64_t *due) {
  uint64_t gap = sim_us - sim_last_pump_us;
  if (gap > sim_max_pump_gap_us) sim_max_pump_gap_us = gap;
  sim_last_pump_us = sim_us; *due = sim_us;
}
#define random sim_random
#define logf sim_logf
static long sim_random(long n) { return n / 2; }
static void sim_logf(const char *, ...) {}

// ---- SD card: in memory, reads charged per byte --------------------------------------------
static std::map<std::string, std::vector<uint8_t> > sim_files;
static uint64_t sim_read_bytes;
static int sim_write_fails, sim_remove_fails;
static void sim_read_cost(size_t n) { sim_read_bytes += n; sim_charge_us((uint64_t)n * %(us_per_kb)dULL / 1024ULL); }
#define FILE_READ "r"
#define FILE_WRITE "w"
#define FILE_APPEND "a"
class File {
 public:
  std::string path; bool ok = false, dir = false; size_t pos = 0;
  std::map<std::string, std::vector<uint8_t> >::iterator it;
  File() {}
  File(const std::string &p, bool d) : path(p), ok(true), dir(d) { if (d) it = sim_files.begin(); }
  operator bool() const { return ok; }
  bool isDirectory() { return dir; }
  size_t size() { return sim_files[path].size(); }
  const char *name() { return strrchr(path.c_str(), '/') + 1; }
  size_t read(uint8_t *b, size_t n) {
    std::vector<uint8_t> &v = sim_files[path];
    size_t k = pos < v.size() ? (v.size() - pos < n ? v.size() - pos : n) : 0;
    memcpy(b, v.data() + pos, k); pos += k; sim_read_cost(k); return k;
  }
  size_t write(const uint8_t *b, size_t n) {
    if (sim_write_fails) return 0;
    std::vector<uint8_t> &v = sim_files[path]; v.insert(v.end(), b, b + n); return n;
  }
  void flush() {}
  void close() { ok = false; }
  File openNextFile() {
    for (; it != sim_files.end(); ++it)
      if (it->first.compare(0, path.size() + 1, path + "/") == 0) { File f(it->first, false); ++it; return f; }
    return File();
  }
};
class FakeSD {
 public:
  File open(const char *p, const char *mode = FILE_READ) {
    std::string s(p);
    if (s == "/spool") return File(s, true);
    if (!strcmp(mode, FILE_WRITE)) { sim_files[s].clear(); return File(s, false); }
    if (!strcmp(mode, FILE_APPEND)) { sim_files[s]; return File(s, false); }
    return sim_files.count(s) ? File(s, false) : File();
  }
  bool exists(const char *p) { return sim_files.count(p) != 0; }
  bool remove(const char *p) { if (sim_remove_fails) return false; return sim_files.erase(p) != 0; }
  bool rename(const char *a, const char *b) { sim_files[b] = sim_files[a]; sim_files.erase(a); return true; }
  bool mkdir(const char *) { return true; }
} SD;

// ---- the rest of the sketch the spool path touches ------------------------------------------
class Client {
 public:
  virtual int available() = 0;
  virtual int read(uint8_t *buf, size_t size) = 0;
  virtual uint8_t connected() = 0;
};
#define WL_CONNECTED 3
class String {
 public:
  std::string s;
  String() {}
  String(const std::string &x) : s(x) {}
  unsigned length() const { return (unsigned)s.size(); }
  bool startsWith(const char *p) const { return s.compare(0, strlen(p), p) == 0; }
  String substring(unsigned a, unsigned b) const { return String(s.substr(a, b - a)); }
  long toInt() const { return atol(s.c_str()); }
  bool operator==(const char *p) const { return s == p; }
  const char *c_str() const { return s.c_str(); }
};
// A plain-TCP client (HEAR_PUSH_TLS 0) serving a scripted response: bytes [0, split_at) at once,
// the rest at second_ms, the peer closing at close_ms. read() returns -1 with nothing buffered,
// like NetworkClientSecure::read(); readStringUntil() is Stream's, one timedRead() per byte.
static const uint8_t *sim_rsp; static size_t sim_rsp_len, sim_rsp_pos;
static uint32_t sim_rsp_split, sim_rsp_second_ms, sim_rsp_close_ms;
static std::string sim_request;
class WiFiClient : public Client {
  uint32_t to_ = 1000;
  size_t ready() { return millis() >= sim_rsp_second_ms ? sim_rsp_len : (sim_rsp_split < sim_rsp_len ? sim_rsp_split : sim_rsp_len); }
 public:
  void setNoDelay(bool) {}
  int connect(const char *, uint16_t, uint32_t) { return 1; }
  size_t write(const uint8_t *b, size_t n) { sim_request.append((const char *)b, n); return n; }
  void setTimeout(uint32_t ms) { to_ = ms; }
  int available() override { return (int)(ready() - sim_rsp_pos); }
  int read(uint8_t *b, size_t n) override {
    size_t k = ready() - sim_rsp_pos; if (k > n) k = n; if (!k) return -1;
    memcpy(b, sim_rsp + sim_rsp_pos, k); sim_rsp_pos += k; return (int)k;
  }
  uint8_t connected() override { return millis() < sim_rsp_close_ms; }
  String readStringUntil(char t) {
    std::string out;
    for (;;) {
      uint32_t start = millis(); uint8_t c; int n;
      while ((n = read(&c, 1)) < 0 && millis() - start < to_) delay(1);
      if (n < 0 || c == (uint8_t)t) break;
      out += (char)c;
    }
    return String(out);
  }
  void stop() {}
};
#define HEAR_PUSH_TLS 0
#define HEAR_PUSH_PORT 443u
#define HEAR_PUSH_CONNECT_TIMEOUT_MS 3000u
#define HEAR_PUSH_REQ_HEADER_MAX 1024u
static const char *push_host_runtime() { return "rx.example"; }
struct { int status() { return WL_CONNECTED; } } WiFi;
static bool sd_ok = true, sta_ok = true;
static char node_id[24] = "nyquist";
static char boot_id[17] = "0011223344556677";
static const char *push_token_runtime() { return "t"; }
static unsigned long push_uptime_s() { return (unsigned long)(sim_us / 1000000ULL); }
static bool push_now_utc(int64_t *) { return false; }
static int64_t clock_boot_epoch_us() { return 0; }
%(defines)s
%(types)s
%(state)s
struct HearPushEvent {};
static void push_fill_event(const struct HearPushEvent *, hear_push_event_t *ev) {
  ev->device_id = "nyquist"; ev->node_class = "xiao-s3-pps"; ev->fw_version = "f";
  ev->event_type = "clip_written"; ev->clock_state = "FAULT"; ev->boot_id = "0011223344556677";
  ev->clip_basename = "a.wav";
}
static bool sd_cache_prune(size_t, const char *) { return true; }
static bool sd_cache_above_target(size_t) { return true; }

// spool_post_batch is the network; it is replaced by a recording stand-in that does what the
// real one does to the watchdog and the clock (feed on entry, then one TLS round trip), and
// answers with a receipt acking the first sim_ack_through + 1 items of whatever batch it is sent.
static int sim_posts, sim_ack_through = 7, sim_post_ok = 1;
static uint32_t sim_first_seq_posted[4096];
static bool spool_post_batch(const char *body, size_t, const char *, int *code_out,
                             size_t *receipt_len_out) {
  boot_wdt_service();
  sim_charge_us(%(post_ms)dULL * 1000ULL);
  const char *b = strstr(body, "\"batch_id\":\"") + 12;
  std::string id(b, strchr(b, '"') - b);
  int items = 0;
  for (const char *p = body; (p = strstr(p, "{\"i\":")); ++p) items++;
  for (const char *p = body; (p = strstr(p, "\"telemetry_path\"")); ++p) items++;
  const char *first = strstr(body, "{\"i\":");
  sim_first_seq_posted[sim_posts++] = first ? (uint32_t)atoi(first + 5) : 0;
  std::string r = "{\"batch_schema_version\":1,\"batch_id\":\"" + id +
                  "\",\"ack_through_index\":" + std::to_string(sim_ack_through < items ? sim_ack_through : items - 1) +
                  ",\"retry_after_s\":null,\"results\":[";
  for (int i = 0; i < items; ++i)
    r += std::string(i ? "," : "") + "{\"index\":" + std::to_string(i) + ",\"status\":\"accepted\"}";
  r += "]}";
  memcpy(spool_receipt_buf, r.data(), r.size());
  *receipt_len_out = r.size();
  *code_out = sim_post_ok ? 202 : 503;
  return sim_post_ok != 0;
}

%(funcs)s

%(real_post)s

// ---- driver ----------------------------------------------------------------------------------
extern "C" {
void sim_reset(void) {
  sim_files.clear(); sim_us = sim_last_feed_us = sim_max_gap_us = 0; sim_panic = 0;
  sim_read_bytes = 0; sim_write_fails = sim_remove_fails = 0; sim_posts = 0;
  sim_ack_through = 7; sim_post_ok = 1;
}
// segs segments of per_seg records, seq 1.. in order, payload {"i":seq,"p":"xxx..."} of plen bytes.
int sim_fill(int segs, int per_seg, int plen) {
  uint32_t seq = 1;
  for (int s = 1; s <= segs; ++s) {
    char path[48]; snprintf(path, sizeof path, "/spool/seg-0001-%%04d.spl", s);
    std::vector<uint8_t> &v = sim_files[path];
    for (int r = 0; r < per_seg; ++r, ++seq) {
      std::string p = "{\"i\":" + std::to_string(seq) + ",\"p\":\"";
      p += std::string(plen - p.size() - 2, 'x') + "\"}";
      uint8_t rec[1024];
      int n = hear_spool_record_encode(seq, 0, (const uint8_t *)p.data(), (uint32_t)p.size(), rec, sizeof rec);
      if (n <= 0) return 0;
      v.insert(v.end(), rec, rec + n);
    }
    if (v.size() > HEAR_SPOOL_SEGMENT_MAX_BYTES) return 0;
  }
  return (int)(seq - 1);
}
// spool_init()'s work, as the sketch runs it right after loop_wdt_arm(): fed once, then the scan.
int sim_boot(void) {
  static uint8_t buf[HEAR_SPOOL_SEGMENT_MAX_BYTES];
  spool_scan_buf = buf;
  boot_wdt_service();
  spool_load_watermark();
  if (!spool_scan_segments(true)) return 0;
  spool_enabled = true;
  spool_failures = 0;
  spool_next_send_ms = 0;
  return 1;
}
// One loop() pass as far as the spool is concerned: loop() feeds at its top, the rest of the
// pass takes 5 ms, then spool_pump().
void sim_pass(void) { boot_wdt_service(); sim_charge_us(5000); spool_pump(); }
void sim_set(int ack_through, int post_ok, int write_fails, int remove_fails) {
  sim_ack_through = ack_through; sim_post_ok = post_ok;
  sim_write_fails = write_fails; sim_remove_fails = remove_fails;
}
void sim_advance_ms(uint32_t ms) { sim_us += (uint64_t)ms * 1000ULL; sim_last_feed_us = sim_us; }
int sim_panicked(void) { return sim_panic; }
uint32_t sim_max_gap_ms(void) { return (uint32_t)(sim_max_gap_us / 1000ULL); }
uint64_t sim_bytes_read(void) { return sim_read_bytes; }
int sim_post_count(void) { return sim_posts; }
uint32_t sim_posted_first(int i) { return sim_first_seq_posted[i]; }
uint32_t sim_backlog(void) { return spool_backlog_records; }
uint32_t sim_acked(void) { return spool_acked_seq; }
uint32_t sim_oldest(void) { return spool_oldest_seq; }
uint32_t sim_failures(void) { return spool_failures; }
uint32_t sim_segments(void) { return (uint32_t)spool_segment_count; }
int sim_file_count(void) { int n = 0; for (auto &kv : sim_files) n += kv.first.find("/spool/seg-") == 0; return n; }
// A watermark already on the card, as a previous boot's accepted batches left it.
int sim_set_watermark(uint32_t acked) {
  hear_spool_watermark_t wm = {};
  memcpy(wm.boot_id, "0011223344556677", 17); wm.gen = 1; wm.acked_seq = acked; wm.oldest_seq = acked + 1u;
  uint8_t b[HEAR_SPOOL_WATERMARK_BYTES];
  if (!hear_spool_watermark_encode(&wm, b, sizeof b)) return 0;
  sim_files["/spool/ack-a.state"].assign(b, b + sizeof b);
  return 1;
}
int sim_append(int n) { HearPushEvent ev; int ok = 0; for (int i = 0; i < n; ++i) ok += spool_append_event(&ev) ? 1 : 0; return ok; }
uint32_t sim_next_seq(void) { return spool_next_seq; }
// The running counter, set to whatever a drifted node held. Nothing in the sketch sets it this
// way; it stands in for the undercount nyquist showed (backlog=3 declared on a batch of 8).
void sim_force_backlog(uint32_t n) { spool_backlog_records = n; }
int sim_has_file(const char *p) { return sim_files.count(p) != 0; }
uint32_t sim_post_took_ms(void) { return millis(); }
uint32_t sim_post_max_pump_gap_us(void) { return (uint32_t)sim_max_pump_gap_us; }
void sim_set_i2s_up(int up) { i2s_up = up != 0; }
void sim_set_on_net_task(int on) { sim_on_net_task = on != 0; }
uint64_t sim_last_feed_ms(void) { return sim_last_feed_us / 1000ULL; }
uint32_t sim_post_max_gap_ms(void) { return (uint32_t)(sim_max_gap_us / 1000ULL); }
int sim_post_panicked(void) { return sim_panic; }
int sim_post(const uint8_t *rsp, size_t len, uint32_t split_at, uint32_t second_ms, uint32_t close_ms,
             int *code, size_t *receipt_len) {
  sim_rsp = rsp; sim_rsp_len = len; sim_rsp_pos = 0; sim_rsp_split = split_at;
  sim_rsp_second_ms = second_ms; sim_rsp_close_ms = close_ms; sim_request.clear();
  sim_us = sim_last_feed_us = 0; sim_panic = 0; sim_max_gap_us = 0;
  sim_last_pump_us = 0; sim_max_pump_gap_us = 0;
  int ok = real_spool_post_batch("{}", 2, "k", code, receipt_len) ? 1 : 0;
  // ...and the stretch from the last pump to the return counts too (no pump at all: all of it).
  if (i2s_up && sim_us - sim_last_pump_us > sim_max_pump_gap_us)
    sim_max_pump_gap_us = sim_us - sim_last_pump_us;
  return ok;
}
uint32_t sim_watermark_acked(void) {
  hear_spool_watermark_t wm;
  std::vector<uint8_t> &a = sim_files["/spool/ack-a.state"], &b = sim_files["/spool/ack-b.state"];
  if (!hear_spool_watermark_choose(a.data(), a.size(), b.data(), b.size(), &wm, 0)) return 0;
  return wm.acked_seq;
}

// ---- the receipt reader against a scripted TLS stream ----------------------------------------
class ScriptedClient : public Client {
 public:
  const uint8_t *data = 0; size_t len = 0, pos = 0;
  uint32_t split_at = 0, second_ms = 0, close_ms = 0;   // bytes [split_at, len) arrive at second_ms
  size_t ready() { return millis() >= second_ms ? len : (split_at < len ? split_at : len); }
  int available() override { return (int)(ready() - pos); }
  int read(uint8_t *b, size_t n) override {
    size_t k = ready() - pos; if (k > n) k = n; if (!k) return -1;
    memcpy(b, data + pos, k); pos += k; return (int)k;
  }
  uint8_t connected() override { return millis() < close_ms; }
};
int sim_receipt(const uint8_t *body, size_t len, long content_length, uint32_t split_at,
                uint32_t second_ms, uint32_t close_ms, size_t cap, size_t *got, uint32_t *took_ms) {
  static uint8_t out[8192];
  ScriptedClient c; c.data = body; c.len = len; c.split_at = split_at; c.second_ms = second_ms;
  c.close_ms = close_ms;
  sim_us = sim_last_feed_us = 0;
  int ok = spool_read_receipt(c, content_length, out, cap, got) ? 1 : 0;
  *took_ms = millis();
  return ok && memcmp(out, body, *got) == 0 ? ok : (ok ? -1 : 0);
}
}
"""


@pytest.fixture(scope="module")
def sim(tmp_path_factory):
    cxx = shutil.which("c++") or shutil.which("g++")
    if cxx is None:
        pytest.skip("no C++ compiler on PATH: the spool path could not be compiled")
    d = tmp_path_factory.mktemp("spool_drain_wdt")
    src = HARNESS % {"wdt": WDT_MS, "us_per_kb": SD_US_PER_KB, "post_ms": POST_MS,
                     "defines": DEFINES, "types": SPOOL_TYPES, "state": SPOOL_STATE,
                     "funcs": "\n\n".join(FUNCS), "real_post": REAL_POST}
    (d / "h.cpp").write_text(src, encoding="utf-8")
    so = d / "h.so"
    r = subprocess.run([cxx, "-std=c++17", "-O1", "-fPIC", "-shared", "-w", "-I", str(FW),
                        str(d / "h.cpp"), "-o", str(so)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-4000:]
    lib = ctypes.CDLL(str(so))
    lib.sim_bytes_read.restype = ctypes.c_uint64
    lib.sim_set_watermark.argtypes = [ctypes.c_uint32]
    lib.sim_has_file.argtypes = [ctypes.c_char_p]
    lib.sim_post.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32,
                             ctypes.c_uint32, ctypes.POINTER(ctypes.c_int),
                             ctypes.POINTER(ctypes.c_size_t)]
    for name in ("sim_post_max_pump_gap_us", "sim_post_took_ms", "sim_post_max_gap_ms", "sim_next_seq", "sim_max_gap_ms", "sim_backlog", "sim_acked", "sim_oldest", "sim_failures",
                 "sim_segments", "sim_watermark_acked", "sim_posted_first"):
        getattr(lib, name).restype = ctypes.c_uint32
    lib.sim_receipt.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_long, ctypes.c_uint32,
                                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_size_t,
                                ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_uint32)]
    return lib


def _boot(sim, segs, per_seg=PER_SEG, acked=None):
    sim.sim_reset()
    assert sim.sim_fill(segs, per_seg, PAYLOAD) == segs * per_seg
    if acked is not None:
        assert sim.sim_set_watermark(acked) == 1
    assert sim.sim_boot() == 1
    return segs * per_seg


def test_the_harness_watchdog_is_the_sketchs():
    assert SKETCH_WDT_MS == WDT_MS


def test_nyquists_spool_boots_inside_the_watchdog(sim):
    # 40 segments, as on nyquist: the boot scan fits, which is what the node showed.
    n = _boot(sim, 40)
    assert (sim.sim_panicked(), sim.sim_backlog(), sim.sim_segments()) == (0, n, 40)


def test_accepted_batches_drain_nyquists_spool_without_a_watchdog_reset(sim):
    # Before the fix: the first accepted batch re-read all 2.6 MB and the watchdog fired, the
    # nyquist pattern. Three passes = three accepted batches, each the next eight records.
    n = _boot(sim, 40)
    for _ in range(3):
        sim.sim_pass()
    assert sim.sim_panicked() == 0
    assert [sim.sim_posted_first(i) for i in range(sim.sim_post_count())] == [1, 9, 17]
    assert (sim.sim_backlog(), sim.sim_acked(), sim.sim_watermark_acked()) == (n - 24, 24, 24)
    assert (sim.sim_oldest(), sim.sim_segments(), sim.sim_failures()) == (25, 40, 0)


def test_an_accepted_batch_reads_one_segment_not_the_spool(sim):
    _boot(sim, 40)
    before = sim.sim_bytes_read()
    sim.sim_pass()
    # collect_batch reads segment 1 (111 x 590 B) and apply reads the absent ack slots (0 B).
    assert sim.sim_bytes_read() - before == PER_SEG * (PAYLOAD + 16)
    assert sim.sim_max_gap_ms() < WDT_MS


def test_a_partial_ack_takes_exactly_the_acked_records_off_the_backlog(sim):
    n = _boot(sim, 3)
    sim.sim_set(3, 1, 0, 0)            # ack_through_index 3: the first four of eight
    sim.sim_pass()
    sim.sim_set(7, 1, 0, 0)
    sim.sim_pass()
    assert [sim.sim_posted_first(i) for i in range(2)] == [1, 5]
    assert (sim.sim_backlog(), sim.sim_acked(), sim.sim_oldest()) == (n - 12, 12, 13)


def test_a_full_drain_removes_each_segment_once_it_is_fully_acked(sim):
    n = _boot(sim, 3, per_seg=10)      # 30 records: 4 batches of 8 and one of 6
    for _ in range(5):
        sim.sim_pass()
    assert sim.sim_panicked() == 0
    assert (sim.sim_backlog(), sim.sim_acked(), sim.sim_watermark_acked()) == (0, n, n)
    assert (sim.sim_segments(), sim.sim_file_count(), sim.sim_oldest()) == (0, 0, n + 1)


def test_segments_stay_until_every_record_in_them_is_acked(sim):
    _boot(sim, 3, per_seg=10)
    sim.sim_pass()                     # seqs 1-8: segment 1 (1-10) not yet empty
    assert (sim.sim_segments(), sim.sim_file_count()) == (3, 3)
    sim.sim_pass()                     # seqs 9-16: segment 1 empty, segment 2 (11-20) not
    assert (sim.sim_segments(), sim.sim_file_count()) == (2, 2)


def test_a_segment_whose_remove_fails_stays_listed_and_adds_no_backlog(sim):
    _boot(sim, 3, per_seg=10)
    sim.sim_set(7, 1, 0, 1)            # removes fail
    sim.sim_pass()
    sim.sim_pass()
    assert (sim.sim_segments(), sim.sim_file_count(), sim.sim_backlog()) == (3, 3, 14)
    sim.sim_set(7, 1, 0, 0)            # positive twin: the next accepted batch (17-24) removes
    sim.sim_pass()                     # segment 1, and segment 2 (11-20) with it
    assert (sim.sim_segments(), sim.sim_file_count(), sim.sim_backlog()) == (1, 1, 6)


def test_no_record_leaves_the_backlog_unless_the_watermark_write_lands(sim):
    n = _boot(sim, 3, per_seg=10)
    sim.sim_set(7, 1, 1, 0)            # the receipt is fine, the ack-slot write fails
    sim.sim_pass()
    assert (sim.sim_backlog(), sim.sim_acked(), sim.sim_watermark_acked()) == (n, 0, 0)
    assert (sim.sim_failures(), sim.sim_segments()) == (1, 3)


def test_the_watermark_write_landing_is_what_moves_the_backlog(sim):
    n = _boot(sim, 3, per_seg=10)      # positive twin of the test above
    sim.sim_pass()
    assert (sim.sim_backlog(), sim.sim_acked(), sim.sim_watermark_acked()) == (n - 8, 8, 8)
    assert sim.sim_failures() == 0


def test_a_full_spool_boot_scan_feeds_the_watchdog_per_segment(sim):
    # HEAR_SPOOL_MAX_SEGMENTS (48) x 64 KiB is ~5.5 s of card at nyquist's rate: unfed, a node
    # whose spool reached the cap would reset in spool_init() on every boot.
    n = _boot(sim, 48)
    assert (sim.sim_panicked(), sim.sim_backlog()) == (0, n)
    assert sim.sim_max_gap_ms() < WDT_MS


def _receipt(sim, body, content_length, split_at, second_ms, close_ms, cap=4096):
    got, took = ctypes.c_size_t(), ctypes.c_uint32()
    ok = sim.sim_receipt(body, len(body), content_length, split_at, second_ms, close_ms, cap,
                         ctypes.byref(got), ctypes.byref(took))
    return ok, got.value, took.value


BODY = b'{"batch_id":"nyquist-0011223344556677-1","ack_through_index":7}' * 6


def test_a_receipt_split_across_tls_records_is_read_whole(sim):
    # Headers' record carried 100 body bytes; the rest arrives 300 ms later. readBytes() on
    # arduino-esp32 3.3.11 returned the 100 and the receipt failed to parse.
    assert _receipt(sim, BODY, len(BODY), 100, 300, 10_000) == (1, len(BODY), 300)


def test_a_receipt_in_one_record_is_read_whole_at_once(sim):
    assert _receipt(sim, BODY, len(BODY), len(BODY), 0, 10_000) == (1, len(BODY), 0)


def test_a_receipt_cut_short_by_the_server_is_not_whole(sim):
    # 100 of the promised bytes, then the connection closes at 50 ms.
    assert _receipt(sim, BODY, len(BODY), 100, 60_000, 50) == (0, 100, 50)


def test_a_stalled_receipt_gives_up_after_the_read_timeout(sim):
    assert _receipt(sim, BODY, len(BODY), 100, 60_000, 60_000) == (0, 100, 2000)


def test_a_receipt_longer_than_the_buffer_is_refused_unread(sim):
    assert _receipt(sim, BODY, 4097, len(BODY), 0, 10_000) == (0, 0, 0)


def test_a_receipt_without_content_length_is_whole_when_the_server_closes(sim):
    assert _receipt(sim, BODY, -1, 100, 300, 400) == (1, len(BODY), 400)


def test_a_receipt_without_content_length_that_never_closes_is_not_whole(sim):
    assert _receipt(sim, BODY, -1, 100, 300, 60_000) == (0, len(BODY), 2300)


@pytest.fixture(scope="module")
def hdr(tmp_path_factory):
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("no cc on PATH: spool_push.h could not be compiled")
    d = tmp_path_factory.mktemp("spool_cl")
    (d / "w.c").write_text('#include "spool_push.h"\n'
                           "long w_cl(const char *s, size_t n) { return hear_spool_content_length(s, n); }\n")
    so = d / "w.so"
    r = subprocess.run([cc, "-O2", "-fPIC", "-shared", "-Wall", "-Werror", "-I", str(FW),
                        str(d / "w.c"), "-o", str(so)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lib = ctypes.CDLL(str(so))
    lib.w_cl.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    lib.w_cl.restype = ctypes.c_long
    return lib


@pytest.mark.parametrize("line,want", [
    (b"Content-Length: 412\r", 412),
    (b"content-length:7", 7),
    (b"CONTENT-LENGTH: \t0 \r", 0),
    (b"Content-Length: 999999999\r", 999999999),
])
def test_content_length_is_read_from_its_header(hdr, line, want):
    assert hdr.w_cl(line, len(line)) == want


@pytest.mark.parametrize("line", [
    b"Content-Type: application/json\r", b"Content-Length: \r", b"Content-Length: 12a\r",
    b"Content-Length: -5\r", b"Content-Length: 1000000000\r", b"X-Content-Length: 5\r",
    b"Content-Length 5\r", b"\r",
])
def test_anything_else_is_not_a_content_length(hdr, line):
    assert hdr.w_cl(line, len(line)) == -1


# ------------------------------------------------- after a drain, and on a card the boot left

def _drain(sim):
    n = _boot(sim, 3, per_seg=10)      # 30 records: 4 batches of 8 and one of 6
    for _ in range(5):
        sim.sim_pass()
    assert (sim.sim_backlog(), sim.sim_watermark_acked(), sim.sim_file_count()) == (0, n, 0)
    return n


def test_a_reboot_after_a_full_drain_numbers_new_records_above_the_watermark(sim):
    n = _drain(sim)
    assert sim.sim_boot() == 1          # the card: two ack slots, no segments
    assert (sim.sim_next_seq(), sim.sim_oldest(), sim.sim_backlog()) == (n + 1, n + 1, 0)


def test_records_spooled_after_that_reboot_are_sent(sim):
    # Before the fix they were numbered 1..8, under the watermark (30): collect_batch skipped them
    # as acknowledged and nothing was ever posted.
    n = _drain(sim)
    assert sim.sim_boot() == 1
    posts = sim.sim_post_count()
    assert sim.sim_append(8) == 8
    sim.sim_pass()
    assert (sim.sim_post_count() - posts, sim.sim_watermark_acked(), sim.sim_backlog()) == (1, n + 8, 0)


def test_a_boot_with_records_left_numbers_new_records_after_the_newest(sim):
    # Positive twin: segments on the card set the next number, not the watermark.
    n = _boot(sim, 3, per_seg=10, acked=5)
    assert (sim.sim_next_seq(), sim.sim_oldest(), sim.sim_backlog()) == (n + 1, 6, n - 5)


def test_an_emptied_spool_starts_its_segment_names_over(sim):
    _drain(sim)                         # segments 0001..0003 were written and removed
    assert sim.sim_append(1) == 1
    assert (sim.sim_has_file(b"/spool/seg-0001-0001.spl"),
            sim.sim_has_file(b"/spool/seg-0001-0004.spl"), sim.sim_file_count()) == (1, 0, 1)


def test_a_spool_that_still_has_segments_keeps_counting_names(sim):
    # Positive twin: segment 1 is not emptied by one batch, and segment 3 is full, so the next
    # record opens segment 0004 rather than starting over at 0001.
    _boot(sim, 3)
    sim.sim_pass()
    assert sim.sim_append(1) == 1
    assert (sim.sim_has_file(b"/spool/seg-0001-0004.spl"), sim.sim_file_count()) == (1, 4)


def test_collecting_past_acknowledged_segments_feeds_the_watchdog(sim):
    # A full spool (48 segments) whose watermark is past 47 of them: the boot scan keeps them
    # (only an accepted batch prunes), so the first collect reads 48 segments, ~5.5 s of card,
    # before it can send.
    acked = 47 * PER_SEG
    _boot(sim, 48, acked=acked)
    sim.sim_pass()
    assert (sim.sim_panicked(), sim.sim_posted_first(0), sim.sim_watermark_acked()) == (0, acked + 1, acked + 8)


# ------------------------------------------------- the real spool_post_batch on a scripted socket

def _post(sim, rsp, split_at, second_ms, close_ms):
    code, got = ctypes.c_int(), ctypes.c_size_t()
    ok = sim.sim_post(rsp, len(rsp), split_at, second_ms, close_ms, ctypes.byref(code), ctypes.byref(got))
    return ok, code.value, got.value


RECEIPT = b'{"batch_id":"nyquist-0011223344556677-1","ack_through_index":7,"pad":"' + b"x" * 300 + b'"}'
HEAD = b"HTTP/1.1 202 Accepted\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(RECEIPT)


def test_an_accepted_post_whose_receipt_is_cut_short_is_not_acked(sim):
    rsp = HEAD + RECEIPT
    assert _post(sim, rsp, len(HEAD) + 100, 60_000, 50) == (0, -9, 100)


def test_an_accepted_post_with_its_whole_receipt_is_acked(sim):
    assert _post(sim, HEAD + RECEIPT, len(HEAD + RECEIPT), 0, 60_000) == (1, 202, len(RECEIPT))


def test_an_accepted_post_whose_receipt_comes_in_a_later_record_is_acked(sim):
    assert _post(sim, HEAD + RECEIPT, len(HEAD) + 10, 300, 60_000) == (1, 202, len(RECEIPT))


def test_a_refused_post_is_not_acked_whatever_its_body(sim):
    rsp = b"HTTP/1.1 404 Not Found\r\nContent-Length: 9\r\n\r\nnot found"
    assert _post(sim, rsp, len(rsp), 0, 60_000) == (0, 404, 9)


# ------------------------------------------------- a slow receiver is waited for, inside the watchdog
# 8% of nyquist's batches were duplicates: the receiver stored the batch and answered after the
# node's 2 s read timeout, so the node re-sent it. The first byte is now waited for up to
# HEAR_PUSH_RESPONSE_WAIT_MS with the watchdog fed every pass.

RESPONSE_WAIT_MS = int(_define(CODE, "HEAR_PUSH_RESPONSE_WAIT_MS").rstrip("u"))


def test_the_response_wait_is_eight_seconds():
    assert RESPONSE_WAIT_MS == 8000


def test_an_answer_after_three_and_a_half_seconds_is_acked_inside_the_watchdog(sim):
    # Was: 2 s of readStringUntil, no status line, code -6, the batch re-sent.
    assert _post(sim, HEAD + RECEIPT, 0, 3500, 60_000) == (1, 202, len(RECEIPT))
    assert (sim.sim_post_panicked(), sim.sim_post_took_ms() >= 3500) == (0, True)
    assert sim.sim_post_max_gap_ms() < WDT_MS


def test_an_answer_just_inside_the_wait_is_acked(sim):
    assert _post(sim, HEAD + RECEIPT, 0, RESPONSE_WAIT_MS - 10, 60_000) == (1, 202, len(RECEIPT))
    assert sim.sim_post_panicked() == 0


def test_twin_no_answer_within_the_wait_gives_up_without_a_watchdog_reset(sim):
    assert _post(sim, HEAD + RECEIPT, 0, RESPONSE_WAIT_MS + 1000, 60_000) == (0, -6, 0)
    assert (sim.sim_post_panicked(), sim.sim_post_took_ms()) == (0, RESPONSE_WAIT_MS)


# The I2S DMA holds 6 x 240 samples: 30 ms at the XIAO's 48 kHz acquisition rate, 10 ms at the
# fastest board's. The wait must reach the pump far more often than either: every 1 ms pass.
def test_audio_is_pumped_all_through_an_eight_second_wait(sim):
    # Was: delay(5) and nothing else for up to 8 s inside loop() -- 8 s of dropped samples.
    sim.sim_set_i2s_up(1)
    assert _post(sim, HEAD + RECEIPT, 0, RESPONSE_WAIT_MS + 1000, 60_000) == (0, -6, 0)
    assert sim.sim_post_took_ms() == RESPONSE_WAIT_MS
    assert sim.sim_post_max_pump_gap_us() <= 2000


def test_audio_is_pumped_until_a_late_answer_arrives(sim):
    sim.sim_set_i2s_up(1)
    assert _post(sim, HEAD + RECEIPT, 0, 3500, 60_000) == (1, 202, len(RECEIPT))
    assert sim.sim_post_max_pump_gap_us() <= 2000


def test_twin_before_i2s_is_up_the_wait_does_not_touch_the_pump(sim):
    sim.sim_set_i2s_up(0)
    try:
        assert _post(sim, HEAD + RECEIPT, 0, 3500, 60_000) == (1, 202, len(RECEIPT))
        assert sim.sim_post_max_pump_gap_us() == 0
    finally:
        sim.sim_set_i2s_up(1)


def test_on_the_transport_task_the_wait_leaves_pumping_and_feeding_to_loop(sim):
    # net_run() pumps and feeds from loop() while the exchange runs on its own task; the same
    # code pumping there too would drain the I2S from two tasks at once.
    sim.sim_set_on_net_task(1)
    try:
        assert _post(sim, HEAD + RECEIPT, 0, 3500, 60_000) == (1, 202, len(RECEIPT))
        assert sim.sim_post_max_pump_gap_us() == sim.sim_post_took_ms() * 1000
    finally:
        sim.sim_set_on_net_task(0)


def test_twin_on_loop_the_wait_pumps(sim):
    assert _post(sim, HEAD + RECEIPT, 0, 3500, 60_000) == (1, 202, len(RECEIPT))
    assert sim.sim_post_max_pump_gap_us() <= 2000


def test_a_peer_that_closes_without_answering_is_not_waited_for(sim):
    assert _post(sim, HEAD + RECEIPT, 0, 60_000, 300) == (0, -6, 0)
    assert sim.sim_post_took_ms() < 400


# ------------------------------------------------- the backlog is the card's, not a running count

def test_a_low_backlog_counter_no_longer_strands_records(sim):
    # nyquist 2026-12-16: a batch declared backlog=3 while carrying 8, and seg-0001-0040 kept 2
    # records that were never sent. The old code subtracted the 8 acked from 3, clamped to 0, and
    # spool_pump() stops at 0. Now the count is recomputed from the segments after every ack.
    n = _boot(sim, 3, per_seg=10)
    sim.sim_force_backlog(3)
    sim.sim_pass()                     # under a full batch: this pass arms the flush timer
    sim.sim_advance_ms(60_000)
    sim.sim_pass()
    assert (sim.sim_acked(), sim.sim_backlog(), sim.sim_oldest()) == (8, n - 8, 9)
    for _ in range(4):
        sim.sim_pass()
    assert (sim.sim_watermark_acked(), sim.sim_backlog(), sim.sim_file_count()) == (n, 0, 0)


def test_twin_an_exact_counter_drains_the_same_way(sim):
    n = _boot(sim, 3, per_seg=10)
    for _ in range(5):
        sim.sim_pass()
    assert (sim.sim_watermark_acked(), sim.sim_backlog(), sim.sim_file_count()) == (n, 0, 0)


def test_a_high_counter_with_nothing_left_settles_to_zero_without_posting(sim):
    n = _drain(sim)
    posts = sim.sim_post_count()
    sim.sim_force_backlog(5)
    sim.sim_pass()                     # arms the flush timer
    sim.sim_advance_ms(60_000)
    sim.sim_pass()                     # collect reads every segment and finds nothing
    assert (sim.sim_post_count() - posts, sim.sim_backlog(), sim.sim_oldest()) == (0, 0, n + 1)


def test_listed_segments_with_nothing_unacked_settle_a_high_counter(sim):
    # Segments whose removes failed stay listed, fully acknowledged: collect reads them all,
    # gathers nothing, and the count says so instead of retrying on every pass.
    n = _boot(sim, 3, per_seg=10)
    sim.sim_set(7, 1, 0, 1)            # removes fail
    for _ in range(5):
        sim.sim_pass()
    assert (sim.sim_watermark_acked(), sim.sim_segments(), sim.sim_backlog()) == (n, 3, 0)
    posts = sim.sim_post_count()
    sim.sim_force_backlog(5)
    sim.sim_pass()
    sim.sim_advance_ms(60_000)
    sim.sim_pass()
    assert (sim.sim_post_count() - posts, sim.sim_backlog(), sim.sim_oldest()) == (0, 0, n + 1)


def test_appends_count_from_the_segments(sim):
    n = _boot(sim, 3, per_seg=10, acked=25)
    assert sim.sim_backlog() == 5
    assert sim.sim_append(3) == 3
    assert (sim.sim_backlog(), sim.sim_next_seq(), sim.sim_oldest()) == (8, n + 4, 26)


@pytest.fixture(scope="module")
def unacked(tmp_path_factory):
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("no cc on PATH: spool_push.h could not be compiled")
    d = tmp_path_factory.mktemp("spool_unacked")
    (d / "w.c").write_text(
        '#include "spool_push.h"\n'
        "unsigned w_un(unsigned f, unsigned l, unsigned r, unsigned a)"
        "{ return hear_spool_unacked_in_segment(f, l, r, a); }\n"
        "unsigned w_old(unsigned f, unsigned l, unsigned r, unsigned a)"
        "{ return hear_spool_oldest_unacked_in_segment(f, l, r, a); }\n")
    so = d / "w.so"
    r = subprocess.run([cc, "-O2", "-fPIC", "-shared", "-Wall", "-Werror", "-I", str(FW),
                        str(d / "w.c"), "-o", str(so)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lib = ctypes.CDLL(str(so))
    for name in ("w_un", "w_old"):
        getattr(lib, name).argtypes = [ctypes.c_uint32] * 4
        getattr(lib, name).restype = ctypes.c_uint32
    return lib


@pytest.mark.parametrize("first,last,records,acked,want,oldest", [
    (11, 20, 10, 20, 0, 0),     # last == watermark: all acked
    (11, 20, 10, 19, 1, 20),    # one left
    (11, 20, 10, 10, 10, 11),   # first is the next one: all of it
    (11, 20, 10, 0, 10, 11),
    (11, 20, 10, 14, 6, 15),    # partway
    (11, 20, 5, 12, 5, 13),     # gaps (records lost to corruption): capped at records
    (11, 20, 10, 11, 9, 12),    # watermark AT first: first is acked, nine left
    (11, 20, 0, 15, 0, 0),      # an empty segment holds nothing
    (11, 20, 0, 0, 0, 0),       # an empty segment holds nothing
])
def test_unacked_in_a_segment(unacked, first, last, records, acked, want, oldest):
    assert (unacked.w_un(first, last, records, acked),
            unacked.w_old(first, last, records, acked)) == (want, oldest)
