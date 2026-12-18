"""The receiver as box2 runs it (--cache none, Silero required, 24 h audio expiry), driven by the
firmware's own request-building code.

Bodies, paths, upload ids and idempotency keys come from firmware/hear_node/clip_push.h and
spool_push.h compiled with the host `cc` (the same technique as test_firmware_clip_push.py and
test_firmware_spool_push.py). The HTTP framing is the firmware's snprintf format, copied below
and checked to still be in hear_node.ino, sent over a raw socket so no client library adds or
normalises a header the node would not send.

Privacy rules under test (owner): no clip with a voice is stored; the speech check unavailable
means the clip is refused or discarded, never stored; no audio outlives 24 h; both fail closed.
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import zlib
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hear import clips as CL  # noqa: E402
from hear.ingest import audio_guard as AG  # noqa: E402
from hear.ingest import clipupload as CU  # noqa: E402
from hear.privacy import purge as PP  # noqa: E402
from tests import privacy_signals as SIG  # noqa: E402
from tools import hear_heartbeat_receiver as HR  # noqa: E402

INO = ROOT / "firmware" / "hear_node" / "hear_node.ino"
BUILD = ROOT / ".otabuild" / "host_tests" / "hear_rx_box2"

TOKEN = "fleet-ingest-key-for-tests"
SITE = "site-box2-test"
NODE, BOOT = "nyquist", "00002a9f13c0"

#: The firmware's request framing, verbatim from hear_node.ino (clip_push_http and the spool
#: batch push). test_the_framing_is_still_the_firmwares fails if the sketch changes it.
CLIP_FRAME_SRC = ('"%s %s HTTP/1.1\\r\\n"\n'
                  '                   "Host: %s:%u\\r\\n"\n'
                  '                   "Content-Type: %s\\r\\n"\n'
                  '                   "Connection: close\\r\\n"\n'
                  '                   "Authorization: Bearer %s\\r\\n",')
BATCH_FRAME_SRC = ('"POST %s HTTP/1.1\\r\\n"\n'
                   '                   "Host: %s:%u\\r\\n"\n'
                   '                   "Content-Type: %s\\r\\n"\n'
                   '                   "Accept: %s\\r\\n"\n'
                   '                   "Connection: close\\r\\n"\n'
                   '                   "Authorization: Bearer %s\\r\\n"\n'
                   '                   "Idempotency-Key: %s\\r\\n"\n'
                   '                   "Content-Length: %u\\r\\n\\r\\n%.*s",')


# --------------------------------------------------------------- the firmware, host-compiled

def _build(name: str, src: str) -> ctypes.CDLL:
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("no cc on PATH: the firmware headers could not be compiled")
    BUILD.mkdir(parents=True, exist_ok=True)
    c, so = BUILD / (name + ".c"), BUILD / (name + ".so")
    c.write_text(src, encoding="utf-8")
    built = subprocess.run([cc, "-O2", "-fPIC", "-shared", "-Wall", "-Werror", str(c), "-o",
                            str(so)], capture_output=True, text=True)
    assert built.returncode == 0, built.stderr
    return ctypes.CDLL(str(so))


@pytest.fixture(scope="module")
def clipfw():
    hdr = ROOT / "firmware" / "hear_node" / "clip_push.h"
    lib = _build("clip", '#include "%s"\n' % hdr + (
        "int w_upload_id(const char *node, const char *boot, uint32_t sample, char *out){"
        " hear_clip_upload_id(node, boot, sample, out); return (int)strlen(out);}\n"
        "int w_init_idem(const char *d, const char *u, char *o, size_t c){"
        " return hear_clip_init_idempotency_key(d, u, o, c);}\n"
        "int w_complete_idem(const char *d, const char *u, const char *s, char *o, size_t c){"
        " return hear_clip_complete_idempotency_key(d, u, s, o, c);}\n"
        "int w_init_body(const char *d, const char *n, const char *b, uint32_t s,"
        " const char *bn, uint32_t cb, uint32_t ch, const char *src, const char *u,"
        " int64_t cap_us, char *o, size_t c){"
        " return hear_clip_init_body(d, n, b, s, bn, cb, ch, src, u, cap_us, o, c);}\n"
        "int w_complete_body(uint32_t cb, const char *s, char *o, size_t c){"
        " return hear_clip_complete_body(cb, s, o, c);}\n"
        "int w_chunk_path(const char *u, uint32_t i, char *o, size_t c){"
        " return hear_clip_chunk_path(u, i, o, c);}\n"
        "int w_complete_path(const char *u, char *o, size_t c){"
        " return hear_clip_complete_path(u, o, c);}\n"
        "void w_sha(const uint8_t *d, size_t n, char *o){ hear_sha256_hex_of(d, n, o); }\n"
        "const char *w_str(int i){ switch(i){"
        " case 0: return HEAR_CLIP_INIT_PATH; case 1: return HEAR_CLIP_INIT_MEDIA_TYPE;"
        " case 2: return HEAR_CLIP_CHUNK_MEDIA_TYPE; case 3: return HEAR_CLIP_COMPLETE_MEDIA_TYPE;"
        " case 4: return HEAR_CLIP_CHUNK_DIGEST_HEADER; case 5: return HEAR_CLIP_UPLOAD_SOURCE_RING;"
        " } return \"\"; }\n"
        "uint32_t w_chunk_bytes(void){ return HEAR_CLIP_CHUNK_BYTES; }\n"))
    lib.w_str.restype = ctypes.c_char_p
    lib.w_chunk_bytes.restype = ctypes.c_uint32
    return lib


@pytest.fixture(scope="module")
def spoolfw():
    hdr = ROOT / "firmware" / "hear_node" / "spool_push.h"
    lib = _build("spool", '#include "%s"\n' % hdr + (
        "int w_batch(uint32_t seq0, uint32_t n_items, char *body, size_t cap, char *key){"
        " uint8_t recs[8192]; size_t off = 0; char js[1024];"
        " for (uint32_t i = 0; i < n_items; i++) {"
        "  hear_push_event_t ev = {"
        "  .device_id=\"nyquist\", .node_class=\"xiao-s3-pps\", .fw_version=\"test-fw\","
        "  .uptime_s=12345 + i, .event_type=\"detection_batch_ready\", .event_seq=seq0 + i,"
        "  .time_valid=1, .utc_us=1789256584000000LL + i, .clock_state=\"LOCKED\","
        "  .sync_sigma_ns=41000, .anchor_age_us=250000, .boot_epoch_us=1789244239000000LL,"
        "  .boot_id=\"0011223344556677\", .discontinuity_flags=0,"
        "  .clip_basename=\"\", .dets_rows_written=seq0 + i, .batch_rows=3};"
        "  int w = hear_spool_event_record_encode(&ev, seq0 + i, js, sizeof js,"
        "                                         recs + off, sizeof recs - off);"
        "  if (w <= 0) return -1; off += (size_t)w; }"
        " uint32_t seqs[8]; hear_spool_batch_plan_t plan; memset(&plan, 0, sizeof plan);"
        " int n = hear_spool_build_batch_from_records(recs, off, \"nyquist\","
        "   \"0011223344556677\", 1789244239000000LL, \"\\\"2026-12-16T12:00:00Z\\\"\", 7,"
        "   0, body, cap, seqs, 8, &plan);"
        " if (n > 0) memcpy(key, plan.idempotency_key, sizeof plan.idempotency_key);"
        " return n; }\n"
        "int w_spool(uint32_t batch_seq, uint32_t rec_seq, char *body, size_t cap, char *key){"
        " uint8_t rec[2048]; char js[1024];"
        " hear_push_event_t ev = {"
        "  .device_id=\"kasami\", .node_class=\"esp32s3-i2s-gps\", .fw_version=\"test-fw\","
        "  .uptime_s=100 + rec_seq, .event_type=\"detection_batch_ready\", .event_seq=rec_seq,"
        "  .time_valid=1, .utc_us=1789256584000000LL + rec_seq, .clock_state=\"LOCKED\","
        "  .sync_sigma_ns=41000, .anchor_age_us=250000, .boot_epoch_us=1789244239000000LL,"
        "  .boot_id=\"0011223344556677\", .discontinuity_flags=0,"
        "  .clip_basename=\"\", .dets_rows_written=rec_seq, .batch_rows=3};"
        " int w = hear_spool_event_record_encode(&ev, rec_seq, js, sizeof js, rec, sizeof rec);"
        " if (w <= 0) return -1;"
        " uint32_t seqs[1]; hear_spool_batch_plan_t plan; memset(&plan, 0, sizeof plan);"
        " int n = hear_spool_build_batch_from_records(rec, (size_t)w, \"kasami\","
        "   \"0011223344556677\", 1789244239000000LL, \"\\\"2026-12-17T12:00:00Z\\\"\", batch_seq,"
        "   0, body, cap, seqs, 1, &plan);"
        " if (n > 0) memcpy(key, plan.idempotency_key, sizeof plan.idempotency_key);"
        " return n; }\n"
        "int w_health(int with_health, int sd, uint32_t seq, uint32_t up, char *body, size_t cap,"
        " char *key, size_t key_cap){"
        " hear_push_heartbeat_t hb; memset(&hb, 0, sizeof hb);"
        " hb.device_id=\"kasami\"; hb.node_class=\"esp32s3-i2s-gps\"; hb.fw_version=\"test-fw\";"
        " hb.uptime_s=up; hb.gps_fix=3; hb.time_valid=1;"
        " hb.utc_us=1789256584000000LL + (int64_t)up * 1000000LL;"
        " hb.clock_state=\"LOCKED\"; hb.sync_sigma_ns=41000; hb.anchor_age_us=250000;"
        " hb.boot_epoch_us=1789244239000000LL; hb.boot_id=\"0011223344556677\";"
        " hb.wifi_has_rssi=1; hb.wifi_rssi_dbm=-61;"
        " if (with_health) { hb.health.present=1; hb.health.sd=sd; hb.health.drop_s=43;"
        "  hb.health.drop_samples=112256; hb.health.heap_free=89852; hb.health.heap_min=25576;"
        "  hb.health.loop_max_ms=453; hb.health.gps_sats=9; }"
        " return hear_spool_build_health_batch(&hb, \"\\\"2026-12-17T12:00:00Z\\\"\", seq, 0,"
        "   body, cap, key, key_cap); }\n"
        "const char *w_str(int i){ switch(i){ case 0: return HEAR_SPOOL_BATCH_PATH;"
        " case 1: return HEAR_SPOOL_BATCH_MEDIA_TYPE; case 2: return HEAR_SPOOL_RECEIPT_MEDIA_TYPE;"
        " } return \"\"; }\n"))
    lib.w_str.restype = ctypes.c_char_p
    return lib


def _s(fn, *args, cap=512) -> str:
    out = ctypes.create_string_buffer(cap)
    n = fn(*args, out, len(out))
    assert n > 0
    return out.value[:n].decode()


# --------------------------------------------------------------- the node's HTTP, byte for byte

def _send(addr, raw: bytes) -> tuple[int, dict]:
    with socket.create_connection(addr, timeout=10) as sock:
        sock.sendall(raw)
        chunks = []
        while True:
            got = sock.recv(65536)
            if not got:
                break
            chunks.append(got)
    resp = b"".join(chunks)
    head, _, body = resp.partition(b"\r\n\r\n")
    status = int(head.split(b"\r\n", 1)[0][9:12])
    if head.lower().find(b"json") < 0:
        return status, {}
    return status, json.loads(body)


def _clip_request(addr, method, path, content_type, body: bytes, *, idem=None, digest=None,
                  digest_header="X-Hear-Chunk-SHA256", token=TOKEN):
    head = ("%s %s HTTP/1.1\r\nHost: %s:%u\r\nContent-Type: %s\r\nConnection: close\r\n"
            "Authorization: Bearer %s\r\n" % (method, path, addr[0], addr[1], content_type, token))
    if idem:
        head += "Idempotency-Key: %s\r\n" % idem
    if digest:
        head += "%s: %s\r\n" % (digest_header, digest)
    head += "Content-Length: %u\r\n\r\n" % len(body)
    return _send(addr, head.encode() + body)


class FwClip:
    """One clip pushed the way clip_push_step() pushes it: init, PUT per chunk, complete."""

    def __init__(self, fw, sample: int, wav: bytes, captured_utc_us: int = 0):
        self.fw, self.wav = fw, wav
        self.basename = "%s-%s-%010d.wav" % (NODE, BOOT, sample)
        out = ctypes.create_string_buffer(64)
        fw.w_upload_id(NODE.encode(), BOOT.encode(), sample, out)
        self.upload_id = out.value.decode()
        self.init_body = _s(fw.w_init_body, NODE.encode(), NODE.encode(), BOOT.encode(), sample,
                            self.basename.encode(), len(wav), fw.w_chunk_bytes(),
                            fw.w_str(5), self.upload_id.encode(),
                            ctypes.c_int64(captured_utc_us)).encode()
        self.init_idem = _s(fw.w_init_idem, NODE.encode(), self.upload_id.encode(), cap=160)
        sha = ctypes.create_string_buffer(65)
        fw.w_sha((ctypes.c_uint8 * len(wav)).from_buffer_copy(wav), len(wav), sha)
        self.sha = sha.value.decode()

    def init(self, addr):
        return _clip_request(addr, "POST", self.fw.w_str(0).decode(), self.fw.w_str(1).decode(),
                             self.init_body, idem=self.init_idem)

    def chunks_and_complete(self, addr):
        step = int(self.fw.w_chunk_bytes())
        for idx, off in enumerate(range(0, len(self.wav), step)):
            chunk = self.wav[off:off + step]
            sha = ctypes.create_string_buffer(65)
            self.fw.w_sha((ctypes.c_uint8 * len(chunk)).from_buffer_copy(chunk), len(chunk), sha)
            status, body = _clip_request(
                addr, "PUT", _s(self.fw.w_chunk_path, self.upload_id.encode(), idx, cap=96),
                self.fw.w_str(2).decode(), chunk, digest=sha.value.decode(),
                digest_header=self.fw.w_str(4).decode())
            assert status == 200, body
        done = _s(self.fw.w_complete_body, len(self.wav), self.sha.encode()).encode()
        idem = _s(self.fw.w_complete_idem, NODE.encode(), self.upload_id.encode(),
                  self.sha.encode(), cap=160)
        return _clip_request(addr, "POST", _s(self.fw.w_complete_path, self.upload_id.encode(),
                                              cap=96),
                             self.fw.w_str(3).decode(), done, idem=idem)


# --------------------------------------------------------------- the receiver as box2 runs it

def _credentials(tmp_path) -> str:
    path = tmp_path / "credentials.json"
    path.write_text(json.dumps({"credentials": [{
        "principal_id": "fleet:hear", "site_id": SITE, "scope": "site",
        "permissions": ["ingest:write", "clip:write"], "key_id": "k-test",
        "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest()}]}), encoding="utf-8")
    return str(path)


def _adapter(tmp_path, **kw):
    durable = HR.make_durable_store("sqlite", str(tmp_path / "rx.sqlite3"))
    return HR.BatchIngestAdapter(
        durable, HR.BatchCredentialStore.from_file(_credentials(tmp_path)),
        raw_root=str(tmp_path / "raw"), pool_root=str(tmp_path / "pool"),
        adapter_version="test", **kw)


@contextmanager
def box2_server(adapter, **kw):
    store = HR.HeartbeatReceiverStore(HR._NoCacheClient(), redis_target="none",
                                      durable_store=adapter.durable_store)
    server = HR.create_server("127.0.0.1", 0, store, batch_adapter=adapter,
                              socket_timeout_s=5.0, legacy_routes=False, loopback_only=True,
                              **kw)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) \
        if root.exists() else []


def _noise_clip() -> bytes:
    # 5 s at 48 kHz, 16-bit mono: 480044 B, exactly the firmware's nominal clip (15 chunks).
    return SIG.wav_bytes(SIG.gaussian_noise(seconds=5.0, fs=48000), fs=48000)


def _speech_clip() -> bytes:
    return SIG.wav_bytes(SIG.speech_like_48k(seconds=5.0), fs=48000)


def test_the_framing_is_still_the_firmwares():
    src = INO.read_text(encoding="utf-8")
    assert CLIP_FRAME_SRC in src
    assert BATCH_FRAME_SRC in src
    assert '"Idempotency-Key: %s\\r\\n", idem_key' in src


# --------------------------------------------------------------- clips: the speech gate

def test_firmware_clip_without_voice_is_stored(tmp_path, clipfw):
    wav = _noise_clip()
    assert len(wav) == CU.NOMINAL_CLIP_BYTES == 480044
    clip = FwClip(clipfw, 240479160, wav)
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        assert clip.init(addr) == (201, {
            "upload_schema_version": 1, "upload_id": clip.upload_id, "state": "open",
            "chunk_bytes": 32768, "expected_chunks": 15, "received_chunks": 0,
            "received_bytes": 0})
        status, body = clip.chunks_and_complete(addr)
    assert status == 200
    assert body["state"] == "promoted"
    assert body["pool_path"] == "clips/unanchored/nyquist/" + clip.basename
    assert (tmp_path / "pool" / body["pool_path"]).read_bytes() == wav
    assert _files(tmp_path / "raw" / "clip_uploads") == []
    assert adapter.promoter.counters["clip_promoted"] == 1
    assert adapter.promoter.counters["clip_purged_speech"] == 0


def test_firmware_clip_with_voice_is_purged_not_stored(tmp_path, clipfw):
    clip = FwClip(clipfw, 240479161, _speech_clip())
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        assert clip.init(addr)[0] == 201
        status, body = clip.chunks_and_complete(addr)
    assert (status, body["state"], body["reason"]) == (200, "purged", "SPEECH_DETECTED")
    assert CL.audio_bytes(str(tmp_path / "pool")) == 0
    assert _files(tmp_path / "raw" / "clip_uploads") == []
    receipts = PP.read_receipts(str(tmp_path / "pool" / "clips" / PP.RECEIPT_NAME))
    assert [(r["clip_key"], r["audio_retained"], r["fail_closed_reason"]) for r in receipts] == [
        (clip.upload_id, False, None)]
    assert adapter.promoter.counters["clip_purged_speech"] == 1
    assert adapter.promoter.counters["clip_promoted"] == 0


def test_init_is_refused_while_the_required_silero_model_is_missing(tmp_path, clipfw,
                                                                     monkeypatch):
    monkeypatch.setenv("HEAR_SILERO_VAD_MODEL", str(tmp_path / "no-such-model.onnx"))
    clip = FwClip(clipfw, 240479162, _noise_clip())
    adapter = _adapter(tmp_path, vad_engine="silero")
    with box2_server(adapter) as addr:
        status, body = clip.init(addr)
    assert (status, body["code"], body["retryable"]) == (503, "speech_check_unavailable", True)
    assert adapter.promoter.counters["clip_refused_speech_check_unavailable"] == 1
    assert _files(tmp_path / "raw") == []
    assert adapter.privacy_health()["speech_check"]["engine"] is None


def test_init_is_accepted_when_the_speech_check_loads(tmp_path, clipfw):
    loads = []

    def loader(engine):
        loads.append(engine)
        return PP.BandEnergyVAD()

    clip = FwClip(clipfw, 240479162, _noise_clip())
    adapter = _adapter(tmp_path, vad_engine="silero", vad_loader=loader)
    with box2_server(adapter) as addr:
        assert clip.init(addr)[0] == 201
    assert loads == ["silero"]
    assert adapter.promoter.counters["clip_refused_speech_check_unavailable"] == 0


def _batch_with_clip(wav, sample: int) -> bytes:
    """A legacy batch carrying one clip item; `wav=None` leaves the audio field out."""
    basename = "%s-%s-%010d.wav" % (NODE, BOOT, sample)
    return json.dumps({
        "batch_schema_version": 1, "batch_id": "%s-%s-%d" % (NODE, BOOT, sample),
        "device_id": NODE, "sent_at": "2026-12-16T12:00:00Z",
        "producer": {"boot_id": "0011223344556677", "boot_epoch_us": 1789244239000000,
                     "batch_sequence": 1, "spool_backlog": 0},
        "messages": [{"schema": "hear.event.v1", "device_id": NODE, "node_class": "xiao-s3-pps",
                      "fw": "test-fw", "uptime_s": 10, "event": "clip_ready", "seq": sample,
                      "clip": "/clips/" + basename,
                      **({} if wav is None else
                         {"wav_b64": base64.b64encode(wav).decode("ascii")})}],
    }).encode()


def _persisted(adapter, envelope) -> str:
    adapter.durable_store.batch_persist_event(
        "ev-1", SITE, NODE, "node-http", "clip", None, "2026-12-16T12:00:00Z", True, None,
        json.dumps(adapter.promoter.redact_audio_fields(envelope)), "b-1", 0, "fleet:hear",
        "site", "k-test")
    return "ev-1"


def test_speech_check_lost_after_init_purges_instead_of_storing(tmp_path, monkeypatch):
    """The promoter, not the route: a clip reaching scoring with no detector is destroyed and
    receipted `vad_inference_error`, exactly like any other detector fault."""
    monkeypatch.setenv("HEAR_SILERO_VAD_MODEL", str(tmp_path / "no-such-model.onnx"))
    adapter = _adapter(tmp_path, vad_engine="silero")
    store = adapter.durable_store
    envelope = {"kind": "clip", "device_id": NODE, "observed_at": None,
                "clock": {"valid": False},
                "payload": {"clip": "/clips/%s-%s-%010d.wav" % (NODE, BOOT, 7),
                            "wav_b64": base64.b64encode(_noise_clip()).decode("ascii")}}
    got = adapter.promoter.ensure(store, _persisted(adapter, envelope), envelope)
    assert (got.state, got.reason) == ("purged", "vad_inference_error")
    receipts = PP.read_receipts(str(tmp_path / "pool" / "clips" / PP.RECEIPT_NAME))
    assert [(r["vad_engine"], r["fail_closed_reason"], r["audio_retained"]) for r in receipts] \
        == [("unavailable:silero", "vad_inference_error", False)]
    assert CL.audio_bytes(str(tmp_path / "pool")) == 0
    assert adapter.promoter.counters["clip_purged_speech_check_unavailable"] == 1


def test_same_clip_with_a_working_check_is_promoted(tmp_path):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    envelope = {"kind": "clip", "device_id": NODE, "observed_at": None,
                "clock": {"valid": False},
                "payload": {"clip": "/clips/%s-%s-%010d.wav" % (NODE, BOOT, 7),
                            "wav_b64": base64.b64encode(_noise_clip()).decode("ascii")}}
    got = adapter.promoter.ensure(adapter.durable_store, _persisted(adapter, envelope), envelope)
    assert (got.state, got.pool_path) == ("promoted", "clips/unanchored/nyquist/"
                                          "nyquist-00002a9f13c0-0000000007.wav")
    assert adapter.promoter.counters["clip_purged_speech_check_unavailable"] == 0


# --------------------------------------------------------------- the 24 h expiry

def _upload(tmp_path, clipfw, sample, captured_utc_us=0):
    """One firmware-framed upload into a real receiver; (pool file, complete body)."""
    clip = FwClip(clipfw, sample, _noise_clip(), captured_utc_us=captured_utc_us)
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        assert clip.init(addr)[0] == 201
        status, body = clip.chunks_and_complete(addr)
    assert (status, body["state"]) == (200, "promoted")
    return tmp_path / "pool" / body["pool_path"], body


def _sweep(tmp_path):
    return AG.AudioRetention(pool_root=str(tmp_path / "pool"), raw_trees=[]).sweep_now()


def test_a_clip_uploaded_with_its_capture_time_is_aged_from_capture(tmp_path, clipfw):
    """Owner rule: 24 h from capture. A card clip captured 25 h ago is past it on arrival."""
    captured_s = int(time.time()) - 25 * 3600
    path, _ = _upload(tmp_path, clipfw, 240479170, captured_utc_us=captured_s * 1_000_000)
    assert path.stat().st_mtime == captured_s
    got = _sweep(tmp_path)
    assert (got["files_deleted"], got["failed"], path.exists()) == (1, 0, False)


def test_twin_a_clip_uploaded_without_a_capture_time_is_aged_from_arrival(tmp_path, clipfw):
    before = time.time()
    path, _ = _upload(tmp_path, clipfw, 240479171)
    assert before - 1 <= path.stat().st_mtime <= time.time() + 1
    got = _sweep(tmp_path)
    assert (got["files_deleted"], got["failed"], path.exists()) == (0, 0, True)


def test_a_reinit_with_a_different_capture_time_keeps_the_first(tmp_path, clipfw):
    """A card clip's stamp can be re-derived between attempts: that is the same upload, not a
    conflict, and the first capture time stored is the one the clip is aged from."""
    first = FwClip(clipfw, 240479173, _noise_clip(), captured_utc_us=1797000000000000)
    other = FwClip(clipfw, 240479173, _noise_clip(), captured_utc_us=1797000001000000)
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        assert first.init(addr)[0] == 201
        assert other.init(addr)[0] == 200
        status, body = other.chunks_and_complete(addr)
    assert (status, body["state"]) == (200, "promoted")
    assert (tmp_path / "pool" / body["pool_path"]).stat().st_mtime == 1797000000.0


def test_a_reinit_brings_a_capture_time_an_upload_did_not_have(tmp_path, clipfw):
    first = FwClip(clipfw, 240479175, _noise_clip())
    later = FwClip(clipfw, 240479175, _noise_clip(), captured_utc_us=1797000002000000)
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        assert first.init(addr)[0] == 201
        assert later.init(addr)[0] == 200
        status, body = first.chunks_and_complete(addr)
    assert (status, body["state"]) == (200, "promoted")
    assert (tmp_path / "pool" / body["pool_path"]).stat().st_mtime == 1797000002.0


def test_twin_a_reinit_with_different_identity_is_still_an_idempotency_conflict(tmp_path,
                                                                                 clipfw):
    clip = FwClip(clipfw, 240479176, _noise_clip(), captured_utc_us=1797000000000000)
    init = json.loads(clip.init_body)
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        assert clip.init(addr)[0] == 201
        status, body = _clip_request(addr, "POST", clipfw.w_str(0).decode(),
                                     clipfw.w_str(1).decode(),
                                     json.dumps(dict(init, upload_source="sd")).encode(),
                                     idem=clip.init_idem)
    assert (status, body["code"]) == (409, "idempotency_conflict")


def _init_with(tmp_path, clipfw, sample, captured):
    clip = FwClip(clipfw, sample, _noise_clip())
    init = json.loads(clip.init_body)
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        return _clip_request(addr, "POST", clipfw.w_str(0).decode(), clipfw.w_str(1).decode(),
                             json.dumps(dict(init, captured_utc_us=captured)).encode(),
                             idem=clip.init_idem)


def test_an_init_with_a_malformed_capture_time_is_refused(tmp_path, clipfw):
    bad = _init_with(tmp_path / "bad", clipfw, 240479174, -5)
    good = _init_with(tmp_path / "good", clipfw, 240479174, 5)
    assert (bad[0], bad[1]["code"]) == (422, "captured_utc_invalid")
    assert good[0] == 201


@pytest.mark.parametrize("captured", [10 ** 18 + 1, 10 ** 400])
def test_a_capture_time_past_any_real_time_is_refused_at_init(tmp_path, clipfw, captured):
    status, body = _init_with(tmp_path, clipfw, 240479177, captured)
    assert (status, body["code"]) == (422, "captured_utc_invalid")


def test_a_capture_time_beyond_clock_skew_ahead_is_refused_at_init(tmp_path, clipfw):
    status, body = _init_with(tmp_path, clipfw, 240479178,
                              int((time.time() + CU.CAPTURED_FUTURE_SLACK_S + 60) * 1e6))
    assert (status, body["code"]) == (422, "captured_utc_invalid")


def test_twin_a_capture_time_within_clock_skew_is_accepted_and_clamped(tmp_path, clipfw):
    before = time.time()
    path, _ = _upload(tmp_path, clipfw, 240479179,
                      captured_utc_us=int((before + CU.CAPTURED_FUTURE_SLACK_S - 60) * 1e6))
    assert before <= path.stat().st_mtime <= time.time()


def test_a_batch_clip_with_an_anchored_observed_at_is_aged_from_it(tmp_path):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    envelope = {"kind": "clip", "device_id": NODE, "observed_at": "2026-12-10T00:00:00Z",
                "clock": {"valid": True},
                "payload": {"clip": "/clips/%s-%s-%010d.wav" % (NODE, BOOT, 8),
                            "wav_b64": base64.b64encode(_noise_clip()).decode("ascii")}}
    got = adapter.promoter.ensure(adapter.durable_store, _persisted(adapter, envelope), envelope)
    assert (got.state, got.pool_path) == ("promoted", "clips/2026-12-10/nyquist/"
                                          "nyquist-00002a9f13c0-0000000008.wav")
    assert (tmp_path / "pool" / got.pool_path).stat().st_mtime == 1796860800.0


def test_twin_a_batch_clip_without_a_valid_clock_is_aged_from_arrival(tmp_path):
    before = time.time()
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    envelope = {"kind": "clip", "device_id": NODE, "observed_at": "2026-12-10T00:00:00Z",
                "clock": {"valid": False},
                "payload": {"clip": "/clips/%s-%s-%010d.wav" % (NODE, BOOT, 9),
                            "wav_b64": base64.b64encode(_noise_clip()).decode("ascii")}}
    got = adapter.promoter.ensure(adapter.durable_store, _persisted(adapter, envelope), envelope)
    assert got.pool_path == "clips/unanchored/nyquist/nyquist-00002a9f13c0-0000000009.wav"
    assert before - 1 <= (tmp_path / "pool" / got.pool_path).stat().st_mtime <= time.time() + 1


def test_expiry_deletes_audio_older_than_24h_and_keeps_younger(tmp_path):
    now = 1_800_000_000.0
    pool = tmp_path / "pool"
    old = pool / "clips" / "unanchored" / NODE / "nyquist-00002a9f13c0-0000000001.wav"
    young = pool / "clips" / "unanchored" / NODE / "nyquist-00002a9f13c0-0000000002.wav"
    stage = tmp_path / "raw" / "clip_uploads" / SITE / NODE / ("a" * 32) / "0000.chunk"
    for p in (old, young, stage):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"RIFF" + b"\0" * 96)
    os.utime(old, (now - 86401, now - 86401))
    os.utime(stage, (now - 86401, now - 86401))
    os.utime(young, (now - 3600, now - 3600))
    guard = AG.AudioRetention(pool_root=str(pool),
                              raw_trees=[str(tmp_path / "raw" / "clip_uploads")],
                              clock=lambda: now)
    got = guard.sweep_now()
    assert (got["files_deleted"], got["failed"], got["bytes_remaining"]) == (2, 0, 100)
    assert (old.exists(), young.exists(), stage.exists()) == (False, True, False)
    assert guard.refusal(now) is None


def test_expiry_longer_than_24h_is_refused_as_configuration():
    # A file lives up to one sweep interval past max age, so the two together are the ceiling.
    with pytest.raises(ValueError, match=r"audio max age \+ sweep interval must be in "
                                         r"\(0, 86400\] seconds, got 86101.0 \+ 300.0"):
        AG.AudioRetention(pool_root="/nonexistent", raw_trees=[], max_age_s=86101,
                          interval_s=300)
    assert AG.AudioRetention(pool_root="/nonexistent", raw_trees=[], max_age_s=86100,
                             interval_s=300).max_age_s == 86100.0
    assert AG.AudioRetention(pool_root="/nonexistent", raw_trees=[]).max_age_s == 86100.0


def test_init_is_refused_once_the_sweep_is_stale(tmp_path, clipfw):
    now = [1_800_000_000.0]
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), audio_sweep_interval_s=300,
                       retention_clock=lambda: now[0])
    clip = FwClip(clipfw, 240479163, _noise_clip())
    now[0] += 601                                        # two intervals and a second, no sweep
    with box2_server(adapter) as addr:
        status, body = clip.init(addr)
    assert (status, body["code"]) == (503, "audio_retention_unavailable")
    assert adapter.promoter.counters["clip_refused_audio_retention"] == 1
    assert _files(tmp_path / "raw") == []


def test_init_is_accepted_while_the_sweep_is_fresh(tmp_path, clipfw):
    now = [1_800_000_000.0]
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), audio_sweep_interval_s=300,
                       retention_clock=lambda: now[0])
    clip = FwClip(clipfw, 240479163, _noise_clip())
    now[0] += 599
    with box2_server(adapter) as addr:
        assert clip.init(addr)[0] == 201
    assert adapter.promoter.counters["clip_refused_audio_retention"] == 0


def test_a_file_the_sweep_cannot_delete_closes_the_gate(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    now = 1_800_000_000.0
    locked = tmp_path / "raw" / "clip_uploads" / "locked"
    locked.mkdir(parents=True)
    f = locked / "0000.chunk"
    f.write_bytes(b"x" * 10)
    os.utime(f, (now - 90000, now - 90000))
    locked.chmod(0o500)
    try:
        guard = AG.AudioRetention(pool_root=str(tmp_path / "pool"),
                                  raw_trees=[str(tmp_path / "raw" / "clip_uploads")],
                                  clock=lambda: now)
        got = guard.sweep_now()
    finally:
        locked.chmod(0o700)
    assert (got["failed"], f.exists()) == (1, True)
    assert guard.refusal(now) == "audio_retention_unavailable"
    assert guard.sweep_now()["failed"] == 0                       # twin: deletable now
    assert (f.exists(), guard.refusal(now)) == (False, None)


def test_audio_cap_closes_the_gate_and_reopens_under_it(tmp_path):
    pool = tmp_path / "pool"
    wav = pool / "clips" / "unanchored" / NODE / "nyquist-00002a9f13c0-0000000001.wav"
    wav.parent.mkdir(parents=True)
    wav.write_bytes(b"\0" * 1000)
    full = AG.AudioRetention(pool_root=str(pool), raw_trees=[], audio_cap_bytes=1000)
    full.sweep_now()
    assert full.refusal() == "audio_quota_full"
    roomy = AG.AudioRetention(pool_root=str(pool), raw_trees=[], audio_cap_bytes=1001)
    roomy.sweep_now()
    assert roomy.refusal() is None


# --------------------------------------------------------------- batches (spooled records)

def _post_batch(addr, body: bytes, key: str, fw) -> tuple[int, dict]:
    head = ("POST %s HTTP/1.1\r\nHost: %s:%u\r\nContent-Type: %s\r\nAccept: %s\r\n"
            "Connection: close\r\nAuthorization: Bearer %s\r\nIdempotency-Key: %s\r\n"
            "Content-Length: %u\r\n\r\n" % (fw.w_str(0).decode(), addr[0], addr[1],
                                            fw.w_str(1).decode(), fw.w_str(2).decode(), TOKEN,
                                            key, len(body)))
    return _send(addr, head.encode() + body)


def test_firmware_spool_batch_is_acknowledged(tmp_path, spoolfw):
    body = ctypes.create_string_buffer(8192)
    key = ctypes.create_string_buffer(128)
    n = spoolfw.w_batch(41, 3, body, len(body), key)
    assert n > 0
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), batch_audio="refuse")
    with box2_server(adapter) as addr:
        status, receipt = _post_batch(addr, body.raw[:n], key.value.decode(), spoolfw)
        again = _post_batch(addr, body.raw[:n], key.value.decode(), spoolfw)
    assert status == 200, receipt
    assert receipt["batch_id"] == "nyquist-0011223344556677-7"
    assert [r["status"] for r in receipt["results"]] == ["accepted", "accepted", "accepted"]
    assert receipt["ack_through_index"] == 2
    assert again == (200, receipt)                       # the idempotent replay a retry gets


def test_batch_carrying_audio_is_refused_and_nothing_is_kept(tmp_path, spoolfw):
    small = SIG.wav_bytes(SIG.gaussian_noise(seconds=0.05, fs=48000), fs=48000)
    raw = _batch_with_clip(small, 9)
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), batch_audio="refuse")
    with box2_server(adapter) as addr:
        status, body = _post_batch(addr, raw, "nyquist.audio.9", spoolfw)
    assert (status, body["code"]) == (422, "audio_not_accepted")
    assert _files(tmp_path / "raw") == []
    assert adapter.promoter.counters["batch_refused_audio"] == 1


def test_batch_without_audio_passes_the_audio_check(tmp_path, spoolfw):
    raw = _batch_with_clip(None, 9)
    assert b"wav_b64" not in raw
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), batch_audio="refuse")
    with box2_server(adapter) as addr:
        status, body = _post_batch(addr, raw, "nyquist.audio.9", spoolfw)
    # Past the audio check, the frame reaches validation: the made-up item kind is refused
    # per item, and the frame itself is acknowledged.
    assert (status, body["counts"]["refused"], body["results"][0]["reasons"]) == (
        200, 1, ["item_unrecognized"])
    assert adapter.promoter.counters["batch_refused_audio"] == 0


# --------------------------------------------------------------- process guards

def test_legacy_redis_routes_are_off_with_cache_none(tmp_path):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        body = b'{"device_id":"nyquist"}'
        status, _ = _send(addr, b"POST /api/hear/heartbeat HTTP/1.1\r\nHost: x\r\n"
                                b"Content-Type: application/json\r\nConnection: close\r\n"
                                b"Content-Length: %d\r\n\r\n" % len(body) + body)
        health_status, health = _send(addr, b"GET /healthz HTTP/1.1\r\nHost: x\r\n"
                                            b"Connection: close\r\n\r\n")
    assert status == 404
    assert (health_status, health["redis_target"]) == (200, "none")
    assert health["privacy"]["audio_retention"]["max_age_s"] == 86100.0


def test_loopback_only_refuses_a_public_bind(tmp_path):
    store = HR.HeartbeatReceiverStore(HR._NoCacheClient(), redis_target="none")
    with pytest.raises(ValueError, match=r"--loopback-only: refusing to bind '0.0.0.0'"):
        HR.create_server("0.0.0.0", 0, store, loopback_only=True)
    server = HR.create_server("127.0.0.1", 0, store, loopback_only=True)
    try:
        assert server.server_address[0] == "127.0.0.1"
    finally:
        server.server_close()


def test_rss_watchdog_fires_over_the_cap_only():
    fired = []
    over = AG.RssWatchdog(512, read_kib=lambda: 600 * 1024, on_exceed=fired.append)
    assert over.check() is False
    assert fired == [614400]
    under = AG.RssWatchdog(1024, read_kib=lambda: 600 * 1024, on_exceed=fired.append)
    assert under.check() is True
    assert fired == [614400]


def test_metrics_export_the_privacy_counters(tmp_path, clipfw):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        clip = FwClip(clipfw, 240479164, _speech_clip())
        clip.init(addr)
        clip.chunks_and_complete(addr)
        with socket.create_connection(addr, timeout=5) as sock:
            sock.sendall(b"GET /metrics HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            text = b""
            while True:
                got = sock.recv(65536)
                if not got:
                    break
                text += got
    lines = text.decode().splitlines()
    assert 'hear_rx_privacy_total{outcome="clip_purged_speech"} 1' in lines
    assert 'hear_rx_privacy_total{outcome="clip_promoted"} 0' in lines
    assert "hear_rx_clip_gate_open 1" in lines


# --------------------------------------------------------------- the credential file builder

def _run_credentials(token: str):
    return subprocess.run([sys.executable, str(ROOT / "tools" / "hear_rx_credentials.py"),
                           "--site", SITE], input=token, capture_output=True, text=True)


def test_credentials_file_authenticates_the_token_and_never_prints_it(tmp_path):
    got = _run_credentials(TOKEN + "\n")
    assert got.returncode == 0, got.stderr
    assert TOKEN not in got.stdout and TOKEN not in got.stderr
    assert got.stderr.strip() == ("hear_rx_credentials: token length %d, key_id ingest-api-key, "
                                  "site %s" % (len(TOKEN), SITE))
    path = tmp_path / "c.json"
    path.write_text(got.stdout, encoding="utf-8")
    cred = HR.BatchCredentialStore.from_file(str(path)).authenticate("Bearer " + TOKEN)
    assert (cred.site_id, cred.scope, cred.can_upload_clip) == (SITE, "site", True)


def test_credentials_file_rejects_a_different_token(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(_run_credentials(TOKEN).stdout, encoding="utf-8")
    store = HR.BatchCredentialStore.from_file(str(path))
    with pytest.raises(HR.ProblemDetailError, match="credential is missing, invalid or expired"):
        store.authenticate("Bearer " + TOKEN + "x")


def test_credentials_builder_refuses_an_empty_token():
    got = _run_credentials("  \n")
    assert got.returncode == 1
    assert "ValueError: empty token on stdin" in got.stderr


# --------------------------------------------------------------- the box2 rc scripts

BOX2 = ROOT / "deploy" / "box2"


@pytest.mark.parametrize("name", ["hear_rx", "hear_rx_tunnel", "hear_rx_install.sh",
                                  "hear_rx_rollback.sh", "hear_rx_sqlite3.sh"])
def test_box2_scripts_parse_as_posix_sh(name):
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("no sh on PATH")
    got = subprocess.run([sh, "-n", str(BOX2 / name)], capture_output=True, text=True)
    assert (got.returncode, got.stderr) == (0, "")


def _rc_receiver_args() -> list[str]:
    """The receiver arguments hear_rx passes, with its rc variables at their defaults."""
    import re
    import shlex
    src = (BOX2 / "hear_rx").read_text(encoding="utf-8")
    defaults = dict(re.findall(r"^: \$\{(hear_rx_\w+):=([^}]*)\}", src, re.M))
    block = src.split('"$hear_rx_app/tools/hear_heartbeat_receiver.py" \\\n', 1)[1]
    block = block.split("\n}\n", 1)[0].replace("\\\n", " ")
    expanded = re.sub(r"\$(\w+)", lambda m: defaults[m.group(1)], block.replace('"', ""))
    return shlex.split(expanded)


def test_rc_starts_the_receiver_fail_closed_on_loopback():
    args = HR.parse_args(_rc_receiver_args())
    assert (args.cache, args.loopback_only, args.bind, args.port) == ("none", True, "127.0.0.1",
                                                                       5051)
    assert (args.vad_engine, args.batch_audio) == ("silero", "refuse")
    assert (args.audio_max_age_s, args.audio_sweep_interval_s) == (86100.0, 300.0)
    assert (args.max_handlers, args.socket_timeout_s) == (16, 30.0)
    assert (args.audio_cap_bytes, args.max_rss_mb) == (268435456, 400)
    assert (args.durable_store, args.durable_replay_interval_s) == ("sqlite", 0.0)


def test_rc_services_are_disabled_by_default():
    for name in ("hear_rx", "hear_rx_tunnel"):
        assert ": ${%s_enable:=NO}" % name in (BOX2 / name).read_text(encoding="utf-8")
    # twin: the receiver's own parser default is the permissive k8s one, so the rc flags matter
    assert (HR.parse_args([]).vad_engine, HR.parse_args([]).loopback_only) == ("auto", False)


# --------------------------------------------------------------- review round 1 (#297)

def _send_headers(addr, raw: bytes, *, timeout=10.0) -> tuple[int, dict, dict, float]:
    """Send `raw`, read to EOF; (status, headers, json body or {}, seconds until EOF)."""
    import time as _t
    t0 = _t.monotonic()
    with socket.create_connection(addr, timeout=timeout) as sock:
        sock.sendall(raw)
        chunks = []
        while True:
            got = sock.recv(65536)
            if not got:
                break
            chunks.append(got)
    took = _t.monotonic() - t0
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
    parsed = json.loads(body) if "json" in headers.get("content-type", "") and body else {}
    return int(lines[0][9:12]), headers, parsed, took


def _batch_head(addr, length: int, *, token=TOKEN, extra="") -> bytes:
    return ("POST /v1/ingest/batches HTTP/1.1\r\nHost: %s:%u\r\n"
            "Content-Type: application/vnd.dama.ingest-batch.v1+json\r\nConnection: close\r\n"
            "Authorization: Bearer %s\r\nIdempotency-Key: nyquist.rv.1\r\n%s"
            "Content-Length: %u\r\n\r\n" % (addr[0], addr[1], token, extra, length)).encode()


def _all_files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)).replace(os.sep, "/")
                  for p in root.rglob("*") if p.is_file() or p.is_symlink())


def test_a_traversing_request_id_is_replaced_and_the_frame_stays_in_the_swept_tree(tmp_path):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), batch_audio="refuse")
    body = b'{"x":1}'
    with box2_server(adapter) as addr:
        status, headers, _, _ = _send_headers(addr, _batch_head(
            addr, len(body), extra="Content-Encoding: gzip\r\n"
                                   "X-Request-ID: x/../../../../escaped\r\n") + body)
        plain = _send_headers(addr, _batch_head(addr, len(body), extra="X-Request-ID: rq-77\r\n")
                              + body)
    assert status == 415
    assert headers["x-request-id"].startswith("req_") and len(headers["x-request-id"]) == 36
    outside = [f for f in _all_files(tmp_path)
               if not f.startswith("raw/raw/") and f not in ("rx.sqlite3", "credentials.json")
               and not f.startswith("rx.sqlite3-")]
    assert outside == []
    assert plain[1]["x-request-id"] == "rq-77"                        # twin: a plain id is kept


@pytest.mark.parametrize("batch_id,component", [
    ("../../../escaped", "h-" + hashlib.sha256(b"../../../escaped").hexdigest()[:32]),
    ("nyquist-0011223344556677-7", "nyquist-0011223344556677-7"),          # twin: plain kept
])
def test_raw_retention_names_cannot_leave_the_raw_tree(tmp_path, batch_id, component):
    rel = HR._retain_batch_bytes(str(tmp_path), SITE, NODE, batch_id, b"abc", suffix="json")
    assert rel == "raw/%s/%s/%s/%s-json" % (SITE, NODE, component,
                                            hashlib.sha256(b"abc").hexdigest())
    assert (tmp_path / rel).read_bytes() == b"abc"


def test_raw_retention_refuses_a_path_that_resolves_outside_the_raw_tree(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "root" / "raw").mkdir(parents=True)
    os.symlink(outside, tmp_path / "root" / "raw" / SITE)
    with pytest.raises(ValueError, match=r"raw retention path escapes .*root[/\\\\]raw"):
        HR._retain_batch_bytes(str(tmp_path / "root"), SITE, NODE, "b-1", b"abc",
                               suffix="json")
    assert _all_files(outside) == []
    # twin: another site, no symlink, is written
    assert HR._retain_batch_bytes(str(tmp_path / "root"), "site-2", NODE, "b-1", b"abc",
                                  suffix="json").startswith("raw/site-2/")


def _clip_envelope(wav: bytes, sample: int = 7) -> dict:
    return {"kind": "clip", "device_id": NODE, "observed_at": None, "clock": {"valid": False},
            "payload": {"clip": "/clips/%s-%s-%010d.wav" % (NODE, BOOT, sample),
                        "wav_b64": base64.b64encode(wav).decode("ascii")}}


def _anti_phase_stereo_speech() -> bytes:
    import numpy as np
    s = SIG.speech_like_48k(seconds=2.5)
    inter = np.empty(s.size * 2, dtype=float)
    inter[0::2], inter[1::2] = s, -s                      # channel mean is exactly zero
    return SIG.wav_bytes(inter, fs=48000, channels=2)


def _speech_after_the_data_chunk() -> bytes:
    noise = _noise_clip()
    return noise + SIG.wav_bytes(SIG.speech_like_48k(seconds=2.0), fs=48000)[44:]


@pytest.mark.parametrize("wav,why", [
    (_anti_phase_stereo_speech, "channels is 2"),
    (_speech_after_the_data_chunk, "riff_len is 480036"),
])
def test_audio_the_speech_check_would_not_hear_is_never_stored(tmp_path, caplog, wav, why):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    envelope = _clip_envelope(wav())
    got = adapter.promoter.ensure(adapter.durable_store, _persisted(adapter, envelope), envelope)
    assert (got.state, got.reason) == ("purged", "clip_not_canonical_wav")
    assert CL.audio_bytes(str(tmp_path / "pool")) == 0
    assert adapter.promoter.counters["clip_refused_not_canonical"] == 1
    assert why in caplog.text


def test_the_firmwares_measured_header_rate_is_scored_and_stored_byte_for_byte(tmp_path):
    import struct
    wav = bytearray(_noise_clip())
    wav[24:32] = struct.pack("<II", 48001, 96002)        # lrint(16000.4 * 3), as the node writes
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    envelope = _clip_envelope(bytes(wav))
    got = adapter.promoter.ensure(adapter.durable_store, _persisted(adapter, envelope), envelope)
    assert got.state == "promoted"
    assert (tmp_path / "pool" / got.pool_path).read_bytes() == bytes(wav)
    assert adapter.promoter.counters["clip_refused_not_canonical"] == 0


@pytest.mark.parametrize("subtree", ["raw", "clip_uploads"])
def test_the_adapter_sweeps_every_tree_that_can_hold_audio(tmp_path, subtree):
    now = 1_800_000_000.0
    aged = tmp_path / "raw" / subtree / SITE / NODE / "b-1" / "frame.json"
    young = aged.with_name("young.json")
    for f in (aged, young):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
    os.utime(aged, (now - 86101, now - 86101))
    os.utime(young, (now - 60, now - 60))
    _adapter(tmp_path, vad=PP.BandEnergyVAD(), retention_clock=lambda: now)
    assert (aged.exists(), young.exists()) == (False, True)


def test_a_stuck_wall_clock_cannot_extend_audio_life(tmp_path):
    # A wall clock stepped back by more than a minute is the future-mtime case below; one that
    # stops or crawls is caught here, by the monotonic age since the sweep first saw the file.
    wall, mono = [1_800_000_000.0], [5_000.0]
    f = tmp_path / "raw" / "raw" / "a.json"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"x")
    os.utime(f, (wall[0], wall[0]))
    guard = AG.AudioRetention(pool_root=str(tmp_path / "pool"),
                              raw_trees=[str(tmp_path / "raw" / "raw")],
                              max_age_s=3600, interval_s=300,
                              clock=lambda: wall[0], mono=lambda: mono[0])
    guard.sweep_now()                                     # first seen at mono 5000
    mono[0] += 3600                                       # an hour passes; the wall clock does not
    guard.sweep_now()
    assert f.exists()                                     # twin: exactly max age, kept
    mono[0] += 1
    guard.sweep_now()
    assert not f.exists()


def test_a_future_mtime_is_expired_at_once(tmp_path):
    now = 1_800_000_000.0
    f = tmp_path / "raw" / "raw" / "a.json"
    twin = f.with_name("b.json")
    f.parent.mkdir(parents=True)
    for p, t in ((f, now + 61), (twin, now + 59)):
        p.write_bytes(b"x")
        os.utime(p, (t, t))
    guard = AG.AudioRetention(pool_root=str(tmp_path / "pool"),
                              raw_trees=[str(tmp_path / "raw" / "raw")], clock=lambda: now)
    guard.sweep_now()
    assert (f.exists(), twin.exists()) == (False, True)


def test_sweep_staleness_ignores_a_wall_clock_jump(tmp_path):
    wall, mono = [1_800_000_000.0], [5_000.0]
    guard = AG.AudioRetention(pool_root=str(tmp_path / "pool"), raw_trees=[],
                              clock=lambda: wall[0], mono=lambda: mono[0])
    guard.sweep_now()
    wall[0] -= 10_000
    assert guard.refusal() is None
    mono[0] += 601
    assert guard.refusal() == "audio_retention_unavailable"


def test_a_failure_after_assembly_discards_the_staged_upload(tmp_path, clipfw, monkeypatch):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    calls = []

    def broken(store, event_id, envelope):
        calls.append(event_id)
        raise RuntimeError("disk vanished")
    monkeypatch.setattr(adapter.promoter, "ensure", broken)
    clip = FwClip(clipfw, 240479163, _noise_clip())
    with box2_server(adapter) as addr:
        assert clip.init(addr)[0] == 201
        status, body = clip.chunks_and_complete(addr)
    assert (status, body["code"], len(calls)) == (503, "clip_complete_failed", 1)
    assert _files(tmp_path / "raw" / "clip_uploads") == []
    assert adapter.promoter.counters["clip_discarded_on_error"] == 1


def test_an_unauthenticated_body_is_never_read(tmp_path, spoolfw):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        # headers promise 4000 B that never come: refused from the headers, at once
        status, _, body, took = _send_headers(addr, _batch_head(addr, 4000, token="wrong"))
        good = _post_batch(addr, b'{"x":1}', "nyquist.rv.2", spoolfw)
    assert (status, body["code"]) == (401, "credential_missing")
    assert took < 2.0
    assert (good[0], good[1]["code"]) == (400, "batch_schema_version_invalid")  # twin: read


def test_an_oversized_body_is_refused_from_its_header(tmp_path, clipfw):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    head = ("POST /v1/ingest/clips HTTP/1.1\r\nHost: x\r\nContent-Type: %s\r\n"
            "Connection: close\r\nAuthorization: Bearer %s\r\nIdempotency-Key: k-1\r\n"
            "Content-Length: %%u\r\n\r\n" % (clipfw.w_str(1).decode(), TOKEN))
    with box2_server(adapter) as addr:
        status, _, body, took = _send_headers(addr, (head % 100000).encode())
        small = _send_headers(addr, (head % 2).encode() + b"{}")
    assert (status, body["code"]) == (413, "payload_too_large")
    assert took < 2.0
    assert small[0] == 422                               # twin: within the cap, read and parsed


@pytest.mark.parametrize("max_handlers,want", [(1, 503), (2, 200)])
def test_connections_beyond_max_handlers_get_503(tmp_path, max_handlers, want):
    import time as _t
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter, max_handlers=max_handlers) as addr:
        idle = socket.create_connection(addr, timeout=10)   # holds one handler, sends nothing
        try:
            _t.sleep(0.3)
            status = _send_headers(addr, b"GET /healthz HTTP/1.1\r\nHost: x\r\n"
                                         b"Connection: close\r\n\r\n")[0]
        finally:
            idle.close()
    assert status == want


# --------------------------------------------------------------- the rc and rollback scripts

def _stub(bin_dir: Path, name: str, body: str) -> None:
    p = bin_dir / name
    p.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8", newline="\n")
    p.chmod(0o755)


def _run_rc(tmp_path, *, uid: str, snapshots: str = "", autosnap: str = "false"):
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("no sh on PATH")
    bin_dir, calls = tmp_path / "bin", tmp_path / "calls.log"
    bin_dir.mkdir()
    state = tmp_path / "state"
    _stub(bin_dir, "id", 'echo %s' % uid)
    _stub(bin_dir, "zfs", 'case "$*" in\n'
          ' "get -H -o value quota "*) echo 2G ;;\n'
          ' "get -H -o value mountpoint "*) echo "%s" ;;\n'
          ' "list -H -t snapshot "*) printf "%%s" "%s" ;;\n'
          ' "get -H -o value com.sun:auto-snapshot "*) echo %s ;;\nesac' % (state, snapshots,
                                                                             autosnap))
    _stub(bin_dir, "sha256", "echo 0")
    for name in ("install", "chown", "chmod", "ps"):
        _stub(bin_dir, name, "exit 0")
    _stub(bin_dir, "limits", 'echo "limits $*" >> "%s"' % calls)
    rcsubr = tmp_path / "rc.subr"
    rcsubr.write_text("load_rc_config() { :; }\nrun_rc_command() { hear_rx_start; }\n",
                      encoding="utf-8", newline="\n")
    script = tmp_path / "hear_rx"
    script.write_text((BOX2 / "hear_rx").read_text(encoding="utf-8")
                      .replace(". /etc/rc.subr", ". %s" % rcsubr), encoding="utf-8",
                      newline="\n")
    creds = tmp_path / "credentials.json"
    creds.write_text("{}", encoding="utf-8")
    env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]),
               hear_rx_state=str(state), hear_rx_credentials=str(creds),
               hear_rx_run=str(tmp_path), hear_rx_log=str(tmp_path / "log" / "rx.log"))
    got = subprocess.run([sh, str(script), "start"], capture_output=True, text=True, env=env,
                         timeout=30)
    return got.stdout, calls.read_text() if calls.exists() else ""


def test_rc_refuses_to_start_the_receiver_as_root(tmp_path):
    out, calls = _run_rc(tmp_path, uid="0")
    assert (out.strip(), calls) == ("refused: hearrx is root", "")


def test_rc_starts_the_receiver_as_an_unprivileged_user(tmp_path):
    out, calls = _run_rc(tmp_path, uid="1005")
    assert calls.startswith("limits -v 2560m daemon -f -H -r -R 5 -u hearrx -t hear_rx ")


def test_rc_caps_the_receiver_itself_not_only_its_supervisor(tmp_path):
    # daemon -u resets rlimits through the login class: box2 ran the receiver at vmemoryuse
    # infinity under a 2621440 KB supervisor. The cap must be in the command daemon runs.
    out, calls = _run_rc(tmp_path, uid="1005")
    child = calls.split(" -o %s " % (tmp_path / "log" / "rx.log"), 1)[1]
    assert child.startswith("limits -v 2560m env HEAR_SILERO_VAD_MODEL=")


@pytest.mark.parametrize("snapshots,autosnap", [("zroot/hear_rx@daily", "false"),
                                                ("", "-"), ("", "true")])
def test_rc_refuses_a_dataset_with_snapshots_or_auto_snapshot(tmp_path, snapshots, autosnap):
    out, calls = _run_rc(tmp_path, uid="1005", snapshots=snapshots, autosnap=autosnap)
    assert (out.strip(), calls) == (
        "refused: zroot/hear_rx has snapshots or auto-snapshot is not false", "")


def _run_rollback(tmp_path, *, dataset_tag: str, gecos_prefix: str, marker: bool):
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("no sh on PATH")
    bin_dir, calls = tmp_path / "bin", tmp_path / "calls.log"
    bin_dir.mkdir()
    for name in ("service", "sysrc"):
        _stub(bin_dir, name, "exit 0")
    _stub(bin_dir, "id", "exit 0")
    _stub(bin_dir, "zfs", 'case "$1" in\n list) exit 0 ;;\n get) echo "%s" ;;\n'
          ' *) echo "zfs $*" >> "%s" ;;\nesac' % (dataset_tag, calls))
    _stub(bin_dir, "pw", 'case "$1" in\n usershow) echo "$2:*:1005:1005::0:0:%s $2:/nonexistent:'
          '/usr/sbin/nologin" ;;\n *) echo "pw $*" >> "%s" ;;\nesac' % (gecos_prefix, calls))
    root = tmp_path / "root"
    opt = root / "opt" / "hear-rx"
    opt.mkdir(parents=True)
    if marker:
        (opt / ".dama-hear-rx-install").write_text("dama-hear-rx-install\n", encoding="utf-8")
    env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]), HEAR_RX_ROOT=str(root))
    got = subprocess.run([sh, str(BOX2 / "hear_rx_rollback.sh")], capture_output=True,
                         text=True, env=env, timeout=30)
    return got.stdout, (calls.read_text() if calls.exists() else ""), opt.exists()


def test_rollback_keeps_what_the_install_did_not_create(tmp_path):
    out, calls, opt_left = _run_rollback(tmp_path, dataset_tag="-", gecos_prefix="Someone",
                                         marker=False)
    assert (calls, opt_left) == ("", True)
    assert out.strip().endswith("4 item(s) kept as not ours")


def test_rollback_removes_what_the_install_created(tmp_path):
    out, calls, opt_left = _run_rollback(tmp_path, dataset_tag="dama-hear-rx-install",
                                         gecos_prefix="dama-hear-rx-install", marker=True)
    assert (calls, opt_left) == ("zfs destroy -r zroot/hear_rx\npw userdel hearrx\n"
                                 "pw userdel hearcf\n", False)
    assert out.strip().endswith("0 item(s) kept as not ours")


def test_a_rate_the_speech_check_does_not_read_is_never_stored(tmp_path, caplog):
    import struct
    wav = bytearray(_noise_clip())
    wav[24:32] = struct.pack("<II", 44100, 88200)
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    envelope = _clip_envelope(bytes(wav))
    got = adapter.promoter.ensure(adapter.durable_store, _persisted(adapter, envelope), envelope)
    assert (got.state, got.reason) == ("purged", "clip_not_canonical_wav")
    assert "rate 44100 Hz is not a clip rate (48000, 16000)" in caplog.text


@pytest.mark.parametrize("method,path,authed", [
    ("POST", "/v1/ingest/clips", (422, "upload_schema_version_unsupported")),
    ("PUT", "/v1/ingest/clips/%s/chunks/0" % ("a" * 32), (415, "unsupported_media_type")),
    ("POST", "/v1/ingest/clips/%s/complete" % ("a" * 32), (404, "upload_not_found")),
])
def test_unauthenticated_clip_bodies_are_never_read(tmp_path, method, path, authed):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    head = ("%s %s HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nConnection: close\r\n"
            "Authorization: Bearer %%s\r\nIdempotency-Key: k-1\r\nContent-Length: 4000\r\n\r\n"
            % (method, path))
    with box2_server(adapter) as addr:
        status, _, body, took = _send_headers(addr, (head % "wrong").encode())
        good = _send_headers(addr, (head % TOKEN).encode() + b"{" + b" " * 3998 + b"}")
    assert (status, body["code"]) == (401, "credential_missing")
    assert took < 2.0
    assert (good[0], good[2]["code"]) == authed          # twin: the right token gets read
    assert _files(tmp_path / "raw") == []


# --------------------------------------------------------------- review round 2 (#297)

def _with_field(wav: bytes, offset: int, fmt: str, value: int) -> bytes:
    import struct
    out = bytearray(wav)
    struct.pack_into(fmt, out, offset, value)
    return bytes(out)


def test_canonical_clip_is_returned_unchanged():
    wav = _noise_clip()
    assert HR._canonical_clip_wav(wav) == (wav, None)


@pytest.mark.parametrize("make,why", [
    (lambda w: _with_field(w, 16, "<I", 18), "fmt_len is 18, the firmware writes 16"),
    (lambda w: _with_field(w, 40, "<I", len(w) - 46),
     "data_len is 479998, the firmware writes 480000"),
    (lambda w: _with_field(_with_field(w + b"\0", 4, "<I", len(w) - 7), 40, "<I", len(w) - 43),
     "data is 480001 B, not whole 16-bit samples"),
])
def test_a_header_the_firmware_never_writes_is_refused(make, why):
    assert HR._canonical_clip_wav(make(_noise_clip())) == (b"", why)


def test_frame_refs_find_frames_kept_under_hashed_names(tmp_path):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    frame = json.dumps({"batch_id": "b-9"}).encode()
    for site, device in (("site box2", "dev/../x"), (SITE, NODE)):     # unsafe, then plain twin
        rel = HR._retain_batch_bytes(adapter.raw_root, site, device, "frame-req_1", frame,
                                     suffix="json")
        assert adapter._frame_raw_refs(site_id=site, device_id=device, batch_id="b-9") == [
            os.path.join(adapter.raw_root, rel)]
        assert adapter._batch_raw_dir(site_id=site, device_id=device, batch_id="frame-req_1") \
            == os.path.dirname(os.path.join(adapter.raw_root, rel))


def _run_install(tmp_path, *, users_gecos=None, dataset_tag=None, opt_marker=None,
                 etc_marker=None):
    """hear_rx_install.sh with stub binaries. None: the thing does not exist yet. chown is the
    first call past the user and dataset steps; its stub records and stops the script there."""
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("no sh on PATH")
    bin_dir, calls = tmp_path / "bin", tmp_path / "calls.log"
    bin_dir.mkdir()
    rec = 'echo "$(basename $0) $*" >> "%s"' % calls
    _stub(bin_dir, "id", "exit %d" % (1 if users_gecos is None else 0))
    _stub(bin_dir, "pw", 'case "$1" in\n usershow) echo "$2:*:1005:1005::0:0:%s $2:/x:/y" ;;\n'
          ' *) %s ;;\nesac' % (users_gecos, rec))
    _stub(bin_dir, "zfs", 'case "$1" in\n list) exit %d ;;\n get) echo "%s" ;;\n *) %s ;;\nesac'
          % (1 if dataset_tag is None else 0, dataset_tag, rec))
    _stub(bin_dir, "chown", rec + "\nexit 1")
    root = tmp_path / "root"
    for rel, marker in (("opt/hear-rx", opt_marker), ("usr/local/etc/hear_rx", etc_marker)):
        if marker is not None:
            (root / rel).mkdir(parents=True)
            if marker:
                (root / rel / ".dama-hear-rx-install").write_text(marker + "\n")
    env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]), HEAR_RX_ROOT=str(root))
    got = subprocess.run([sh, str(BOX2 / "hear_rx_install.sh"), "/nonexistent.tgz", "0123abcd"],
                         capture_output=True, text=True, env=env, timeout=30)
    return got.stdout.strip(), calls.read_text() if calls.exists() else ""


OURS = "dama-hear-rx-install"


@pytest.mark.parametrize("kw,why", [
    (dict(users_gecos="Someone Else"), "user hearrx exists and is not ours"),
    (dict(dataset_tag="-"), "zroot/hear_rx exists and is not ours"),
    (dict(opt_marker=""), "/root/opt/hear-rx exists and is not ours"),
    (dict(etc_marker=""), "/root/usr/local/etc/hear_rx exists and is not ours"),
])
def test_install_refuses_to_adopt_what_it_did_not_create(tmp_path, kw, why):
    out, calls = _run_install(tmp_path, **kw)
    assert (out.endswith(why), calls) == (True, "")


def test_install_creates_tagged_users_and_dataset_when_nothing_exists(tmp_path):
    out, calls = _run_install(tmp_path)
    assert calls.splitlines()[:3] == [
        "pw useradd hearrx -c %s hearrx -d /nonexistent -s /usr/sbin/nologin -w no" % OURS,
        "pw useradd hearcf -c %s hearcf -d /nonexistent -s /usr/sbin/nologin -w no" % OURS,
        "zfs create -o mountpoint=/var/db/hear_rx -o quota=2G -o exec=off -o setuid=off "
        "-o devices=off -o compression=lz4 -o atime=off -o com.sun:auto-snapshot=false "
        "-o dama:hear_rx=%s zroot/hear_rx" % OURS]


def test_install_reuses_what_it_created_before(tmp_path):
    out, calls = _run_install(tmp_path, users_gecos=OURS, dataset_tag=OURS, opt_marker=OURS,
                              etc_marker=OURS)
    assert calls.splitlines() == ["zfs set quota=2G com.sun:auto-snapshot=false zroot/hear_rx",
                                  "chown hearrx:hearrx /var/db/hear_rx"]


# --------------------------------------------------------------- _sqlite3 for the copied runtime

SQLITE3_PINS = (
    "PKG_URL=${HEAR_RX_SQLITE3_PKG_URL:-'https://pkg.FreeBSD.org/FreeBSD:14:amd64/quarterly/All/"
    "Hashed/py312-sqlite3-3.12.16_10~2$nieymefi.pkg'}",
    "PKG_SHA=535143077e20e6acb8c7cfc9a3ed357f2ee72b83a9ad0f186fc8bdf08536a017",
    "SO_SHA=e0121acc697bee0a994290d478438445765bc6a2c12b5019a1dd430c6710aabe",
)
SO_MEMBER = "usr/local/lib/python3.12/site-packages/_sqlite3.cpython-312.so"


def test_sqlite3_pins_are_the_package_box2_was_fixed_from():
    # py312-sqlite3-3.12.16_10 (FreeBSD:14:amd64 quarterly, fetched 2026-12-16): its
    # _sqlite3.cpython-312.so is e0121acc..., byte-identical to the module hand-copied into
    # box2's /opt/hear-rx/runtime-0d8c564a that day, and the one hear_rx then started with.
    lines = (BOX2 / "hear_rx_sqlite3.sh").read_text(encoding="utf-8").splitlines()
    assert [l for l in lines if l.startswith(("PKG_URL=", "PKG_SHA=", "SO_SHA="))] == list(SQLITE3_PINS)


def _pkg(path: Path, so: bytes) -> bytes:
    """A package-shaped tar: the module at the package's own absolute path, plus a manifest."""
    import io
    import tarfile
    with tarfile.open(path, "w") as t:
        for name, data in (("+COMPACT_MANIFEST", b"{}"), ("/" + SO_MEMBER, so)):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    return path.read_bytes()


