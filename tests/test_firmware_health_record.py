"""The periodic health record (dama-hear#316), compiled from the firmware.

The hub marks a node silent after 300 s with no record at hear_rx. A node reached hear_rx only
through its SD spool, so a quiet node read silent and a node with no card (kasami, ageev) never
reached it. Each node now sends a health record -- the heartbeat body plus a "health" block, no
audio -- every HEAR_HEALTH_PERIOD_MS as a one-message batch on the spool's path, card or not.

Part 1 runs hear_spool_build_health_batch() and the real heartbeat encoder (spool_push.h). Part 2
runs health_pump() and health_fill(), the sketch's own text between "periodic health record to
hear_rx" and "end health record", on a virtual clock; push_fill_heartbeat() and spool_post_batch()
(the exchange) are recording stand-ins. tests/test_hear_rx_box2.py posts the same builder's output
to the real receiver.
"""
from __future__ import annotations

import ctypes
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FW = ROOT / "firmware" / "hear_node"
CODE = (FW / "hear_node.ino").read_text(encoding="utf-8")
RULE = "// ---------------------------------------------------------------- "
PERIOD_MS = int(re.search(r"#define HEAR_HEALTH_PERIOD_MS (\d+)u", CODE).group(1))
FIRST_MS = int(re.search(r"#define HEAR_HEALTH_FIRST_MS\s+(\d+)u", CODE).group(1))


