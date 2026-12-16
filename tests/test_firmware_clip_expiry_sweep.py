"""The 24 h clip expiry SWEEP, compiled from the sketch and run against a simulated card.

nyquist, 2026-12-16, first sweep after #303: it deleted the 126 old clips and none of today's
(126 expired, 0 unknown), but audio dropped samples almost every second for the ~15 min of the
sweep (drop_s 865), and every reboot paid it again. Each loop pass reopened dets-prev.csv (13 MB)
or dets.csv and seeked to its offset, and a FatFs seek from a fresh handle walks the file's
cluster chain from its first cluster. The simulated card charges exactly that: a seek costs the
clusters it has to walk from where the handle is (from the start for a fresh handle or a
backward move).

Everything between `#define CE_SWEEP_MS` and `clip_why()` in hear_node.ino -- the reader, the
date gathering and clip_expiry_tick() itself -- is the sketch's own text.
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

NOW = 1797465600000000          # 2026-12-16T00:00:00Z
H = 3600 * 1000000
CLUSTER = 32768


def _sweep_code():
    src = INO.read_text(encoding="utf-8")
    i = src.index("#define CE_SWEEP_MS")
    j = src.index("static const char *clip_why(")
    return src[i:j]


def _dets_hdr():
    src = INO.read_text(encoding="utf-8")
    m = re.search(r'static const char DETS_HDR\[\] =\s*((?:"[^"]*"\s*)+);', src)
    return "".join(re.findall(r'"([^"]*)"', m.group(1)))


HARNESS = r"""
#include <map>
#include <string>
#include <vector>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include "clip_order.h"
#include "clip_expiry.h"

static uint64_t sim_ms = 0;
static uint32_t millis(void) { return (uint32_t)sim_ms; }
static void logf(const char *, ...) {}

// ---- card: reads and seeks charged; a seek walks clusters like FatFs f_lseek --------------
static std::map<std::string, std::string> sim_files;
static uint64_t sim_clusters_walked, sim_bytes_read, sim_max_pass_cost, sim_pass_cost;
#define FILE_READ "r"
class File {
 public:
  std::string path; bool ok = false; size_t pos = 0;
  File() {}
  File(const std::string &p) : path(p), ok(true) {}
  operator bool() const { return ok; }
  size_t size() { return sim_files[path].size(); }
  bool seek(size_t to) {
    size_t from = to >= pos ? pos : 0;          // backward: from the first cluster again
    uint64_t walk = to / %(cl)d - from / %(cl)d;
    sim_clusters_walked += walk; sim_pass_cost += walk * 64;   // ~64 bytes of FAT per cluster
    pos = to; return true;
  }
  int read(uint8_t *b, size_t n) {
    std::string &v = sim_files[path];
    size_t k = pos < v.size() ? (v.size() - pos < n ? v.size() - pos : n) : 0;
    memcpy(b, v.data() + pos, k); pos += k; sim_bytes_read += k; sim_pass_cost += k;
    return (int)k;
  }
  void close() { ok = false; }
};
struct { File open(const char *p, const char *) {
  if (!sim_files.count(p)) return File();
  return File(p); } } SD;

// ---- the rest of the sketch the sweep touches ------------------------------------------------
enum { CLOCK_STATE_FAULT = 0, CLOCK_STATE_DEGRADED, CLOCK_STATE_HOLDOVER, CLOCK_STATE_LOCKED };
static int64_t sim_now = %(now)dLL;
static uint64_t esp_timer_get_time(void) { return sim_ms * 1000ULL; }
static uint8_t clock_state_at(uint64_t) { return CLOCK_STATE_LOCKED; }
static bool local_to_utc(uint64_t, int64_t *u) { *u = sim_now; return true; }
static int64_t sim_boot_epoch = 0;   // UTC of sample 0 this boot; 16 kHz
static bool sample_to_utc(uint32_t s, int64_t *u) {
  if (!sim_boot_epoch) return false;
  *u = sim_boot_epoch + (int64_t)s * 1000000LL / 16000; return true;
}
static bool sd_ok = true, clip_busy = false; static uint8_t sd_streaming = 0;
#define CLIP_Q_MAX 512
struct ClipEnt { char nm[64]; clip_key_t k; uint32_t size; int64_t utc; };
static ClipEnt clip_q[CLIP_Q_MAX]; static int clip_q_n = 0;
static uint32_t clip_q_gen = 0, clip_used_b = 0, clip_expired = 0, clip_expired_unknown = 0;
static char clip_rand[CLIP_RAND_HEX + 1] = "bbbbbb";
static std::vector<std::string> sim_removed;
static bool clip_remove(const char *nm) {
  std::string p = std::string("/clips/") + nm;
  if (!sim_files.count(p)) return false;
  sim_files.erase(p); sim_removed.push_back(nm); return true;
}