def _run_sqlite3(tmp_path, *, so: bytes, pkg_so: bytes | None = None, present: bytes | None = None,
                 pkg_sha: str | None = None):
    """hear_rx_sqlite3.sh with its pins re-pointed at a fixture package. fetch is a recording stub;
    sha256 is a shim for FreeBSD's `sha256 -q` over the real digest; tar is the host's."""
    sh = shutil.which("sh")
    if sh is None or shutil.which("sha256sum") is None or shutil.which("tar") is None:
        pytest.skip("needs sh, sha256sum and tar")
    bin_dir, calls = tmp_path / "bin", tmp_path / "calls.log"
    bin_dir.mkdir()
    pkg = tmp_path / "fixture.pkg"
    pkg_bytes = _pkg(pkg, so if pkg_so is None else pkg_so)
    _stub(bin_dir, "fetch", 'echo "fetch $*" >> "%s"\ncp "%s" "$3"' % (calls, pkg))
    _stub(bin_dir, "sha256", '[ "$1" = -q ] && shift\n[ -f "$1" ] || exit 1\n'
          'sha256sum "$1" | cut -d" " -f1')
    script = tmp_path / "hear_rx_sqlite3.sh"
    src = (BOX2 / "hear_rx_sqlite3.sh").read_text(encoding="utf-8")
    src = src.replace(SQLITE3_PINS[1], "PKG_SHA=" + (pkg_sha or hashlib.sha256(pkg_bytes).hexdigest()))
    src = src.replace(SQLITE3_PINS[2], "SO_SHA=" + hashlib.sha256(so).hexdigest())
    script.write_text(src, encoding="utf-8", newline="\n")
    rt = tmp_path / "runtime-0d8c564a"
    dyn = rt / "root" / "usr" / "local" / "lib" / "python3.12" / "lib-dynload"
    dyn.mkdir(parents=True)
    dst = dyn / "_sqlite3.cpython-312.so"
    if present is not None:
        dst.write_bytes(present)
    env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]))
    got = subprocess.run([sh, str(script), str(rt)], capture_output=True, text=True, env=env,
                         timeout=30)
    left = sorted(q.name for q in dyn.iterdir())
    return (got.returncode, got.stdout.strip(), calls.read_text() if calls.exists() else "",
            dst.read_bytes() if dst.exists() else None, left,
            oct(dst.stat().st_mode & 0o777) if dst.exists() else None)