def _compile(tmp_path, tag, src):
    cxx = shutil.which("c++") or shutil.which("g++")
    if cxx is None:
        pytest.skip("no C++ compiler on PATH: the health record was NOT executed by this run")
    c = tmp_path / ("%s.cpp" % tag)
    c.write_text(src, encoding="utf-8")
    so = tmp_path / ("%s.so" % tag)
    r = subprocess.run([cxx, "-std=c++17", "-O1", "-fPIC", "-shared", "-w", "-I", str(FW),
                        str(c), "-o", str(so)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-4000:]
    return ctypes.CDLL(str(so))


# ---------------------------------------------------------------- part 1: the batch it sends

BUILDER = r"""
#include "spool_push.h"
static hear_push_heartbeat_t hb_of(int with_health) {
  hear_push_heartbeat_t hb; memset(&hb, 0, sizeof hb);
  hb.device_id = "kasami"; hb.node_class = "esp32s3-i2s-gps"; hb.fw_version = "test-fw";
  hb.uptime_s = 740; hb.gps_fix = 3; hb.time_valid = 1; hb.utc_us = 1789256584000000LL;
  hb.clock_state = "LOCKED"; hb.sync_sigma_ns = 41000; hb.anchor_age_us = 250000;
  hb.boot_epoch_us = 1789244239000000LL; hb.boot_id = "0011223344556677";
  hb.wifi_has_rssi = 1; hb.wifi_rssi_dbm = -61; hb.scene_rows_written = 7;
  if (with_health) {
    hb.health.present = 1; hb.health.sd = 0; hb.health.drop_s = 43;
    hb.health.drop_samples = 112256; hb.health.heap_free = 89852; hb.health.heap_min = 25576;
    hb.health.loop_max_ms = 453; hb.health.gps_sats = 9;
  }
  return hb;
}
extern "C" {
int w_build(int with_health, unsigned seq, unsigned backlog, char *body, size_t cap, char *key,
            size_t key_cap) {
  hear_push_heartbeat_t hb = hb_of(with_health);
  return hear_spool_build_health_batch(&hb, "\"2026-12-17T12:00:00Z\"", seq, backlog, body, cap,
                                       key, key_cap);
}
int w_heartbeat(int with_health, char *out, size_t cap) {
  hear_push_heartbeat_t hb = hb_of(with_health);
  return hear_push_heartbeat_json(&hb, out, cap);
}
}
"""

HEALTH = {"sd": False, "drop_s": 43, "drop_samples": 112256, "heap_free": 89852,
          "heap_min": 25576, "loop_max_ms": 453, "gps_sats": 9}


@pytest.fixture()
def b(tmp_path):
    lib = _compile(tmp_path, "builder", BUILDER)
    lib.w_build.argtypes = [ctypes.c_int, ctypes.c_uint, ctypes.c_uint, ctypes.c_char_p,
                            ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
    lib.w_heartbeat.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t]
    return lib


def _build(lib, *, with_health=1, seq=5, backlog=0, cap=8192, key_cap=128):
    body = ctypes.create_string_buffer(cap)
    key = ctypes.create_string_buffer(b"untouched", key_cap)
    n = lib.w_build(with_health, seq, backlog, body, cap, key, key_cap)
    return n, body.raw[:max(n, 0)], key.value.decode()


class TestTheHealthBatch:
    def test_one_message_carrying_the_heartbeat_and_its_health_block(self, b):
        n, raw, key = _build(b, seq=5, backlog=3)
        frame = json.loads(raw)
        assert (n, len(raw)) == (len(raw), n)
        assert {k: frame[k] for k in ("batch_schema_version", "batch_id", "device_id", "sent_at")} == {
            "batch_schema_version": 1, "batch_id": "kasami-0011223344556677-h5",
            "device_id": "kasami", "sent_at": "2026-12-17T12:00:00Z"}
        # no batch_sequence: that counter is the spool's (hear_rx gap tracking)
        assert frame["producer"] == {"boot_id": "0011223344556677", "boot_epoch_us": 1789244239000000,
                                     "spool_backlog": 3}
        [msg] = frame["messages"]
        assert (msg["telemetry_path"], msg["uptime_s"], msg["health"]) == ("hear/heartbeat", 740, HEALTH)
        crc = re.fullmatch(r"kasami\.0011223344556677\.h5\.([0-9a-f]{8})", key)
        assert crc is not None, key

    def test_the_key_changes_with_the_body(self, b):
        _, _, k5 = _build(b, seq=5)
        _, _, k5b = _build(b, seq=5, backlog=1)
        assert k5.rsplit(".", 1)[0] == k5b.rsplit(".", 1)[0] and k5 != k5b

    def test_twin_without_the_block_the_heartbeat_is_byte_for_byte_the_old_one(self, b):
        out = ctypes.create_string_buffer(2048)
        m = b.w_heartbeat(0, out, len(out))
        old = out.raw[:m]
        n, raw, _ = _build(b, with_health=0)
        assert b'"health"' not in raw
        assert raw.index(old) > 0 and raw.endswith(old + b"]}")

    def test_a_body_too_small_builds_nothing_and_leaves_the_key(self, b):
        n_full, raw, _ = _build(b)
        n, _, key = _build(b, cap=len(raw))            # needs len + NUL: one short
        assert (n, key) == (0, "untouched")
        n, _, key = _build(b, cap=len(raw) + 1)
        assert n == n_full and key != "untouched"

    def test_a_key_buffer_too_small_builds_nothing(self, b):
        _, _, key = _build(b)
        n, _, k = _build(b, key_cap=len(key))           # no room for the NUL
        assert (n, k) == (0, "untouched")
        n, _, k = _build(b, key_cap=len(key) + 1)
        assert (n > 0, k) == (True, key)


# ---------------------------------------------------------------- part 2: health_pump on loop()

def _section():
    i = CODE.index(RULE + "periodic health record to hear_rx\n")
    j = CODE.index(RULE + "end health record\n", i)
    return CODE[i:j]


PUMP = r"""
#include <cstdint>
#include <cstring>
#include <string>
#include <vector>
#include "spool_push.h"

static uint32_t sim_ms = 0;
static uint32_t millis(void) { return sim_ms; }
static bool sta_ok = true;
static int sim_wifi = 1;
#define WL_CONNECTED 3
struct { int status() { return sim_wifi ? WL_CONNECTED : 0; } } WiFi;
static const char *sim_token = "tok";
static const char *push_token_runtime(void) { return sim_token; }
static int sd_ok = 0;
static uint32_t drop_seconds = 43, drop_samples = 112256, loop_max_us = 453999;
static volatile int gps_sats = 9;
struct { uint32_t getFreeHeap() { return 89852; } uint32_t getMinFreeHeap() { return 25576; } } ESP;
static uint32_t spool_backlog_records = 0;
static char spool_batch_body[8192];
static unsigned long push_uptime_s(void) { return sim_ms / 1000; }
static bool push_now_utc(int64_t *u) { *u = 1789256584000000LL + (int64_t)sim_ms * 1000; return true; }
static void push_fill_heartbeat(hear_push_heartbeat_t *hb) {       // recording stand-in
  hb->device_id = "kasami"; hb->node_class = "esp32s3-i2s-gps"; hb->fw_version = "test-fw";
  hb->uptime_s = sim_ms / 1000; hb->gps_fix = 3; hb->time_valid = 1;
  hb->utc_us = 1789256584000000LL + (int64_t)sim_ms * 1000; hb->clock_state = "LOCKED";
  hb->sync_sigma_ns = 41000; hb->anchor_age_us = 250000; hb->boot_epoch_us = 1789244239000000LL;
  hb->boot_id = "0011223344556677";
}
// the exchange, recorded: what was posted, under which key; answers with sim_code
struct Post { std::string body, key; };
static std::vector<Post> posts;
static int sim_code = 200;
static bool spool_post_batch(const char *body, size_t n, const char *key, int *code, size_t *r) {
  posts.push_back(Post{std::string(body, n), key});
  *code = sim_code; *r = 0;
  return sim_code >= 200 && sim_code < 300;
}

%(section)s

extern "C" {
void sim_at(unsigned ms) { sim_ms = ms; health_pump(); }
void sim_set(int wifi, int sd, int code, int token) {
  sim_wifi = wifi; sd_ok = sd; sim_code = code; sim_token = token ? "tok" : "";
}
int sim_posts(void) { return (int)posts.size(); }
const char *sim_body(int i) { return posts[i].body.c_str(); }
const char *sim_key(int i) { return posts[i].key.c_str(); }
unsigned sim_stat(int i) {
  const uint32_t v[] = {health_ok, health_fail, (uint32_t)health_last_code, health_last_ok_s};
  return v[i];
}
}
"""


@pytest.fixture()
def pump(tmp_path):
    lib = _compile(tmp_path, "pump", PUMP.replace("%(section)s", _section()))
    lib.sim_body.restype = ctypes.c_char_p
    lib.sim_key.restype = ctypes.c_char_p
    return lib


def _sent(lib):
    return [json.loads(lib.sim_body(i)) for i in range(lib.sim_posts())]


class TestHealthPump:
    def test_a_cardless_node_sends_first_at_15_s_then_every_60_s(self, pump):
        pump.sim_set(1, 0, 200, 1)
        for ms in (0, FIRST_MS - 1, FIRST_MS, FIRST_MS + PERIOD_MS - 1, FIRST_MS + PERIOD_MS,
                   FIRST_MS + 2 * PERIOD_MS):
            pump.sim_at(ms)
        sent = _sent(pump)
        assert [f["batch_id"] for f in sent] == ["kasami-0011223344556677-h1",
                                                  "kasami-0011223344556677-h2",
                                                  "kasami-0011223344556677-h3"]
        assert sent[0]["messages"][0]["health"] == HEALTH
        assert [f["messages"][0]["uptime_s"] for f in sent] == [15, 75, 135]
        assert [pump.sim_stat(i) for i in range(4)] == [3, 0, 200, 135]

    def test_twin_a_card_says_so(self, pump):
        pump.sim_set(1, 1, 200, 1)
        pump.sim_at(FIRST_MS)
        assert _sent(pump)[0]["messages"][0]["health"]["sd"] is True

    def test_no_wifi_sends_nothing_and_sends_as_soon_as_it_is_back(self, pump):
        pump.sim_set(0, 0, 200, 1)
        pump.sim_at(FIRST_MS)
        pump.sim_at(FIRST_MS + 5000)
        assert pump.sim_posts() == 0
        pump.sim_set(1, 0, 200, 1)
        pump.sim_at(FIRST_MS + 6000)
        assert pump.sim_posts() == 1

    def test_no_push_token_sends_nothing(self, pump):
        pump.sim_set(1, 0, 200, 0)
        pump.sim_at(FIRST_MS)
        assert pump.sim_posts() == 0

    def test_a_refused_record_is_counted_and_not_retried_before_the_next_period(self, pump):
        pump.sim_set(1, 0, 503, 1)
        pump.sim_at(FIRST_MS)
        pump.sim_at(FIRST_MS + 1000)
        assert (pump.sim_posts(), [pump.sim_stat(i) for i in range(4)]) == (1, [0, 1, 503, 0])
        pump.sim_set(1, 0, 200, 1)
        pump.sim_at(FIRST_MS + PERIOD_MS)
        assert (pump.sim_posts(), pump.sim_stat(0)) == (2, 1)
        # the next record is new, not the refused one again
        assert [f["batch_id"][-2:] for f in _sent(pump)] == ["h1", "h2"]


def test_loop_sends_the_health_record_every_pass_after_the_spool_card_or_not():
    i = CODE.index("void loop() {")
    loop = CODE[i:]
    # after spool_pump (which may hold spool_batch_body only within its own call), same #if
    assert loop.index("spool_pump();") < loop.index("health_pump();") < loop.index("#endif", loop.index("spool_pump();"))