%(sweep)s

extern "C" {
void sim_reset(void) {
  sim_files.clear(); sim_removed.clear(); clip_q_n = 0; clip_q_gen++;
  sim_clusters_walked = sim_bytes_read = sim_max_pass_cost = 0;
  clip_expired = clip_expired_unknown = 0; sim_ms = 1000000; sim_boot_epoch = 0;
  ce_release(); ce_off[0] = ce_off[1] = 0; ce_ucol_f[0] = ce_ucol_f[1] = -1;
  ce_ccol_f[0] = ce_ccol_f[1] = -1; ce_phase = CE_PH_START; ce_next_ms = 0; ce_opens = 0;
  ce_state = "idle";
}
void sim_put(const char *path, const char *data, size_t n) { sim_files[path].assign(data, n); }
void sim_append(const char *path, const char *data, size_t n) { sim_files[path].append(data, n); }
void sim_clip(const char *nm) {
  sim_files[std::string("/clips/") + nm] = "RIFF";
  ClipEnt &c = clip_q[clip_q_n++]; snprintf(c.nm, sizeof c.nm, "%%s", nm);
  clip_parse(c.nm, &c.k); c.size = 4; c.utc = 0;
}
void sim_set_boot_epoch(long long e) { sim_boot_epoch = e; }
// One loop() pass for the sweep: the tick, its card cost recorded.
void sim_pass(void) {
  sim_pass_cost = 0; clip_expiry_tick(); sim_ms += 20;
  if (sim_pass_cost > sim_max_pass_cost) sim_max_pass_cost = sim_pass_cost;
}
// Passes until the sweep has run and is back to idle (or n passes): returns passes used.
int sim_sweep(int n) {
  int i = 0;
  do { sim_pass(); i++; } while (i < n && !(i > 1 && ce_phase == CE_PH_START && strcmp(ce_state, "idle") == 0));
  return i;
}
void sim_wake(void) { ce_next_ms = millis(); }
int sim_expired(void) { return (int)clip_expired; }
int sim_expired_unknown(void) { return (int)clip_expired_unknown; }
int sim_left(void) { return clip_q_n; }
int sim_removed_n(void) { return (int)sim_removed.size(); }
const char *sim_removed_at(int i) { return sim_removed[i].c_str(); }
unsigned long long sim_walked(void) { return sim_clusters_walked; }
unsigned long long sim_read(void) { return sim_bytes_read; }
unsigned long long sim_max_cost(void) { return sim_max_pass_cost; }
int sim_opens(void) { return (int)ce_opens; }
int sim_holding(void) { return ce_fh_file; }
}
"""


@pytest.fixture(scope="module")
def sw(tmp_path_factory):
    cxx = shutil.which("c++") or shutil.which("g++")
    if cxx is None:
        pytest.skip("no C++ compiler on PATH: the expiry sweep could not be compiled")
    d = tmp_path_factory.mktemp("clip_sweep")
    (d / "h.cpp").write_text(HARNESS % {"cl": CLUSTER, "now": NOW, "sweep": _sweep_code()},
                             encoding="utf-8")
    so = d / "h.so"
    r = subprocess.run([cxx, "-std=c++17", "-O1", "-fPIC", "-shared", "-w", "-I", str(FW),
                        str(d / "h.cpp"), "-o", str(so)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-4000:]
    lib = ctypes.CDLL(str(so))
    lib.sim_put.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t]
    lib.sim_append.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t]
    lib.sim_clip.argtypes = [ctypes.c_char_p]
    lib.sim_set_boot_epoch.argtypes = [ctypes.c_longlong]
    lib.sim_removed_at.restype = ctypes.c_char_p
    for name in ("sim_walked", "sim_read", "sim_max_cost"):
        getattr(lib, name).restype = ctypes.c_ulonglong
    return lib


HDR = _dets_hdr()
COLS = HDR.split(",")


def _row(utc, clip=""):
    v = ["0"] * len(COLS)
    v[COLS.index("node_id")] = "nyquist"
    v[COLS.index("utc_us")] = str(utc)
    v[COLS.index("frame_hex")] = "ab" * 60           # rows are ~200 B, as on the card
    v[COLS.index("clip")] = clip
    return ",".join(v) + "\n"


def _old(i):
    return "nyquist-%06xaaaaaa-%010d.wav" % (i + 1, 1000 + i)


def _today(i):
    return "nyquist-%06xbbbbbb-%010d.wav" % (500 + i, 16000 * 60 * (i + 1))


def _nyquist(sw, filler_rows=70000):
    """126 clips from earlier days dated in a ~13 MB dets-prev.csv, and 2 of this boot's."""
    sw.sim_reset()
    body = [HDR + "\n"]
    per = filler_rows // 126
    for i in range(126):
        body.extend(_row(NOW - 72 * H + i * 1000 + k, "") for k in range(per))
        body.append(_row(NOW - 48 * H + i * 1000, _old(i)))
    body.extend(_row(NOW - 40 * H + k, "") for k in range(2000))   # rows after the last clip
    prev = "".join(body).encode()
    sw.sim_put(b"/dets-prev.csv", prev, len(prev))
    cur = (HDR + "\n" + _row(NOW - H, "")).encode()
    sw.sim_put(b"/dets.csv", cur, len(cur))
    for i in range(126):
        sw.sim_clip(_old(i).encode())
    sw.sim_set_boot_epoch(NOW - 2 * H)
    for i in range(2):
        sw.sim_clip(_today(i).encode())
    return len(prev)