SO = b"\x7fELF fixture module " * 64


def test_sqlite3_is_fetched_verified_and_installed_when_missing(tmp_path):
    rc, out, calls, got, left, mode = _run_sqlite3(tmp_path, so=SO)
    import re
    url = SQLITE3_PINS[0].split(":-'", 1)[1].rstrip("'}")
    assert (rc, out) == (0, "_sqlite3 installed")
    assert re.fullmatch(r"fetch -q -o /\S+/pkg %s\n" % re.escape(url), calls), calls
    assert (got, left, mode) == (SO, ["_sqlite3.cpython-312.so"], "0o444")


def test_sqlite3_already_in_place_is_kept_and_nothing_is_fetched(tmp_path):
    rc, out, calls, got, left, _ = _run_sqlite3(tmp_path, so=SO, present=SO)
    assert (rc, out, calls, got, left) == (0, "_sqlite3 present", "", SO,
                                           ["_sqlite3.cpython-312.so"])


def test_a_different_module_in_place_is_replaced_by_the_pinned_one(tmp_path):
    rc, out, _, got, left, _ = _run_sqlite3(tmp_path, so=SO, present=b"some other build")
    assert (rc, out, got, left) == (0, "_sqlite3 installed", SO, ["_sqlite3.cpython-312.so"])


