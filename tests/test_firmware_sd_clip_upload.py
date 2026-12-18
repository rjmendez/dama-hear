"""A card node's clips go to the receiver's speech check, and leave the card only once settled.

The firmware's own upload code runs here: hear_node.ino's clip push globals, its "one clip's
session" (clip_push_step and friends) and its "SD clip upload" section are compiled on the host.
Its requests go -- through a recording stand-in for clip_push_http, the transport -- to the real
receiver (tools/hear_heartbeat_receiver.py, as box2 runs it), which scores each clip for speech.
The card is a directory: SD.open/clip_remove read and delete real files.

The rule under test: a clip is deleted from the card only after a durable answer -- a 2xx to
complete (promoted, or purged with a receipt because it held speech) or a 409 (the receiver
already holds that clip). Any other outcome -- the speech check unavailable (503), a transport
failure, a chunk read that fails -- keeps it on the card, where the 24 h expiry still applies.
"""
from __future__ import annotations

import ctypes
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from hear import clips as CL
from hear.privacy import purge as PP
from tests.test_hear_rx_box2 import (NODE, BOOT, _adapter, _clip_request, _noise_clip,
                                     _speech_clip, box2_server)

ROOT = Path(__file__).resolve().parents[1]
FW = ROOT / "firmware" / "hear_node"
CODE = (FW / "hear_node.ino").read_text(encoding="utf-8")
RULE = "// ---------------------------------------------------------------- "
RETRY_MS = int(re.search(r"#define HEAR_SDCLIP_RETRY_MS (\d+)UL", CODE).group(1))


def _between(start: str, end: str) -> str:
    i = CODE.index(start)
    return CODE[i:CODE.index(end, i)]


def _defines(*names: str) -> str:
    return "".join(re.search(r"^#define %s\b.*$" % n, CODE, re.M).group(0) + "\n" for n in names)


PRELUDE = r"""
#include <cmath>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <unistd.h>
#include "clip_order.h"
#include "clip_push.h"

#define CLIP_SAMPLES 240000u
#define CLIP_BYTES (44u + CLIP_SAMPLES * 2u)
#define CLIP_DIR "/clips"
#define DECIM 1
#define MALLOC_CAP_SPIRAM 1
#define MALLOC_CAP_8BIT 2
#define FILE_READ "r"
#define WL_CONNECTED 3
static void *heap_caps_malloc(size_t n, int) { return malloc(n); }
struct { unsigned getFreePsram() { return 0; } } ESP;
static void logf(const char *, ...) {}
static uint32_t sim_ms = 0;
static uint32_t millis(void) { return sim_ms; }
enum { CLIP_PENDING = 0, CLIP_OK, CLIP_CARDFULL, CLIP_DEDUPE, CLIP_RING, CLIP_NOCARD, CLIP_FAIL,
       CLIP_STALLED };
struct Det { uint32_t sample; uint8_t clip_st; uint32_t cseq; };
static Det dets[4];
static const uint32_t det_cap = 4;
static char node_id[24] = "nyquist";
static char clip_rand[CLIP_RAND_HEX + 1] = "000000";
static int16_t *praw = NULL;
static uint32_t praw_cap = 0;
static uint64_t praw_floor(void) { return 0; }
static double fs_timebase(void) { return 48000.0; }
static void wav_header(uint8_t *, uint32_t, uint32_t) {}
static uint32_t clip_written = 0, clip_last_sample = 0;
static bool clip_have_last = false;
static void push_mark_clip_written(const char *) {}
static bool sd_ok = true, clip_busy = false, sta_ok = true;
static uint8_t sd_streaming = 0;
static int sim_wifi = 1;
struct { int status() { return sim_wifi ? WL_CONNECTED : 0; } } WiFi;
static const char *push_host_runtime(void) { return "rx.test"; }
static const char *sim_token = "tok";
static const char *push_token_runtime(void) { return sim_token; }

// the card: a host directory
static std::string card;
struct File {
  FILE *f = nullptr;
  explicit operator bool() const { return f != nullptr; }
  size_t size() { long at = ftell(f); fseek(f, 0, SEEK_END); long n = ftell(f);
                  fseek(f, at, SEEK_SET); return (size_t)n; }
  bool seek(uint32_t off) { return fseek(f, (long)off, SEEK_SET) == 0; }
  size_t read(uint8_t *b, size_t n) { return fread(b, 1, n, f); }
  void close() { if (f) fclose(f); f = nullptr; }
};
struct { File open(const char *p, const char *m) { File x; x.f = fopen((card + p).c_str(), "rb");
                                                   (void)m; return x; } } SD;
static uint32_t sim_removed = 0;
static bool clip_remove(const char *nm) {
  std::string p = card + CLIP_DIR "/" + nm;
  sim_removed++;
  return unlink(p.c_str()) == 0;
}
#define CLIP_Q_MAX 16
struct ClipEnt { char nm[64]; clip_key_t k; uint32_t size; int64_t utc; };
static ClipEnt clip_q[CLIP_Q_MAX];
static int clip_q_n = 0;
static uint32_t clip_used_b = 0, clip_q_gen = 0;

// card jobs run inline here; the firmware runs them on its transport task
enum { SDJ_SCENE = 0, SDJ_TICK = 1, SDJ_HEALTH = 2, SDJ_DETS = 3, SDJ_CLIP = 4 };
static uint32_t sim_sd_jobs[5];
static bool sd_run(uint8_t kind, bool (*fn)(void *), void *arg) { sim_sd_jobs[kind]++; return fn(arg); }

// the transport: one request, handed to the test (which sends it to the real receiver)
typedef int (*http_cb_t)(const char *, const char *, const char *, const char *, const char *,
                         const uint8_t *, size_t);
static http_cb_t http_cb;
static bool clip_push_http(const char *m, const char *p, const char *t, const char *k,
                           const char *d, const uint8_t *b, size_t n, int *code) {
  int c = http_cb(m, p, t, k, d, b, n);
  if (code) *code = c;
  return c >= 200 && c < 300;
}
"""