def test_the_first_sweep_deletes_exactly_the_old_clips(sw):
    size = _nyquist(sw)
    assert size > 12_000_000
    passes = sw.sim_sweep(20000)
    removed = sorted(sw.sim_removed_at(i).decode() for i in range(sw.sim_removed_n()))
    assert removed == sorted(_old(i) for i in range(126))
    assert (sw.sim_expired(), sw.sim_expired_unknown(), sw.sim_left()) == (126, 0, 2)
    assert passes < 20000


def test_each_dets_file_is_opened_once_per_sweep_and_never_seeked_through(sw):
    # Was: an open and a seek from the first cluster on every 2 KiB pass -- ~6,500 opens and a
    # cluster walk growing to the file's ~400 clusters each pass.
    _nyquist(sw)
    sw.sim_sweep(20000)
    assert (sw.sim_opens(), sw.sim_walked()) == (1, 0)


def test_no_pass_costs_more_than_one_read_buffer(sw):
    _nyquist(sw)
    sw.sim_sweep(20000)
    assert sw.sim_max_cost() <= 2048


def test_reading_stops_once_every_clip_is_dated(sw):
    # All 126 rows sit in dets-prev.csv: dets.csv is never opened, and dets-prev.csv is read
    # only up to the last clip's row, not through the 2000 rows after it.
    size = _nyquist(sw)
    sw.sim_sweep(20000)
    assert sw.sim_opens() == 1
    assert size - sw.sim_read() > 2000 * len(_row(NOW, "")) - 2048


def test_twin_an_undatable_clip_reads_both_files_to_the_end_then_expires_unknown(sw):
    size = _nyquist(sw)
    sw.sim_clip(b"nyquist-0000ffaaaaaa-0000000077.wav")      # another boot's, no row anywhere
    sw.sim_sweep(40000)
    assert sw.sim_opens() == 2
    assert sw.sim_read() >= size
    assert (sw.sim_expired(), sw.sim_expired_unknown(), sw.sim_left()) == (127, 1, 2)


def test_the_handle_is_released_when_the_sweep_ends(sw):
    _nyquist(sw)
    sw.sim_sweep(20000)
    assert sw.sim_holding() == -1


def _split(sw, utc):
    sw.sim_reset()
    pad = _row(NOW - 72 * H, "")
    body = HDR + "\n"
    while len(body) + len(pad) < 2048 - 40:
        body += pad
    row = _row(utc, _old(0))
    body += row
    assert len(body) - len(row) < 2048 < len(body)          # the row straddles the first read
    sw.sim_put(b"/dets-prev.csv", body.encode(), len(body))
    sw.sim_clip(_old(0).encode())
    sw.sim_sweep(100)


def test_a_row_split_across_reads_dates_its_clip(sw):
    _split(sw, NOW - 30 * H)
    assert (sw.sim_expired(), sw.sim_expired_unknown()) == (1, 0)


def test_twin_a_split_row_dated_today_keeps_its_clip(sw):
    _split(sw, NOW - H)
    assert (sw.sim_expired(), sw.sim_left()) == (0, 1)


def test_the_next_sweep_reads_only_what_was_appended(sw):
    size = _nyquist(sw)
    sw.sim_sweep(20000)
    late = "nyquist-0000feaaaaaa-0000000099.wav"
    sw.sim_clip(late.encode())
    row = _row(NOW - 30 * H, late).encode()
    sw.sim_append(b"/dets.csv", row, len(row))
    before = sw.sim_read()
    sw.sim_wake()
    sw.sim_sweep(20000)
    assert (sw.sim_expired(), sw.sim_expired_unknown()) == (127, 0)
    # It finished dets-prev.csv's tail and read dets.csv: not the 13 MB again.
    assert sw.sim_read() - before < size // 10