def test_a_package_with_the_wrong_sha256_is_refused_and_nothing_is_installed(tmp_path):
    rc, out, calls, got, left, _ = _run_sqlite3(tmp_path, so=SO, pkg_sha="0" * 64)
    assert (rc, out, got, left) == (1, "py312-sqlite3 package sha256 mismatch", None, [])


def test_a_module_with_the_wrong_sha256_is_refused_and_nothing_is_installed(tmp_path):
    # The package matches its pin but carries a different module.
    rc, out, calls, got, left, _ = _run_sqlite3(tmp_path, so=SO, pkg_so=SO + b"x")
    assert (rc, out, got, left) == (1, "_sqlite3 module sha256 mismatch", None, [])


def test_install_provides_sqlite3_before_it_switches_the_runtime():
    src = (BOX2 / "hear_rx_install.sh").read_text(encoding="utf-8")
    step = src.index('sh "$here/hear_rx_sqlite3.sh" "$rt"\n')
    check = src.index("\"$rt/bin/python\" -c 'import sqlite3' || {")
    switch = src.index('ln -sfn "$(basename "$rt")" /opt/hear-rx/runtime.new')
    assert step < check < switch


# --------------------------------------------------------------- the tunnel's address-space cap

def _run_tunnel_rc(tmp_path, **rcvars):
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("no sh on PATH")
    bin_dir, calls = tmp_path / "bin", tmp_path / "calls.log"
    bin_dir.mkdir()
    _stub(bin_dir, "id", "echo 1006")
    _stub(bin_dir, "stat", 'echo "0 600"')
    for name in ("install", "chown", "chmod", "ps"):
        _stub(bin_dir, name, "exit 0")
    _stub(bin_dir, "limits", 'echo "limits $*" >> "%s"' % calls)
    rcsubr = tmp_path / "rc.subr"
    rcsubr.write_text("load_rc_config() { :; }\nrun_rc_command() { hear_rx_tunnel_start; }\n",
                      encoding="utf-8", newline="\n")
    script = tmp_path / "hear_rx_tunnel"
    script.write_text((BOX2 / "hear_rx_tunnel").read_text(encoding="utf-8")
                      .replace(". /etc/rc.subr", ". %s" % rcsubr), encoding="utf-8",
                      newline="\n")
    token = tmp_path / "tunnel.token"
    token.write_text("t0ken", encoding="utf-8")
    (tmp_path / "log").mkdir()          # `install -d` is stubbed
    env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]),
               hear_rx_tunnel_token_file=str(token), hear_rx_tunnel_run=str(tmp_path),
               hear_rx_tunnel_log=str(tmp_path / "log" / "tunnel.log"), **rcvars)
    got = subprocess.run([sh, str(script), "start"], capture_output=True, text=True, env=env,
                         timeout=30)
    return got.returncode, calls.read_text() if calls.exists() else ""