HARNESS = r"""
extern "C" {
void sim_init(const char *root, http_cb_t cb) { card = root; http_cb = cb; }
void sim_q_add(const char *nm, uint32_t size) {
  ClipEnt &c = clip_q[clip_q_n++];
  snprintf(c.nm, sizeof c.nm, "%s", nm); clip_parse(c.nm, &c.k); c.size = size; c.utc = 0;
  clip_used_b += size;
}
void sim_q_drop(int i) {                 // what an expiry sweep or an eviction does to clip_q
  memmove(clip_q + i, clip_q + i + 1, sizeof(ClipEnt) * (size_t)(clip_q_n - i - 1));
  clip_q_n--;
}
void sim_set(int wifi, int sd, int token) { sim_wifi = wifi; sd_ok = sd; sim_token = token ? "tok" : ""; }
void sim_pump(uint32_t ms) { sim_ms = ms; sdclip_pump(); }
int sim_busy(void) { return clip_push_busy; }
const char *sim_q(int i) { return i < clip_q_n ? clip_q[i].nm : ""; }
long sim_stat(int i) {
  const long v[] = {(long)sdclip_ok, (long)sdclip_gone, (long)sdclip_kept, (long)sdclip_deleted,
                    (long)sdclip_delete_fail, (long)sdclip_read_fail, (long)sdclip_i,
                    (long)clip_q_n, (long)clip_used_b, (long)clip_written, (long)sim_removed,
                    (long)sim_sd_jobs[SDJ_CLIP]};
  return v[i];
}
}
"""

STATS = ("ok", "gone", "kept", "deleted", "delete_fail", "read_fail", "next", "q_n", "used_b",
         "clip_written", "removes", "card_reads")
CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
                      ctypes.c_char_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint8),
                      ctypes.c_size_t)


def _source() -> str:
    defines = _defines("HEAR_CLIP_INIT_BODY_MAX", "HEAR_CLIP_COMPLETE_BODY_MAX",
                       "HEAR_CLIP_PUSH_MAX_TRIES", "HEAR_CLIP_PUSH_RETRY_MS")
    globals_ = _between(RULE + "no-SD push (hear.ingest.clip.v1)\n", "#ifndef HEAR_PUSH_PORT")
    session = _between(RULE + "no-SD push: one clip's session\n",
                       "// One chunk of work, called once per loop() pass.")
    return PRELUDE + defines + globals_ + session + HARNESS


