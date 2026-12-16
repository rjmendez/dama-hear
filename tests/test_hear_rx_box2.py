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
import shutil
import socket
import subprocess
import sys
import threading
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
        " char *o, size_t c){"
        " return hear_clip_init_body(d, n, b, s, bn, cb, ch, src, u, o, c);}\n"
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

    def __init__(self, fw, sample: int, wav: bytes):
        self.fw, self.wav = fw, wav
        self.basename = "%s-%s-%010d.wav" % (NODE, BOOT, sample)
        out = ctypes.create_string_buffer(64)
        fw.w_upload_id(NODE.encode(), BOOT.encode(), sample, out)
        self.upload_id = out.value.decode()
        self.init_body = _s(fw.w_init_body, NODE.encode(), NODE.encode(), BOOT.encode(), sample,
                            self.basename.encode(), len(wav), fw.w_chunk_bytes(),
                            fw.w_str(5), self.upload_id.encode()).encode()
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
def box2_server(adapter):
    store = HR.HeartbeatReceiverStore(HR._NoCacheClient(), redis_target="none",
                                      durable_store=adapter.durable_store)
    server = HR.create_server("127.0.0.1", 0, store, batch_adapter=adapter,
                              socket_timeout_s=5.0, legacy_routes=False, loopback_only=True)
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
    with pytest.raises(ValueError, match=r"audio max age must be in \(0, 86400\] seconds"):
        AG.AudioRetention(pool_root="/nonexistent", raw_trees=[], max_age_s=86401)
    assert AG.AudioRetention(pool_root="/nonexistent", raw_trees=[],
                             max_age_s=86400).max_age_s == 86400.0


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
    assert health["privacy"]["audio_retention"]["max_age_s"] == 86400.0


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
                                  "hear_rx_rollback.sh"])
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
    assert (args.audio_max_age_s, args.audio_sweep_interval_s) == (86400.0, 300.0)
    assert (args.audio_cap_bytes, args.max_rss_mb) == (268435456, 400)
    assert (args.durable_store, args.durable_replay_interval_s) == ("sqlite", 0.0)


def test_rc_services_are_disabled_by_default():
    for name in ("hear_rx", "hear_rx_tunnel"):
        assert ": ${%s_enable:=NO}" % name in (BOX2 / name).read_text(encoding="utf-8")
    # twin: the receiver's own parser default is the permissive k8s one, so the rc flags matter
    assert (HR.parse_args([]).vad_engine, HR.parse_args([]).loopback_only) == ("auto", False)