def test_rc_starts_the_tunnel_under_a_2048m_address_space_cap(tmp_path):
    # cloudflared 2026.10.7 on box2: VSZ 1336 MB against the old 1536m default.
    rc, calls = _run_tunnel_rc(tmp_path)
    assert rc == 0
    assert calls.startswith("limits -v 2048m daemon -f -H -r -R 10 -u hearcf -t hear_rx_tunnel ")


def test_a_sysrc_tunnel_vmem_overrides_the_default(tmp_path):
    rc, calls = _run_tunnel_rc(tmp_path, hear_rx_tunnel_vmem="3072m")
    assert (rc, calls.startswith("limits -v 3072m daemon ")) == (0, True)


def test_rc_caps_cloudflared_itself_not_only_its_supervisor(tmp_path):
    # box2: daemon at vmemoryuse 2097152 KB, cloudflared under it at infinity.
    rc, calls = _run_tunnel_rc(tmp_path)
    child = calls.split(" -o %s " % (tmp_path / "log" / "tunnel.log"), 1)[1]
    assert (rc, child.startswith("limits -v 2048m /bin/sh -c ")) == (0, True)


# --------------------------------------------------------------- bounded ledger retention
#
# box2 runs --cache none, so nothing in rx.sqlite3 is ever cache-acknowledged and the old
# acknowledged-only prune reclaimed nothing. Retention keeps the newest N rows of each table by
# insertion order; no timestamp is read, so no clock can change what is deleted.

from datetime import datetime, timedelta, timezone  # noqa: E402

NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
KEEP = HR.RETENTION_KEEP_MIN          # smallest N the store takes


def _ago(**kw) -> str:
    return HR._iso(NOW - timedelta(**kw))


def _ledger(tmp_path):
    return HR.SqliteDurableRecordStore(str(tmp_path / "rx.sqlite3"))


def _event(store, event_id: str, received_at: str, *, promoted: bool = True) -> None:
    store.batch_persist_event(event_id, SITE, NODE, "node-http", "detection", None, received_at,
                              True, None, "{}", "b-" + event_id, 0, "node:" + NODE, "device",
                              "k", idempotency_key="nyquist.key." + event_id)
    if promoted:
        store.batch_store_promotion(event_id=event_id, state="skipped", reason="test")


def _ids(store, sql: str) -> list:
    con = sqlite3.connect(store.path)
    try:
        return [r[0] for r in con.execute(sql)]
    finally:
        con.close()


def _durable(store, uid: str, created_at: str) -> None:
    con = sqlite3.connect(store.path)
    try:
        con.execute("INSERT INTO durable_records (record_uid, telemetry_path, device_id, "
                    "idempotency_key, payload_json, received_at, receiver_schema_version, "
                    "created_at, durable_schema_version) VALUES (?,?,?,?,?,?,?,?,?)",
                    (uid, "hear/heartbeat", NODE, None, "{}", created_at, 1, created_at, 1))
        con.execute("INSERT INTO cache_attempts (record_uid, cache_target, outcome, created_at) "
                    "VALUES (?, 'none', 'failed', ?)", (uid, created_at))
        con.commit()
    finally:
        con.close()


def _fill(store, rows, *, durable=False):
    """Many ledger rows in one transaction (the per-row API commits each; the unit under test
    here is the prune, not the writer). rows: [(id, stamp)], in insertion order."""
    con = sqlite3.connect(store.path)
    try:
        if durable:
            con.executemany(
                "INSERT INTO durable_records (record_uid, telemetry_path, device_id, "
                "idempotency_key, payload_json, received_at, receiver_schema_version, "
                "created_at, durable_schema_version) VALUES (?,?,?,?,?,?,?,?,?)",
                [(i, "hear/heartbeat", NODE, None, "{}", t, 1, t, 1) for i, t in rows])
            con.executemany("INSERT INTO cache_attempts (record_uid, cache_target, outcome, "
                            "created_at) VALUES (?, 'none', 'failed', ?)", rows)
        else:
            con.executemany(
                "INSERT INTO batch_events (event_id, site_id, device_id, source, kind, "
                "observed_at, received_at, dispatchable, raw_ref, envelope_json, batch_id, "
                "item_index, principal_id, credential_scope, key_id) "
                "VALUES (?,?,?,'node-http','detection',NULL,?,1,NULL,'{}','b',0,?,'device','k')",
                [(i, SITE, NODE, t, "node:" + NODE) for i, t in rows])
            con.executemany("INSERT INTO batch_outbox (event_id, state, created_at) "
                            "VALUES (?, 'pending', ?)", rows)
            con.executemany("INSERT INTO batch_promotions (event_id, state, created_at, "
                            "updated_at) VALUES (?, 'skipped', ?, ?)",
                            [(i, t, t) for i, t in rows])
        con.commit()
    finally:
        con.close()


def _bounded(tmp_path, **kw):
    store = _ledger(tmp_path)
    kw.setdefault("keep", {"batch_events": KEEP, "batch_receipts": KEEP,
                           "batch_refusals": KEEP, "durable_records": KEEP})
    kw.setdefault("include_unacknowledged", True)
    store.configure_retention(**kw)
    return store


def test_the_oldest_rows_beyond_n_go_with_their_children_and_n_stay(tmp_path):
    store = _bounded(tmp_path)
    _event(store, "e00000", _ago(minutes=1))           # one through the real writer
    _fill(store, [("e%05d" % n, _ago(minutes=1)) for n in range(1, KEEP + 3)])
    _fill(store, [("d%05d" % n, _ago(minutes=1)) for n in range(KEEP + 2)], durable=True)
    got = store.prune_retention()
    assert got == {"batch_events": 3, "batch_receipts": 0, "batch_refusals": 0,
                   "durable_records": 2}
    kept = ["e%05d" % n for n in range(3, KEEP + 3)]
    assert _ids(store, "SELECT event_id FROM batch_events ORDER BY rowid") == kept
    assert _ids(store, "SELECT event_id FROM batch_outbox ORDER BY event_id") == kept
    assert _ids(store, "SELECT event_id FROM batch_promotions ORDER BY event_id") == kept
    assert _ids(store, "SELECT record_uid FROM durable_records ORDER BY id")[:1] == ["d00002"]
    assert _ids(store, "SELECT COUNT(*) FROM cache_attempts") == [KEEP]
    assert store.prune_retention()["batch_events"] == 0


def test_a_table_at_or_under_n_loses_nothing(tmp_path):
    store = _bounded(tmp_path)
    _fill(store, [("e%05d" % n, _ago(days=900)) for n in range(KEEP)])
    assert store.prune_retention()["batch_events"] == 0
    assert _ids(store, "SELECT COUNT(*) FROM batch_events") == [KEEP]


STAMPS = {
    "all recent": lambda n: _ago(minutes=1),
    "all ancient": lambda n: "1970-01-01T00:00:00Z",
    "far future": lambda n: "2427-01-01T00:00:00Z",
    "reversed": lambda n: _ago(days=n),
    "jumping": lambda n: (_ago(days=-400) if n % 3 == 0 else _ago(days=400)),
    "not a timestamp": lambda n: "garbage-%d" % n,
}


def test_no_timestamp_value_changes_what_is_deleted(tmp_path):
    survivors = {}
    for name, stamp in STAMPS.items():
        store = _bounded(tmp_path / name.replace(" ", "-"))
        _fill(store, [("e%05d" % n, stamp(n)) for n in range(KEEP + 7)])
        _fill(store, [("d%05d" % n, stamp(n)) for n in range(KEEP + 7)], durable=True)
        got = store.prune_retention()
        survivors[name] = (got["batch_events"], got["durable_records"],
                           _ids(store, "SELECT event_id FROM batch_events ORDER BY rowid"),
                           _ids(store, "SELECT record_uid FROM durable_records ORDER BY id"))
    want = (7, 7, ["e%05d" % n for n in range(7, KEEP + 7)],
            ["d%05d" % n for n in range(7, KEEP + 7)])
    assert survivors == {name: want for name in STAMPS}


def test_unacknowledged_durable_records_stay_when_the_cache_is_on(tmp_path):
    store = _bounded(tmp_path, include_unacknowledged=False)
    _fill(store, [("d%05d" % n, _ago(minutes=1)) for n in range(KEEP + 2)], durable=True)
    got = store.prune_retention()
    assert "durable_records" not in got
    assert _ids(store, "SELECT COUNT(*) FROM durable_records") == [KEEP + 2]


def test_a_table_not_named_is_not_bounded(tmp_path):
    store = _bounded(tmp_path, keep={"batch_receipts": KEEP})
    _fill(store, [("e%05d" % n, _ago(minutes=1)) for n in range(KEEP + 2)])
    assert store.prune_retention() == {"batch_receipts": 0}
    assert _ids(store, "SELECT COUNT(*) FROM batch_events") == [KEEP + 2]


def test_receipts_and_refusals_are_bounded_too(tmp_path):
    store = _bounded(tmp_path)
    for n in range(2):                                 # the real writers
        store.batch_store_receipt(idempotency_scope="scope-%05d" % n, request_fingerprint="f",
                                  response_status=200, response_body="{}", site_id=SITE,
                                  principal_id="p", batch_id="b", request_id="r",
                                  idempotency_key="key-%05d" % n)
        store.batch_record_frame_refusal(
            raw=b"x%05d" % n, reasons=["batch_empty"], source="batch-http", adapter="a",
            received_at=_ago(minutes=1), batch_id=None, raw_ref=None, site_id=SITE,
            device_id=NODE, principal_id="p", credential_scope="device", key_id=None,
            request_id="r-%05d" % n)
    con = sqlite3.connect(store.path)
    try:
        con.executemany(
            "INSERT INTO batch_receipts (idempotency_scope, request_fingerprint, response_status, "
            "response_body, site_id, principal_id, batch_id, request_id, created_at, "
            "idempotency_key) SELECT 'scope-' || ?, request_fingerprint, response_status, "
            "response_body, site_id, principal_id, batch_id, request_id, created_at, 'key-' || ? "
            "FROM batch_receipts WHERE idempotency_scope = 'scope-00001'",
            [("%05d" % n, "%05d" % n) for n in range(2, KEEP + 1)])
        cols = [r[1] for r in con.execute("PRAGMA table_info(batch_refusals)")]
        sel = ", ".join("'u-' || ?" if c == "refusal_uid" else "'r-' || ?" if c == "request_id"
                        else c for c in cols)
        con.executemany("INSERT INTO batch_refusals (%s) SELECT %s FROM batch_refusals "
                        "WHERE request_id = 'r-00001'" % (", ".join(cols), sel),
                        [("%05d" % n, "%05d" % n) for n in range(2, KEEP + 1)])
        con.commit()
    finally:
        con.close()
    got = store.prune_retention()
    assert (got["batch_receipts"], got["batch_refusals"]) == (1, 1)
    assert _ids(store, "SELECT idempotency_key FROM batch_receipts ORDER BY rowid")[0] == (
        "key-00001")
    assert _ids(store, "SELECT request_id FROM batch_refusals ORDER BY rowid")[0] == "r-00001"