@pytest.fixture(scope="module")
def fwlib(tmp_path_factory):
    cxx = shutil.which("c++") or shutil.which("g++")
    if cxx is None:
        pytest.skip("no C++ compiler on PATH: the SD clip upload was NOT executed by this run")
    d = tmp_path_factory.mktemp("sdclip")
    src, so = d / "sdclip.cpp", d / "sdclip.so"
    src.write_text(_source(), encoding="utf-8")
    r = subprocess.run([cxx, "-std=c++17", "-O1", "-fPIC", "-shared", "-w", "-I", str(FW),
                        str(src), "-o", str(so)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-4000:]
    return so


class Node:
    """One card node: its firmware library loaded fresh, its card a directory, its requests
    recorded and sent to `addr` (or answered with `fail_code` without sending)."""

    def __init__(self, so, card: Path, addr=None):
        self.lib = ctypes.CDLL(str(so), mode=getattr(ctypes, "RTLD_LOCAL", 0))
        # A fresh copy per node: dlopen of the same path returns the same handle and its statics.
        self.card, self.addr, self.fail_code = card, addr, None
        (card / "clips").mkdir(parents=True, exist_ok=True)
        self.requests = []
        self._cb = CB(self._http)
        self.lib.sim_q.restype = ctypes.c_char_p
        self.lib.sim_stat.restype = ctypes.c_long
        self.lib.sim_init(str(card).encode(), self._cb)

    def _http(self, method, path, ctype, idem, digest, body, n):
        raw = ctypes.string_at(body, n)
        self.requests.append((method.decode(), path.decode(), raw))
        if self.fail_code is not None:
            return self.fail_code
        status, _ = _clip_request(self.addr, method.decode(), path.decode(), ctype.decode(), raw,
                                  idem=idem.decode() if idem else None,
                                  digest=digest.decode() if digest else None)
        return status

    def script(self, answer):
        """Answer requests with answer(method, path) instead of a receiver; still recorded."""
        def scripted(method, path, *rest):
            m, p = method.decode(), path.decode()
            self.requests.append((m, p))
            return answer(m, p)
        self._cb = CB(scripted)
        self.lib.sim_init(str(self.card).encode(), self._cb)

    def put(self, name: str, wav: bytes):
        (self.card / "clips" / name).write_bytes(wav)
        self.lib.sim_q_add(name.encode(), len(wav))

    def run(self, start_ms=0, max_passes=64):
        """loop() passes, 500 ms apart, until the upload in flight ends (asserted)."""
        ms = start_ms
        for _ in range(max_passes):
            self.lib.sim_pump(ms)
            ms += 500
            if not self.lib.sim_busy():
                break
        assert self.lib.sim_busy() == 0, "upload still in flight after %d passes" % max_passes
        return ms

    def stats(self):
        return {k: self.lib.sim_stat(i) for i, k in enumerate(STATS)}

    def on_card(self):
        return sorted(p.name for p in (self.card / "clips").iterdir())


def _name(sample: int, node: str = NODE, boot: str = BOOT) -> str:
    return "%s-%s-%010d.wav" % (node, boot, sample)


def _copy_so(so: Path, d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    out = d / "fw.so"
    shutil.copy(so, out)
    return out


STAT0 = dict.fromkeys(STATS, 0)


def test_a_clip_without_voice_is_stored_by_the_receiver_then_deleted_from_the_card(
        tmp_path, fwlib):
    wav = _noise_clip()
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        node = Node(_copy_so(fwlib, tmp_path / "fw"), tmp_path / "card", addr)
        node.put(_name(240479160), wav)
        node.run()
    pool = tmp_path / "pool" / "clips" / "unanchored" / NODE / _name(240479160)
    assert pool.read_bytes() == wav
    assert node.on_card() == []
    assert node.stats() == dict(STAT0, ok=1, deleted=1, removes=1, card_reads=15)
    init = node.requests[0]
    assert (init[0], init[1], b'"upload_source":"sd"' in init[2]) == ("POST", "/v1/ingest/clips", True)
    assert [r[0] for r in node.requests] == ["POST"] + ["PUT"] * 15 + ["POST"]
    assert adapter.promoter.counters["clip_promoted"] == 1


def test_a_clip_with_voice_is_purged_by_the_receiver_and_deleted_from_the_card(tmp_path, fwlib):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        node = Node(_copy_so(fwlib, tmp_path / "fw"), tmp_path / "card", addr)
        node.put(_name(240479161), _speech_clip())
        node.run()
    assert CL.audio_bytes(str(tmp_path / "pool")) == 0
    receipts = PP.read_receipts(str(tmp_path / "pool" / "clips" / PP.RECEIPT_NAME))
    assert [(r["audio_retained"], r["fail_closed_reason"]) for r in receipts] == [(False, None)]
    assert adapter.promoter.counters["clip_purged_speech"] == 1
    assert node.on_card() == []
    assert node.stats() == dict(STAT0, ok=1, deleted=1, removes=1, card_reads=15)


def test_without_a_speech_check_the_receiver_keeps_nothing_and_the_card_keeps_the_clip(
        tmp_path, fwlib, monkeypatch):
    monkeypatch.setenv("HEAR_SILERO_VAD_MODEL", str(tmp_path / "no-such-model.onnx"))
    adapter = _adapter(tmp_path, vad_engine="silero")
    with box2_server(adapter) as addr:
        node = Node(_copy_so(fwlib, tmp_path / "fw"), tmp_path / "card", addr)
        node.put(_name(240479162), _noise_clip())
        end = node.run()
        tried = len(node.requests)
        node.lib.sim_pump(end + RETRY_MS - 1000)       # inside the back-off: nothing is sent
        assert len(node.requests) == tried
    assert tried == 3                                   # init, tried HEAR_CLIP_PUSH_MAX_TRIES times
    assert [r[1] for r in node.requests] == ["/v1/ingest/clips"] * 3
    assert node.on_card() == [_name(240479162)]
    assert node.stats() == dict(STAT0, kept=1, next=1, q_n=1, used_b=480044)
    assert CL.audio_bytes(str(tmp_path / "pool")) == 0
    assert adapter.promoter.counters["clip_refused_speech_check_unavailable"] == 3


def test_twin_once_the_speech_check_is_back_the_kept_clip_goes_up_after_the_back_off(
        tmp_path, fwlib):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        node = Node(_copy_so(fwlib, tmp_path / "fw"), tmp_path / "card", addr)
        node.put(_name(240479163), _noise_clip())
        node.fail_code = 503
        end = node.run()
        node.fail_code = None
        node.run(start_ms=end + RETRY_MS)
    assert node.on_card() == []
    assert node.stats() == dict(STAT0, ok=1, kept=1, deleted=1, removes=1, card_reads=15)


def test_a_clip_the_receiver_already_stored_is_a_409_and_is_deleted(tmp_path, fwlib):
    wav = _noise_clip()
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        first = Node(_copy_so(fwlib, tmp_path / "fw1"), tmp_path / "card1", addr)
        first.put(_name(240479164), wav)
        first.run()
        again = Node(_copy_so(fwlib, tmp_path / "fw2"), tmp_path / "card2", addr)
        again.put(_name(240479164), wav)                # the same clip, still on a card
        again.run()
    assert [r[0] for r in again.requests] == ["POST"]
    assert again.on_card() == []
    assert again.stats() == dict(STAT0, gone=1, deleted=1, removes=1)


def test_a_transport_failure_keeps_the_clip(tmp_path, fwlib):
    node = Node(_copy_so(fwlib, tmp_path / "fw"), tmp_path / "card")
    node.fail_code = -4                                 # connect failed
    node.put(_name(240479165), _noise_clip())
    node.run()
    assert len(node.requests) == 3
    assert node.on_card() == [_name(240479165)]
    assert node.stats() == dict(STAT0, kept=1, next=1, q_n=1, used_b=480044)


def test_a_refused_chunk_keeps_the_clip(tmp_path, fwlib):
    node = Node(_copy_so(fwlib, tmp_path / "fw"), tmp_path / "card")
    node.put(_name(240479166), _noise_clip())
    answers = iter([201, 409])                          # init accepted, then the chunk conflicts
    node.script(lambda m, p: next(answers))
    node.run()
    assert [r[0] for r in node.requests] == ["POST", "PUT"]
    assert node.on_card() == [_name(240479166)]
    assert node.stats() == dict(STAT0, kept=1, next=1, q_n=1, used_b=480044, card_reads=1)


def test_a_clip_gone_from_the_card_mid_upload_is_a_read_failure_not_a_delete(tmp_path, fwlib):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        node = Node(_copy_so(fwlib, tmp_path / "fw"), tmp_path / "card", addr)
        node.put(_name(240479167), _noise_clip())
        node.lib.sim_pump(0)                            # opens the upload
        node.lib.sim_pump(500)                          # init
        (node.card / "clips" / _name(240479167)).unlink()   # evicted for a new clip
        node.run(start_ms=1000)
    assert [r[0] for r in node.requests] == ["POST"]
    assert node.stats() == dict(STAT0, kept=1, read_fail=1, next=1, q_n=1, used_b=480044,
                                card_reads=1)


def test_another_nodes_clip_and_a_legacy_name_are_never_sent_and_stay(tmp_path, fwlib):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        node = Node(_copy_so(fwlib, tmp_path / "fw"), tmp_path / "card", addr)
        node.put(_name(240479168, node="nyquis2"), _noise_clip())   # same length, another node
        node.put("clip_000123.wav", _noise_clip())
        node.put(_name(240479169), _noise_clip())        # twin: this node's own clip goes up
        node.run()
        node.run()
        node.run()
    assert node.on_card() == ["clip_000123.wav", _name(240479168, node="nyquis2")]
    assert [r[0] for r in node.requests] == ["POST"] + ["PUT"] * 15 + ["POST"]
    assert node.stats()["ok"] == 1


def test_nothing_is_sent_without_wifi_a_token_or_a_card(tmp_path, fwlib):
    node = Node(_copy_so(fwlib, tmp_path / "fw"), tmp_path / "card")
    node.fail_code = 500
    node.put(_name(240479170), _noise_clip())
    for wifi, sd, token in ((0, 1, 1), (1, 1, 0), (1, 0, 1)):
        node.lib.sim_set(wifi, sd, token)
        node.lib.sim_pump(0)
        node.lib.sim_pump(500)
    assert (node.requests, node.lib.sim_busy()) == ([], 0)
    node.lib.sim_set(1, 1, 1)                           # twin: all three present, it sends
    node.lib.sim_pump(0)
    node.lib.sim_pump(500)
    assert [r[1] for r in node.requests] == ["/v1/ingest/clips"]


def _complete_answers(last):
    """201 to init, 200 to every chunk, `last` to complete."""
    return lambda m, p: 201 if p == "/v1/ingest/clips" else (last if p.endswith("/complete") else 200)


def test_a_409_to_complete_settles_the_clip_as_already_held(tmp_path, fwlib):
    node = Node(_copy_so(fwlib, tmp_path / "fw"), tmp_path / "card")
    node.put(_name(240479171), _noise_clip())
    node.script(_complete_answers(409))
    node.run()
    assert node.on_card() == []
    assert node.stats() == dict(STAT0, gone=1, deleted=1, removes=1, card_reads=15)


def test_twin_a_complete_the_receiver_refuses_keeps_the_clip(tmp_path, fwlib):
    node = Node(_copy_so(fwlib, tmp_path / "fw"), tmp_path / "card")
    node.put(_name(240479172), _noise_clip())
    node.script(_complete_answers(422))                 # e.g. clip_sha256_mismatch
    node.run()
    assert node.on_card() == [_name(240479172)]
    assert node.stats() == dict(STAT0, kept=1, next=1, q_n=1, used_b=480044, card_reads=15)


def test_the_cursor_follows_the_queue_when_it_shifts_under_an_upload(tmp_path, fwlib):
    node = Node(_copy_so(fwlib, tmp_path / "fw"), tmp_path / "card")
    node.put("clip_000123.wav", _noise_clip())         # skipped: next = 1
    node.put(_name(240479173), _noise_clip())
    node.put(_name(240479174), _noise_clip())
    node.script(_complete_answers(200))
    node.lib.sim_pump(0)                                # skips the legacy name
    node.lib.sim_pump(500)                              # opens 240479173's upload
    node.lib.sim_q_drop(0)                              # the legacy clip leaves the queue
    node.run(start_ms=1000)
    # 240479173 is gone from index 0; the cursor is back on index 0, which is now 240479174
    assert [node.lib.sim_q(i).decode() for i in range(node.stats()["q_n"])] == [_name(240479174)]
    assert node.stats()["next"] == 0