def _over_by_five(tmp_path, **kw):
    store = _bounded(tmp_path, sweep_limit=2, **kw)
    _fill(store, [("e%05d" % n, _ago(minutes=1)) for n in range(KEEP + 5)])
    return store


def test_each_sweep_deletes_at_most_sweep_limit_times_max_batches(tmp_path):
    store = _over_by_five(tmp_path, max_batches=1)
    got = [store.prune_retention() for _ in range(4)]
    assert [g["batch_events"] for g in got] == [2, 2, 1, 0]
    assert [g.get("backlog_batch_events") for g in got] == [1, 1, None, None]
    assert _ids(store, "SELECT COUNT(*) FROM batch_events") == [KEEP]


def test_a_sweep_runs_batches_until_it_keeps_up(tmp_path):
    store = _over_by_five(tmp_path)
    got = store.prune_retention()
    assert (got["batch_events"], got.get("backlog_batch_events")) == (5, None)
    assert _ids(store, "SELECT COUNT(*) FROM batch_events") == [KEEP]


@pytest.mark.parametrize("kw,why", [
    ({"keep": {"batch_events": KEEP - 1}}, "retention keep for batch_events must be an integer >= 1000"),
    ({"keep": {"batch_events": True}}, "retention keep for batch_events must be an integer"),
    ({"keep": {"nope": KEEP}}, "retention names unknown table"),
    ({"keep": {}}, "retention needs at least one table=N"),
    ({"keep": {"batch_events": KEEP}, "sweep_limit": 0}, "retention sweep limit must be at least 1"),
    ({"keep": {"batch_events": KEEP}, "max_batches": 0}, "retention max batches must be at least 1"),
])
def test_a_policy_that_could_empty_the_ledger_is_refused(tmp_path, kw, why):
    with pytest.raises(ValueError, match=why):
        _ledger(tmp_path).configure_retention(include_unacknowledged=True, **kw)


def test_a_sound_policy_is_taken(tmp_path):
    store = _bounded(tmp_path, keep={"batch_events": 200000, "batch_receipts": 30000})
    assert store.retention == {"keep": {"batch_events": 200000, "batch_receipts": 30000},
                               "include_unacknowledged": True, "sweep_limit": 5000,
                               "max_batches": 50}


@pytest.mark.parametrize("raw,want", [
    ("batch_events=200000,batch_receipts=30000",
     {"batch_events": 200000, "batch_receipts": 30000}),
    ("", {}),
])
def test_retention_keep_parses(raw, want):
    assert HR.parse_retention_keep(raw) == want


@pytest.mark.parametrize("raw,why", [
    ("batch_events", "retention keep must be table=N"),
    ("batch_events=-5", "retention keep must be table=N"),
    ("batch_events=1000,batch_events=2000", "retention keep names batch_events twice"),
])
def test_malformed_retention_keep_is_refused(raw, why):
    with pytest.raises(ValueError, match=why):
        HR.parse_retention_keep(raw)


def test_rc_bounds_the_ledger_from_measured_inflow():
    args = HR.parse_args(_rc_receiver_args())
    assert args.retention_keep == {"batch_events": 200000, "batch_receipts": 30000,
                                   "batch_refusals": 20000, "durable_records": 50000}
    # 72 h at 3x the measured 820 batch events/h (box2, 2026-12-16), with headroom.
    assert args.retention_keep["batch_events"] > 72 * 3 * 820
    assert (args.durable_prune_interval_s, args.durable_retention_days) == (3600.0, 14)


def test_the_raw_idempotency_key_is_stored_with_events_and_receipt(tmp_path, spoolfw):
    body = ctypes.create_string_buffer(8192)
    key = ctypes.create_string_buffer(128)
    n = spoolfw.w_batch(41, 3, body, len(body), key)
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), batch_audio="refuse")
    with box2_server(adapter) as addr:
        assert _post_batch(addr, body.raw[:n], key.value.decode(), spoolfw)[0] == 200
    store = adapter.durable_store
    assert _ids(store, "SELECT DISTINCT idempotency_key FROM batch_events") == [key.value.decode()]
    assert _ids(store, "SELECT COUNT(*) FROM batch_events") == [3]
    assert _ids(store, "SELECT idempotency_key FROM batch_receipts") == [key.value.decode()]


def test_an_older_ledger_gains_the_key_column_and_keeps_its_rows(tmp_path):
    path = tmp_path / "rx.sqlite3"
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE batch_events (event_id TEXT PRIMARY KEY, site_id TEXT NOT NULL, "
                "device_id TEXT NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL, "
                "observed_at TEXT, received_at TEXT NOT NULL, dispatchable INTEGER NOT NULL, "
                "raw_ref TEXT, envelope_json TEXT NOT NULL, batch_id TEXT NOT NULL, "
                "item_index INTEGER NOT NULL, principal_id TEXT NOT NULL, "
                "credential_scope TEXT NOT NULL, key_id TEXT)")
    con.execute("INSERT INTO batch_events VALUES ('ev-old', 's', 'n', 'src', 'k', NULL, 't', 1, "
                "NULL, '{}', 'b', 0, 'p', 'site', NULL)")
    con.commit()
    con.close()
    store = HR.SqliteDurableRecordStore(str(path))
    assert _ids(store, "SELECT event_id || ':' || IFNULL(idempotency_key, 'NULL') "
                       "FROM batch_events") == ["ev-old:NULL"]
    _event(store, "ev-new", _ago(hours=1), promoted=False)
    assert _ids(store, "SELECT idempotency_key FROM batch_events WHERE event_id = 'ev-new'") == [
        "nyquist.key.ev-new"]


def test_healthz_reports_the_ledger_bounds(tmp_path):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    adapter.durable_store.configure_retention(keep={"batch_events": 200000},
                                              include_unacknowledged=True)
    with box2_server(adapter) as addr:
        status, health = _send(addr, b"GET /healthz HTTP/1.1\r\nHost: x\r\n"
                                     b"Connection: close\r\n\r\n")
    assert status == 200
    ret = health["retention"]
    assert (ret["enabled"], ret["keep"]) == (True, {"batch_events": 200000})
    assert ret["tables"]["batch_events"] == {"rows": 0}
# --------------------------------------------------------------- per-node push tokens (S1)
#
# The firmware's own spool batch (spoolfw, device "nyquist") and clip init (clipfw) are pushed
# with a node's own token, another node's token, and the legacy shared token, against the box2
# receiver. The shared token keeps working for a node until that node has its own (a deployed
# node is never cut off), and is refused for it from then on.

NYQ_TOKEN = "nyquist-own-push-token-for-tests"
KAS_TOKEN = "kasami-own-push-token-for-tests"


def _node_credentials(tmp_path, *, nodes, shared=True, supersede=None) -> str:
    supersede = set(nodes) if supersede is None else set(supersede)
    rows = []
    if shared:
        rows.append({"principal_id": "fleet:hear-node", "site_id": SITE, "scope": "site",
                     "permissions": ["ingest:write", "clip:write"], "key_id": "ingest-api-key",
                     "legacy_shared": True,
                     "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest()})
    for node, token in nodes.items():
        rows.append({"principal_id": "node:" + node, "site_id": SITE, "scope": "device",
                     "device_id": node, "permissions": ["ingest:write", "clip:write"],
                     "key_id": "node:" + node, "supersedes_shared": node in supersede,
                     "token_sha256": hashlib.sha256(token.encode()).hexdigest()})
    path = tmp_path / "credentials.json"
    path.write_text(json.dumps({"credentials": rows}), encoding="utf-8")
    return str(path)


def _node_adapter(tmp_path, *, nodes, shared=True, shared_mode="accept", supersede=None, **kw):
    durable = HR.make_durable_store("sqlite", str(tmp_path / "rx.sqlite3"))
    creds = HR.BatchCredentialStore.from_file(
        _node_credentials(tmp_path, nodes=nodes, shared=shared, supersede=supersede),
        shared_mode=shared_mode)
    return HR.BatchIngestAdapter(durable, creds, raw_root=str(tmp_path / "raw"),
                                 pool_root=str(tmp_path / "pool"), adapter_version="test",
                                 vad=PP.BandEnergyVAD(), batch_audio="refuse", **kw)


def _fw_batch(spoolfw) -> tuple[bytes, str]:
    body = ctypes.create_string_buffer(8192)
    key = ctypes.create_string_buffer(128)
    n = spoolfw.w_batch(41, 3, body, len(body), key)
    assert n > 0
    return body.raw[:n], key.value.decode()


def _post_batch_as(addr, body: bytes, key: str, fw, token: str) -> tuple[int, dict]:
    head = ("POST %s HTTP/1.1\r\nHost: %s:%u\r\nContent-Type: %s\r\nAccept: %s\r\n"
            "Connection: close\r\nAuthorization: Bearer %s\r\nIdempotency-Key: %s\r\n"
            "Content-Length: %u\r\n\r\n" % (fw.w_str(0).decode(), addr[0], addr[1],
                                            fw.w_str(1).decode(), fw.w_str(2).decode(), token,
                                            key, len(body)))
    return _send(addr, head.encode() + body)


def _stored_events(adapter) -> list[tuple[str, str]]:
    con = sqlite3.connect(str(adapter.durable_store.path))
    try:
        return [(r[0], r[1]) for r in con.execute(
            "SELECT device_id, principal_id FROM batch_events ORDER BY item_index")]
    finally:
        con.close()


def _frame_refusals(adapter) -> list[str]:
    con = sqlite3.connect(str(adapter.durable_store.path))
    try:
        return [r[0] for r in con.execute("SELECT reasons_json FROM batch_refusals")]
    finally:
        con.close()


def test_a_nodes_own_token_writes_as_that_node(tmp_path, spoolfw):
    adapter = _node_adapter(tmp_path, nodes={"nyquist": NYQ_TOKEN, "kasami": KAS_TOKEN})
    raw, key = _fw_batch(spoolfw)
    with box2_server(adapter) as addr:
        status, receipt = _post_batch_as(addr, raw, key, spoolfw, NYQ_TOKEN)
    assert status == 200, receipt
    assert [r["status"] for r in receipt["results"]] == ["accepted", "accepted", "accepted"]
    assert _stored_events(adapter) == [("nyquist", "node:nyquist")] * 3


def test_a_nodes_token_cannot_write_as_another_node(tmp_path, spoolfw):
    adapter = _node_adapter(tmp_path, nodes={"nyquist": NYQ_TOKEN, "kasami": KAS_TOKEN})
    raw, key = _fw_batch(spoolfw)
    with box2_server(adapter) as addr:
        status, body = _post_batch_as(addr, raw, key, spoolfw, KAS_TOKEN)
    assert (status, body["code"]) == (422, "device_identity_mismatch")
    assert _stored_events(adapter) == []


def test_the_shared_token_still_writes_for_a_node_without_its_own(tmp_path, spoolfw):
    adapter = _node_adapter(tmp_path, nodes={"kasami": KAS_TOKEN})
    raw, key = _fw_batch(spoolfw)
    with box2_server(adapter) as addr:
        status, receipt = _post_batch_as(addr, raw, key, spoolfw, TOKEN)
    assert status == 200, receipt
    assert [r["status"] for r in receipt["results"]] == ["accepted", "accepted", "accepted"]
    assert _stored_events(adapter) == [("nyquist", "fleet:hear-node")] * 3
    health = adapter.credentials_health()
    assert (health["shared_mode"], health["enrolled_devices"], health["still_on_shared"]) == (
        "accept", ["kasami"], ["nyquist"])


def test_the_shared_token_is_refused_for_a_node_that_has_its_own(tmp_path, spoolfw):
    adapter = _node_adapter(tmp_path, nodes={"nyquist": NYQ_TOKEN})
    raw, key = _fw_batch(spoolfw)
    with box2_server(adapter) as addr:
        status, body = _post_batch_as(addr, raw, key, spoolfw, TOKEN)
    assert (status, body["code"]) == (403, "credential_superseded")
    assert _stored_events(adapter) == []
    assert [json.loads(r) for r in _frame_refusals(adapter)] == [{"reasons": ["credential_superseded"]}]
    assert adapter.credentials_health()["still_on_shared"] == []


def test_a_node_row_without_supersedes_shared_does_not_cut_the_node_off(tmp_path, spoolfw):
    # Rollout: the node's row goes into the file before the node is re-provisioned. Until the
    # row says supersedes_shared, the shared token the node still holds must keep working, and
    # the node's own token works as well.
    raw, key = _fw_batch(spoolfw)
    stored = {}
    for name, token in (("shared", TOKEN), ("own", NYQ_TOKEN)):
        (tmp_path / name).mkdir()
        adapter = _node_adapter(tmp_path / name, nodes={"nyquist": NYQ_TOKEN}, supersede=())
        with box2_server(adapter) as addr:
            status, receipt = _post_batch_as(addr, raw, key, spoolfw, token)
        assert status == 200, receipt
        assert [r["status"] for r in receipt["results"]] == ["accepted"] * 3
        stored[name] = _stored_events(adapter)
    assert stored == {"shared": [("nyquist", "fleet:hear-node")] * 3,
                      "own": [("nyquist", "node:nyquist")] * 3}
    health = adapter.credentials_health()
    assert (health["enrolled_devices"], health["shared_retired_for"]) == (["nyquist"], [])
    assert health["last_use"]["nyquist"]["credential"] == "device"


@pytest.mark.parametrize("token,frame_device", [
    (TOKEN, "rankine"),          # shared token, a frame naming a node with no token of its own
    (KAS_TOKEN, "kasami"),       # kasami's own token, a frame naming kasami
])
def test_items_naming_another_node_are_refused_inside_an_admitted_frame(tmp_path, spoolfw,
                                                                        token, frame_device):
    raw, key = _fw_batch(spoolfw)
    frame = json.loads(raw)
    frame["device_id"] = frame_device                    # the firmware's items say nyquist
    frame["batch_id"] = frame["batch_id"].replace("nyquist", frame_device)
    adapter = _node_adapter(tmp_path, nodes={"nyquist": NYQ_TOKEN, "kasami": KAS_TOKEN})
    with box2_server(adapter) as addr:
        status, receipt = _post_batch_as(addr, json.dumps(frame).encode(), key, spoolfw, token)
    assert status == 200, receipt

    assert [r["reasons"] for r in receipt["results"]] == [["item_identity_mismatch"]] * 3
    assert _stored_events(adapter) == []


def test_refuse_retires_the_shared_token_before_any_body_byte_is_read(tmp_path, spoolfw):
    adapter = _node_adapter(tmp_path, nodes={"kasami": KAS_TOKEN}, shared_mode="refuse")
    with box2_server(adapter) as addr:
        # Headers promise a body that is never sent: the answer comes from the headers alone.
        status, _h, body, _t = _send_headers(addr, _batch_head(addr, 4096, token=TOKEN))
    assert (status, body["code"]) == (403, "credential_retired")
    assert _all_files(tmp_path / "raw") == []


def test_refuse_still_admits_a_nodes_own_token(tmp_path, spoolfw):
    adapter = _node_adapter(tmp_path, nodes={"nyquist": NYQ_TOKEN}, shared_mode="refuse")
    raw, key = _fw_batch(spoolfw)
    with box2_server(adapter) as addr:
        status, receipt = _post_batch_as(addr, raw, key, spoolfw, NYQ_TOKEN)
    assert status == 200, receipt
    assert adapter.credentials_health()["last_use"]["nyquist"]["credential"] == "device"


def _init_as(addr, clip, token):
    return _clip_request(addr, "POST", clip.fw.w_str(0).decode(), clip.fw.w_str(1).decode(),
                         clip.init_body, idem=clip.init_idem, token=token)


@pytest.mark.parametrize("nodes,token,want", [
    ({"nyquist": NYQ_TOKEN}, NYQ_TOKEN, (201, None)),
    ({"nyquist": NYQ_TOKEN, "kasami": KAS_TOKEN}, KAS_TOKEN, (422, "device_identity_mismatch")),
    ({"kasami": KAS_TOKEN}, TOKEN, (201, None)),
    ({"nyquist": NYQ_TOKEN}, TOKEN, (403, "credential_superseded")),
])
def test_clip_init_binds_the_token_to_the_node(tmp_path, clipfw, nodes, token, want):
    adapter = _node_adapter(tmp_path, nodes=nodes)
    clip = FwClip(clipfw, 240479162, _noise_clip())
    with box2_server(adapter) as addr:
        status, body = _init_as(addr, clip, token)
    assert (status, body.get("code") if status >= 400 else None) == want


@pytest.mark.parametrize("row,why", [
    ({"scope": "device", "device_id": "nyquist", "legacy_shared": True},
     "credential 0 legacy_shared requires scope site"),
    ({"scope": "site", "legacy_shared": "yes"},
     "credential 0 legacy_shared must be true or false"),
    ({"scope": "site", "supersedes_shared": True},
     "credential 0 supersedes_shared requires scope device"),
    ({"scope": "device", "device_id": "nyquist", "supersedes_shared": 1},
     "credential 0 supersedes_shared must be true or false"),
])
def test_a_malformed_legacy_shared_row_is_refused(tmp_path, row, why):
    base = {"principal_id": "p", "site_id": SITE, "permissions": ["ingest:write"],
            "token_sha256": "a" * 64}
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"credentials": [dict(base, **row)]}), encoding="utf-8")
    with pytest.raises(ValueError, match=why):
        HR.BatchCredentialStore.from_file(str(path))


def test_a_well_formed_legacy_shared_row_loads(tmp_path):
    path = _node_credentials(tmp_path, nodes={"nyquist": NYQ_TOKEN})
    store = HR.BatchCredentialStore.from_file(path)
    shared = store.authenticate("Bearer " + TOKEN)
    own = store.authenticate("Bearer " + NYQ_TOKEN)
    assert (shared.legacy_shared, shared.scope, shared.device_id) == (True, "site", None)
    assert (own.legacy_shared, own.scope, own.device_id) == (False, "device", "nyquist")


def test_two_tokens_for_one_node_or_one_token_twice_are_refused(tmp_path):
    rows = [{"principal_id": "node:a", "site_id": SITE, "scope": "device", "device_id": "a",
             "permissions": ["ingest:write"], "token_sha256": h}
            for h in ("a" * 64, "b" * 64)]
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"credentials": rows}), encoding="utf-8")
    with pytest.raises(ValueError, match="credential 1 device a already has a token"):
        HR.BatchCredentialStore.from_file(str(path))
    rows[1]["device_id"] = "b"
    rows[1]["token_sha256"] = "a" * 64
    path.write_text(json.dumps({"credentials": rows}), encoding="utf-8")
    with pytest.raises(ValueError, match="credential 1 repeats the token of credential 0"):
        HR.BatchCredentialStore.from_file(str(path))


def test_an_unknown_shared_mode_is_refused():
    with pytest.raises(ValueError, match="shared credential mode must be accept or refuse"):
        HR.BatchCredentialStore([], shared_mode="maybe")


@pytest.mark.parametrize("mode", ["accept", "refuse"])
def test_both_shared_modes_are_taken(mode):
    store = HR.BatchCredentialStore([], shared_mode=mode)
    assert (store.shared_mode, store.enrolled_devices) == (mode, frozenset())


def test_rc_accepts_the_shared_token_by_default_and_passes_the_switch():
    args = HR.parse_args(_rc_receiver_args())
    assert args.shared_credential == "accept"
    assert HR.parse_args(["--shared-credential", "refuse"]).shared_credential == "refuse"


def test_healthz_reports_who_still_uses_the_shared_token(tmp_path, spoolfw):
    adapter = _node_adapter(tmp_path, nodes={"kasami": KAS_TOKEN})
    raw, key = _fw_batch(spoolfw)
    with box2_server(adapter) as addr:
        assert _post_batch_as(addr, raw, key, spoolfw, TOKEN)[0] == 200
        status, health = _send(addr, b"GET /healthz HTTP/1.1\r\nHost: x\r\n"
                                     b"Connection: close\r\n\r\n")
    assert status == 200
    creds = health["credentials"]
    assert (creds["shared_configured"], creds["enrolled_devices"], creds["still_on_shared"]) == (
        True, ["kasami"], ["nyquist"])
    assert creds["last_use"]["nyquist"]["credential"] == "shared"
    assert NYQ_TOKEN not in json.dumps(health) and TOKEN not in json.dumps(health)


# --------------------------------------------------------------- the speech check (V1, V3)

class _SileroSession:
    """A scripted Silero v5 ONNX session: `canary` until armed, then `p` for every window.

    It drives hear/privacy/silero_vad.py's real SileroVAD and decision rule; only the network's
    output is scripted. 576 samples is the 16 kHz window the module feeds."""

    class _Spec:
        def __init__(self, name, shape):
            self.name, self.shape = name, shape

    def __init__(self, p: float, canary: float = 0.95):
        from hear.privacy import silero_vad as V
        self.p, self.canary, self.armed = p, canary, False
        self._shape = list(V.STATE_SHAPE)
        self._inputs = [self._Spec("input", [1, "n"]), self._Spec("sr", []),
                        self._Spec("state", self._shape)]

    def get_inputs(self):
        return self._inputs

    def run(self, _outputs, feed):
        import numpy as np
        window = np.asarray(feed["input"]).shape[-1]
        prob = (self.p if self.armed else self.canary) if window == 576 else 0.001
        return [np.array([[prob]], dtype=np.float32),
                np.asarray(feed["state"], dtype=np.float32).reshape(self._shape)]


@pytest.fixture
def silero_at(monkeypatch):
    """Make Silero load with a scripted session scoring `p`; records the threshold it was given
    by the receiver's own call chain (hear_rx -> purge.load_vad -> silero_vad.load_vad)."""
    from hear.privacy import silero_vad as V
    real = V.load_vad
    seen = []

    def arm(p):
        def load(threshold=V.DEFAULT_THRESHOLD, min_speech_ms=V.DEFAULT_MIN_SPEECH_MS,
                 model_path=None, session=None):
            seen.append(threshold)
            sess = _SileroSession(p)
            detector = real(threshold=threshold, min_speech_ms=min_speech_ms, session=sess)
            sess.armed = True
            return detector
        monkeypatch.setattr(V, "load_vad", load)
        return seen
    return arm


def _clip_envelope_7() -> dict:
    return {"kind": "clip", "device_id": NODE, "observed_at": None, "clock": {"valid": False},
            "payload": {"clip": "/clips/%s-%s-%010d.wav" % (NODE, BOOT, 7),
                        "wav_b64": base64.b64encode(_noise_clip()).decode("ascii")}}


def test_the_receiver_judges_clips_at_the_privacy_modules_threshold(tmp_path, silero_at):
    seen = silero_at(0.0)
    adapter = _adapter(tmp_path, vad_engine="silero")
    assert adapter.promoter.speech_check_error() is None
    assert seen == [PP.DEFAULT_THRESHOLD]
    assert adapter.privacy_health()["speech_check"]["threshold"] == PP.DEFAULT_THRESHOLD


def test_a_clip_scored_exactly_at_the_threshold_is_purged(tmp_path, silero_at):
    silero_at(PP.DEFAULT_THRESHOLD)
    adapter = _adapter(tmp_path, vad_engine="silero")
    env = _clip_envelope_7()
    got = adapter.promoter.ensure(adapter.durable_store, _persisted(adapter, env), env)
    assert (got.state, got.pool_path) == ("purged", None)
    assert CL.audio_bytes(str(tmp_path / "pool")) == 0
    assert adapter.promoter.counters["clip_purged_speech"] == 1


def test_a_clip_scored_just_under_the_threshold_is_stored(tmp_path, silero_at):
    silero_at(PP.DEFAULT_THRESHOLD - 0.001)
    adapter = _adapter(tmp_path, vad_engine="silero")
    env = _clip_envelope_7()
    got = adapter.promoter.ensure(adapter.durable_store, _persisted(adapter, env), env)
    assert (got.state, got.pool_path) == ("promoted", "clips/unanchored/nyquist/"
                                          "nyquist-00002a9f13c0-0000000007.wav")
    assert adapter.promoter.counters["clip_promoted"] == 1


def test_auto_without_silero_refuses_clips_instead_of_falling_back(tmp_path, clipfw,
                                                                    monkeypatch):
    monkeypatch.setenv("HEAR_SILERO_VAD_MODEL", str(tmp_path / "no-such-model.onnx"))
    clip = FwClip(clipfw, 240479162, _noise_clip())
    adapter = _adapter(tmp_path, vad_engine="auto")
    with box2_server(adapter) as addr:
        status, body = clip.init(addr)
    assert (status, body["code"]) == (503, "speech_check_unavailable")
    # The auto engine now refuses at load (hear/privacy/purge.py), before any fallback exists to
    # resolve to; the reason it gives depends only on what is missing (onnxruntime or the model).
    err = adapter.privacy_health()["speech_check"]["error"]
    assert re.fullmatch(r"PurgeError: the auto engine needs Silero and it is not installed here "
                        r"\(.+\); refusing rather than falling back to band_energy", err), err
    assert _files(tmp_path / "raw") == []


def test_auto_with_silero_accepts_clips(tmp_path, clipfw, silero_at):
    silero_at(0.0)
    clip = FwClip(clipfw, 240479162, _noise_clip())
    adapter = _adapter(tmp_path, vad_engine="auto")
    with box2_server(adapter) as addr:
        assert clip.init(addr)[0] == 201
    assert adapter.privacy_health()["speech_check"]["engine"] == \
        "silero_vad_onnx_injected_session"


# --------------------------------------------------------------- tools/hear_node_token.py

sys.path.insert(0, str(ROOT / "tools"))
import hear_node_token as NT  # noqa: E402


def _run_tool(tmp_path, *args, stdin=""):
    return subprocess.run([sys.executable, str(ROOT / "tools" / "hear_node_token.py"),
                           "--store", str(tmp_path / "store"), *args],
                          input=stdin, capture_output=True, text=True, timeout=60)


def test_issue_stores_a_token_and_never_prints_it(tmp_path):
    got = _run_tool(tmp_path, "issue", "nyquist")
    assert got.returncode == 0, got.stderr
    token = NT.read_store("nyquist", str(tmp_path / "store"))["HEAR_PUSH_TOKEN"]
    assert len(token) == 43
    assert token not in got.stdout + got.stderr
    assert got.stdout == ""
    if os.name == "posix":
        assert (tmp_path / "store" / "nyquist").stat().st_mode & 0o777 == 0o600
        assert (tmp_path / "store").stat().st_mode & 0o777 == 0o700


def test_issue_refuses_to_replace_a_token_without_rotate(tmp_path):
    assert _run_tool(tmp_path, "issue", "nyquist").returncode == 0
    before = NT.read_store("nyquist", str(tmp_path / "store"))["HEAR_PUSH_TOKEN"]
    again = _run_tool(tmp_path, "issue", "nyquist")
    assert again.returncode == 2
    assert "already has a push token" in again.stderr
    assert NT.read_store("nyquist", str(tmp_path / "store"))["HEAR_PUSH_TOKEN"] == before
    rotated = _run_tool(tmp_path, "issue", "nyquist", "--rotate")
    assert rotated.returncode == 0
    assert NT.read_store("nyquist", str(tmp_path / "store"))["HEAR_PUSH_TOKEN"] != before


def test_the_credentials_file_it_builds_is_what_the_receiver_enforces(tmp_path, spoolfw):
    store = str(tmp_path / "store")
    for node in ("nyquist", "kasami"):
        NT.issue(node, store=store)
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"credentials": [{
        "principal_id": "fleet:hear-node", "site_id": SITE, "scope": "site",
        "permissions": ["ingest:write", "clip:write"], "key_id": "ingest-api-key",
        "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest()}]}), encoding="utf-8")
    got = _run_tool(tmp_path, "credentials", "--site", SITE, "--keep", str(old),
                    "--shared-key-id", "ingest-api-key",
                    "--supersede", "nyquist", "nyquist", "kasami")
    assert got.returncode == 0, got.stderr
    nyq = NT.read_store("nyquist", store)["HEAR_PUSH_TOKEN"]
    kas = NT.read_store("kasami", store)["HEAR_PUSH_TOKEN"]
    assert nyq not in got.stdout and kas not in got.stdout
    path = tmp_path / "credentials.json"
    path.write_text(got.stdout, encoding="utf-8")
    creds = HR.BatchCredentialStore.from_file(str(path))
    assert creds.authenticate("Bearer " + TOKEN).legacy_shared is True
    assert creds.enrolled_devices == frozenset({"nyquist", "kasami"})
    assert creds.shared_retired_for == frozenset({"nyquist"})
    durable = HR.make_durable_store("sqlite", str(tmp_path / "rx.sqlite3"))
    adapter = HR.BatchIngestAdapter(durable, creds, raw_root=str(tmp_path / "raw"),
                                    pool_root=str(tmp_path / "pool"), adapter_version="test",
                                    vad=PP.BandEnergyVAD(), batch_audio="refuse")
    raw, key = _fw_batch(spoolfw)
    with box2_server(adapter) as addr:
        shared = _post_batch_as(addr, raw, key, spoolfw, TOKEN)
        other = _post_batch_as(addr, raw, key, spoolfw, kas)
        own = _post_batch_as(addr, raw, key, spoolfw, nyq)
    assert (shared[0], shared[1]["code"]) == (403, "credential_superseded")
    assert (other[0], other[1]["code"]) == (422, "device_identity_mismatch")
    assert own[0] == 200


def test_the_credentials_tool_leaves_the_shared_token_valid_without_supersede(tmp_path):
    store = str(tmp_path / "store")
    NT.issue("nyquist", store=store)
    got = _run_tool(tmp_path, "credentials", "--site", SITE, "nyquist")
    assert got.returncode == 0, got.stderr
    assert [r["supersedes_shared"] for r in json.loads(got.stdout)["credentials"]] == [False]
    refused = _run_tool(tmp_path, "credentials", "--site", SITE, "--supersede", "kasami",
                        "nyquist")
    assert (refused.returncode, refused.stdout) == (2, "")
    assert "--supersede names kasami, which this file gives no token" in refused.stderr


def test_lambda_map_is_hashes_to_node_ids(tmp_path):
    store = str(tmp_path / "store")
    NT.issue("nyquist", store=store)
    got = _run_tool(tmp_path, "lambda-map", "nyquist")
    assert got.returncode == 0, got.stderr
    token = NT.read_store("nyquist", store)["HEAR_PUSH_TOKEN"]
    assert json.loads(got.stdout) == {hashlib.sha256(token.encode()).hexdigest(): "nyquist"}
    assert token not in got.stdout


def _health(enrolled, last):
    return {"credentials": {"enrolled_devices": enrolled, "last_use": last,
                            "shared_devices_on_record": [],
                            "still_on_shared": sorted(k for k, v in last.items()
                                                      if v["credential"] == "shared")}}


def test_check_says_not_yet_while_a_node_still_uses_the_shared_token(tmp_path):
    health = _health(["nyquist"], {"nyquist": {"credential": "device", "at": "t"},
                                   "kasami": {"credential": "shared", "at": "t"}})
    got = _run_tool(tmp_path, "check", "nyquist", stdin=json.dumps(health))
    assert got.returncode == 1
    assert got.stdout == ("not yet: kasami still writes with the shared token and is not in "
                          "this list\n")


def test_check_says_ok_once_every_node_uses_its_own(tmp_path):
    health = _health(["nyquist", "kasami"], {"nyquist": {"credential": "device", "at": "t"},
                                             "kasami": {"credential": "device", "at": "t"}})
    got = _run_tool(tmp_path, "check", "nyquist", "kasami", stdin=json.dumps(health))
    assert got.returncode == 0
    assert got.stdout.startswith("ok: every listed node writes with its own token")


@pytest.fixture(scope="module")
def provlib():
    hdr = ROOT / "firmware" / "lib" / "hear_platform" / "src" / "hear_prov_line.h"
    lib = _build("prov", '#include "%s"\n' % hdr + "const char *w_parse(const char *l, "
                 "hear_prov_t *p){return hear_prov_parse(l, p);}\n")
    lib.w_parse.restype = ctypes.c_char_p
    return lib


class _Prov(ctypes.Structure):
    _fields_ = [("node", ctypes.c_char * 24), ("cls", ctypes.c_char * 24), ("n", ctypes.c_int),
                ("ssid", (ctypes.c_char * 33) * 8), ("psk", (ctypes.c_char * 65) * 8),
                ("ap_pass", ctypes.c_char * 65), ("push_host", ctypes.c_char * 96),
                ("push_token", ctypes.c_char * 129), ("admin_token", ctypes.c_char * 129)]


def test_the_usb_record_carries_the_stored_tokens_as_the_firmware_parses_them(tmp_path, provlib):
    store = str(tmp_path / "store")
    NT.issue("nyquist", store=store)
    line = NT.usb_line("nyquist", "xiao-s3-pps", [("home", "password1")], store=store,
                       push_host="api.example.test")
    values = NT.read_store("nyquist", store)
    p = _Prov()
    assert provlib.w_parse(line.encode(), ctypes.byref(p)) is None
    assert (p.node, p.push_host) == (b"nyquist", b"api.example.test")
    assert p.push_token.decode() == values["HEAR_PUSH_TOKEN"]
    assert p.admin_token.decode() == values["HEAR_ADMIN_TOKEN"]
    assert p.ap_pass.decode() == values["HEAR_AP_PASS"]
    # A second record reuses the stored admin token and AP password rather than minting new ones.
    NT.usb_line("nyquist", "xiao-s3-pps", [("home", "password1")], store=store)
    assert NT.read_store("nyquist", store) == values


class _FakeNode:
    """The node's HTTP as docs/hear-node-push-tokens.md specifies it; records every request."""

    def __init__(self, caps, answer_sha=None):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        fake = self
        self.requests = []
        self.caps, self.answer_sha = caps, answer_sha

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, doc):
                body = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                fake.requests.append(("GET", self.path, None, None))
                self._json(200, {"node": "nyquist", "fw": "test", "caps": fake.caps})

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                fake.requests.append(("POST", self.path, self.headers.get("X-Hear-Auth"), body))
                token = bytes.fromhex(body.split(b" ")[0].split(b"=")[1].decode())
                sha = fake.answer_sha or hashlib.sha256(token).hexdigest()
                self._json(200, {"push": {"src": "nvs", "sha256": sha}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return "%s:%d" % self.server.server_address

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def test_net_set_refuses_firmware_without_the_route_and_sends_nothing(tmp_path):
    store = str(tmp_path / "store")
    NT.issue("nyquist", store=store)
    node = _FakeNode(caps=[])
    with node as host:
        with pytest.raises(NT.TokenError, match="does not advertise prov_push_token_v1"):
            NT.set_over_net("nyquist", host, admin_token="adm", store=store)
    assert [r[0] for r in node.requests] == ["GET"]


def test_net_set_posts_the_token_once_and_checks_the_nodes_hash(tmp_path):
    store = str(tmp_path / "store")
    NT.issue("nyquist", store=store)
    token = NT.read_store("nyquist", store)["HEAR_PUSH_TOKEN"]
    node = _FakeNode(caps=["prov_push_token_v1"])
    with node as host:
        got = NT.set_over_net("nyquist", host, admin_token="adm", store=store)
    assert got == hashlib.sha256(token.encode()).hexdigest()
    assert [(r[0], r[1], r[2]) for r in node.requests] == [
        ("GET", "/status", None), ("POST", "/prov/push-token", "adm")]
    assert node.requests[1][3] == NT.net_body(token)
    line = "ptoken=" + token.encode().hex()
    assert node.requests[1][3] == ("%s crc=%08x" % (line, zlib.crc32(line.encode()))).encode()


def test_net_set_fails_when_the_node_stored_something_else(tmp_path):
    store = str(tmp_path / "store")
    NT.issue("nyquist", store=store)
    with _FakeNode(caps=["prov_push_token_v1"], answer_sha="0" * 64) as host:
        with pytest.raises(NT.TokenError, match="stored a token whose sha256 is not this store's"):
            NT.set_over_net("nyquist", host, admin_token="adm", store=store)


def test_canonical_items_under_the_shared_token_may_name_only_the_frames_node(tmp_path, spoolfw):
    from hear.ingest import envelope as EV
    frame = json.loads((ROOT / "contracts" / "fixtures" / "hear.ingest.batch.v1"
                        / "item-identity-mismatch.json").read_text(encoding="utf-8"))
    frame.pop("credential", None)
    for item, device in zip(frame["messages"], ("nyquist", "kasami")):
        item["site_id"], item["device_id"] = SITE, device
        item["event_id"] = EV.derive_event_id(item)
    adapter = _node_adapter(tmp_path, nodes={"kasami": KAS_TOKEN})
    with box2_server(adapter) as addr:
        status, receipt = _post_batch_as(addr, json.dumps(frame).encode(), "canon.1", spoolfw,
                                         TOKEN)
    assert status == 200, receipt
    assert [(r["status"], r["reasons"]) for r in receipt["results"]] == [
        ("accepted", []), ("refused", ["item_identity_mismatch"])]
    assert _stored_events(adapter) == [("nyquist", "fleet:hear-node")]


def _canonical_frame(frame_device, item_devices):
    from hear.ingest import envelope as EV
    frame = json.loads((ROOT / "contracts" / "fixtures" / "hear.ingest.batch.v1"
                        / "item-identity-mismatch.json").read_text(encoding="utf-8"))
    frame.pop("credential", None)
    frame["device_id"] = frame_device
    for item, device in zip(frame["messages"], item_devices):
        item["site_id"], item["device_id"] = SITE, device
        item["event_id"] = EV.derive_event_id(item)
    return frame


@pytest.mark.parametrize("frame_device", ["", "   ", 7, None])
def test_the_shared_token_with_no_frame_device_is_refused_not_left_unbound(tmp_path, spoolfw,
                                                                         frame_device):
    # Unbound, the shared token used to fall through to site scope and write items as any
    # device, a superseded one included (200, both items accepted as kasami).
    adapter = _node_adapter(tmp_path, nodes={"kasami": KAS_TOKEN})
    frame = _canonical_frame(frame_device, ("kasami", "kasami"))
    with box2_server(adapter) as addr:
        status, body = _post_batch_as(addr, json.dumps(frame).encode(), "canon.2", spoolfw,
                                      TOKEN)
    assert (status, body["code"]) == (422, "device_id_required")
    assert _stored_events(adapter) == []


def test_the_shared_token_naming_its_frame_device_still_writes(tmp_path, spoolfw):
    adapter = _node_adapter(tmp_path, nodes={"kasami": KAS_TOKEN})
    frame = _canonical_frame("nyquist", ("nyquist", "nyquist"))
    with box2_server(adapter) as addr:
        status, receipt = _post_batch_as(addr, json.dumps(frame).encode(), "canon.3", spoolfw,
                                         TOKEN)
    assert status == 200, receipt
    assert [r["status"] for r in receipt["results"]] == ["accepted", "accepted"]
    assert _stored_events(adapter) == [("nyquist", "fleet:hear-node")] * 2


def test_the_ledger_remembers_shared_writers_across_a_restart(tmp_path, spoolfw):
    adapter = _node_adapter(tmp_path, nodes={"kasami": KAS_TOKEN})
    raw, key = _fw_batch(spoolfw)
    with box2_server(adapter) as addr:
        assert _post_batch_as(addr, raw, key, spoolfw, TOKEN)[0] == 200
    restarted = _node_adapter(tmp_path, nodes={"kasami": KAS_TOKEN})
    health = restarted.credentials_health()
    assert (health["last_use"], health["shared_devices_on_record"]) == ({}, ["nyquist"])


def test_check_refuses_while_a_silent_node_is_on_record_with_the_shared_token(tmp_path):
    health = _health(["kasami"], {"kasami": {"credential": "device", "at": "t"}})
    health["credentials"]["shared_devices_on_record"] = ["nyquist"]
    got = _run_tool(tmp_path, "check", "kasami", stdin=json.dumps(health))
    assert got.returncode == 1
    assert got.stdout == ("not yet: nyquist has written with the shared token (ledger) and is "
                          "not in this list\n")


def _live_credentials(tmp_path):
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"credentials": [
        {"principal_id": "fleet:hear-node", "site_id": SITE, "scope": "site",
         "permissions": ["ingest:write", "clip:write"], "key_id": "ingest-api-key",
         "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest()},
        {"principal_id": "gateway:box2", "site_id": SITE, "scope": "site",
         "permissions": ["ingest:write"], "key_id": "gateway-box2",
         "token_sha256": "c" * 64}]}), encoding="utf-8")
    return old


def test_keep_marks_only_the_named_fleet_key_and_keeps_a_gateway_credential(tmp_path):
    store = str(tmp_path / "store")
    NT.issue("nyquist", store=store)
    got = _run_tool(tmp_path, "credentials", "--site", SITE, "--keep",
                    str(_live_credentials(tmp_path)), "--shared-key-id", "ingest-api-key",
                    "nyquist")
    assert got.returncode == 0, got.stderr
    rows = json.loads(got.stdout)["credentials"]
    assert [(r["principal_id"], r["scope"], r.get("legacy_shared", False)) for r in rows] == [
        ("fleet:hear-node", "site", True), ("gateway:box2", "site", False),
        ("node:nyquist", "device", False)]


def test_keep_refuses_a_shared_key_id_that_is_not_there(tmp_path):
    store = str(tmp_path / "store")
    NT.issue("nyquist", store=store)
    got = _run_tool(tmp_path, "credentials", "--site", SITE, "--keep",
                    str(_live_credentials(tmp_path)), "--shared-key-id", "nope", "nyquist")
    assert (got.returncode, got.stdout) == (2, "")
    assert "holds no credential with key_id nope" in got.stderr


def test_healthz_reads_the_shared_writer_record_at_most_once_a_minute(tmp_path, spoolfw):
    now = [1000.0]
    adapter = _node_adapter(tmp_path, nodes={"kasami": KAS_TOKEN}, health_clock=lambda: now[0])
    real = adapter.durable_store.batch_devices_for_principals
    reads = []

    def recording(principals):
        reads.append(list(principals))
        return real(principals)

    adapter.durable_store.batch_devices_for_principals = recording
    assert adapter.credentials_health()["shared_devices_on_record"] == []
    raw, key = _fw_batch(spoolfw)
    with box2_server(adapter) as addr:
        assert _post_batch_as(addr, raw, key, spoolfw, TOKEN)[0] == 200
    now[0] = 1059.0
    assert adapter.credentials_health()["shared_devices_on_record"] == []
    now[0] = 1060.0
    assert adapter.credentials_health()["shared_devices_on_record"] == ["nyquist"]
    assert reads == [["fleet:hear-node"], ["fleet:hear-node"]]


def test_the_shared_writer_query_is_served_from_an_index(tmp_path):
    store = HR.SqliteDurableRecordStore(str(tmp_path / "rx.sqlite3"))
    con = sqlite3.connect(store.path)
    try:
        plan = " ".join(r[-1] for r in con.execute(
            "EXPLAIN QUERY PLAN SELECT DISTINCT device_id FROM batch_events "
            "WHERE principal_id IN (?) ORDER BY device_id", ("fleet:hear-node",)))
    finally:
        con.close()
    assert "COVERING INDEX batch_events_principal_device" in plan



# --------------------------------------------------------------- a purged clip_key says why

def test_reinit_of_a_clip_purged_for_speech_says_speech(tmp_path, clipfw):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        clip = FwClip(clipfw, 240479190, _speech_clip())
        assert clip.init(addr)[0] == 201
        assert clip.chunks_and_complete(addr)[1]["reason"] == "SPEECH_DETECTED"
        status, body = FwClip(clipfw, 240479190, _speech_clip()).init(addr)
    assert (status, body["code"], body["purge_reason"]) == (409, "clip_key_purged",
                                                            "SPEECH_DETECTED")


def test_twin_reinit_of_a_clip_purged_fail_closed_says_the_fail_closed_reason(tmp_path, clipfw):
    adapter = _adapter(tmp_path, vad=HR._UnavailableVad("test", "detector fault"))
    with box2_server(adapter) as addr:
        clip = FwClip(clipfw, 240479191, _noise_clip())
        assert clip.init(addr)[0] == 201
        assert clip.chunks_and_complete(addr)[1]["reason"] == "vad_inference_error"
        status, body = FwClip(clipfw, 240479191, _noise_clip()).init(addr)
    assert (status, body["code"], body["purge_reason"]) == (409, "clip_key_purged",
                                                            "vad_inference_error")


def test_twin_a_clip_never_purged_has_no_purge_reason_anywhere(tmp_path, clipfw):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD())
    with box2_server(adapter) as addr:
        clip = FwClip(clipfw, 240479192, _noise_clip())
        assert clip.init(addr)[0] == 201
        assert clip.chunks_and_complete(addr)[1]["state"] == "promoted"
        status, body = FwClip(clipfw, 240479192, _noise_clip()).init(addr)
    assert (status, body["code"], "purge_reason" in body) == (409, "clip_key_already_stored", False)


# --------------------------------------------------------------- the periodic health record (#316)

def _fw_health(spoolfw, *, with_health=1, sd=0, seq=5, up=740):
    body = ctypes.create_string_buffer(8192)
    key = ctypes.create_string_buffer(128)
    spoolfw.w_health.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint32, ctypes.c_uint32,
                                 ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
    n = spoolfw.w_health(with_health, sd, seq, up, body, len(body), key, len(key))
    assert n > 0
    return body.raw[:n], key.value.decode()


def _stored(adapter):
    con = sqlite3.connect(adapter.durable_store.path)
    try:
        return [(k, json.loads(e)) for k, e in
                con.execute("SELECT kind, envelope_json FROM batch_events ORDER BY rowid")]
    finally:
        con.close()


HEALTH = {"sd": False, "drop_s": 43, "drop_samples": 112256, "heap_free": 89852,
          "heap_min": 25576, "loop_max_ms": 453, "gps_sats": 9}


def test_a_cardless_nodes_health_record_is_accepted_and_kept_as_a_heartbeat(tmp_path, spoolfw):
    raw, key = _fw_health(spoolfw)
    assert key.startswith("kasami.0011223344556677.h5.")
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), batch_audio="refuse")
    with box2_server(adapter) as addr:
        status, receipt = _post_batch(addr, raw, key, spoolfw)
    assert status == 200, receipt
    assert (receipt["batch_id"], [r["status"] for r in receipt["results"]],
            receipt["ack_through_index"]) == ("kasami-0011223344556677-h5", ["accepted"], 0)
    [(kind, env)] = _stored(adapter)
    assert (kind, env["device_id"], env["payload"]["health"]) == ("heartbeat", "kasami", HEALTH)
    assert env["clock"] == {"valid": True, "tier": "gps_pps", "sigma_ns": 41000}


def test_twin_a_heartbeat_without_the_block_is_accepted_and_carries_none(tmp_path, spoolfw):
    raw, key = _fw_health(spoolfw, with_health=0)
    assert b'"health"' not in raw
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), batch_audio="refuse")
    with box2_server(adapter) as addr:
        status, receipt = _post_batch(addr, raw, key, spoolfw)
    assert (status, [r["status"] for r in receipt["results"]]) == (200, ["accepted"])
    [(kind, env)] = _stored(adapter)
    assert (kind, "health" in env["payload"]) == ("heartbeat", False)


def test_successive_health_records_a_minute_apart_are_distinct_events(tmp_path, spoolfw):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), batch_audio="refuse")
    with box2_server(adapter) as addr:
        for seq, up in ((5, 740), (6, 800)):
            raw, key = _fw_health(spoolfw, seq=seq, up=up, sd=1)
            assert _post_batch(addr, raw, key, spoolfw)[0] == 200
    got = _stored(adapter)
    assert [(k, e["payload"]["uptime_s"], e["payload"]["health"]["sd"]) for k, e in got] == [
        ("heartbeat", 740, True), ("heartbeat", 800, True)]


def test_twin_the_same_record_under_a_new_batch_is_one_event(tmp_path, spoolfw):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), batch_audio="refuse")
    with box2_server(adapter) as addr:
        for seq in (5, 6):
            raw, key = _fw_health(spoolfw, seq=seq, up=740)
            assert _post_batch(addr, raw, key, spoolfw)[0] == 200
    assert [e["payload"]["uptime_s"] for _, e in _stored(adapter)] == [740]


@pytest.mark.parametrize("field,value", [("drop_s", -1), ("heap_min", "25576"), ("sd", 0)])
def test_a_malformed_health_block_refuses_the_item_and_stores_nothing(tmp_path, spoolfw,
                                                                       field, value):
    raw, key = _fw_health(spoolfw)
    frame = json.loads(raw)
    frame["messages"][0]["health"][field] = value
    bad = json.dumps(frame, separators=(",", ":")).encode()
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), batch_audio="refuse")
    with box2_server(adapter) as addr:
        status, receipt = _post_batch(addr, bad, key + "x", spoolfw)
    assert (status, receipt["counts"]["refused"], receipt["counts"]["accepted"]) == (200, 1, 0)
    assert _stored(adapter) == []


def _fw_spool(spoolfw, batch_seq):
    body = ctypes.create_string_buffer(8192)
    key = ctypes.create_string_buffer(128)
    spoolfw.w_spool.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_char_p,
                                ctypes.c_size_t, ctypes.c_char_p]
    n = spoolfw.w_spool(batch_seq, batch_seq, body, len(body), key)
    assert n > 0
    return body.raw[:n], key.value.decode()


def _gaps(adapter):
    return sum(adapter.metrics._metrics["ingest_sequence_gaps_total"].samples.values())


def _send_all(adapter, spoolfw, posts):
    with box2_server(adapter) as addr:
        for raw, key in posts:
            status, receipt = _post_batch(addr, raw, key, spoolfw)
            assert (status, [r["status"] for r in receipt["results"]]) == (200, ["accepted"])


def test_a_lost_spool_batch_is_still_a_gap_with_health_records_between(tmp_path, spoolfw):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), batch_audio="refuse")
    posts = [_fw_spool(spoolfw, s) for s in range(1, 11)]
    # numbered 11, the record would stand in for the spool batch 11 that never arrived
    posts.append(_fw_health(spoolfw, seq=11, up=700))
    posts.append(_fw_spool(spoolfw, 12))
    _send_all(adapter, spoolfw, posts)
    assert _gaps(adapter) == 1


def test_twin_lost_health_records_are_not_gaps(tmp_path, spoolfw):
    adapter = _adapter(tmp_path, vad=PP.BandEnergyVAD(), batch_audio="refuse")
    posts = [_fw_spool(spoolfw, s) for s in range(1, 4)]
    posts += [_fw_health(spoolfw, seq=1, up=700), _fw_health(spoolfw, seq=9, up=1180)]  # 2..8 lost
    posts += [_fw_spool(spoolfw, s) for s in range(4, 7)]
    _send_all(adapter, spoolfw, posts)
    assert _gaps(adapter) == 0
