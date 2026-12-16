"""The node's admin-auth WIRING, compiled from the sketch and driven like requests.

tests/test_firmware_route_auth.py proves the policy in hear_auth.h. This file proves the sketch
uses it: the setup() lines that install the gate (collectHeaders + addMiddleware), the
hear_auth_ok / hear_req_via_ap / hear_ota_auth_ok / hear_ota_recovery_open functions, and
h_status()'s choice of the full or trimmed /status -- all the sketch's own text, against a fake
WebServer and WiFi. Deleting the addMiddleware call, making hear_req_via_ap() always true, or
calling status_json(true) each turns a test here red.
"""
import ctypes
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FW = ROOT / "firmware" / "hear_node"
INO = FW / "hear_node.ino"


def _sketch_parts():
    src = INO.read_text(encoding="utf-8")
    i = src.index("#ifndef HEAR_REQUIRE_ADMIN_AUTH")
    j = src.index("#define HEAR_REQUIRE_AUTH()")
    funcs = src[i:src.index("\n", j) + 1]
    a = src.index("  const char *auth_headers[] = {HEAR_AUTH_HEADER};")
    b = src.index("  http.begin();", a) + len("  http.begin();")
    gate = src[a:b]
    k = src.index("static void h_status() {")
    status = src[k:src.index("\n", k) + 1]
    return funcs, gate, status


HARNESS = r"""
#include <functional>
#include <string>
#include <vector>
#include <cstring>
#include "hear_auth.h"

struct String {
  std::string v;
  String() {}
  String(const char *c) : v(c) {}
  const char *c_str() const { return v.c_str(); }
};
struct IPAddress {
  unsigned a = 0;
  bool operator==(const IPAddress &o) const { return a == o.a; }
};
enum { WIFI_MODE_NULL = 0, WIFI_MODE_STA = 1, WIFI_MODE_AP = 2, WIFI_MODE_APSTA = 3 };
static int sim_mode = WIFI_MODE_STA;
static IPAddress sim_ap_ip, sim_local_ip;
struct { int getMode() { return sim_mode; } IPAddress softAPIP() { return sim_ap_ip; } } WiFi;

enum HTTPMethod { HTTP_GET, HTTP_HEAD, HTTP_POST };
struct WebClient { IPAddress localIP() { return sim_local_ip; } };
class WebServer;
namespace Middleware {
typedef std::function<bool()> Callback;
typedef std::function<bool(WebServer &, Callback)> Function;
}
class WebServer {
 public:
  std::string uri_, hdr_name, hdr_val, body; HTTPMethod method_ = HTTP_GET;
  bool has_hdr = false; int code = 0, handler_ran = 0, collected = 0;
  std::vector<Middleware::Function> mw;
  void collectHeaders(const char **names, int n) {
    for (int i = 0; i < n; i++) if (strcmp(names[i], HEAR_AUTH_HEADER) == 0) collected = 1;
  }
  bool hasHeader(const char *n) { return collected && has_hdr && hdr_name == n; }
  String header(const char *n) { return hasHeader(n) ? String(hdr_val.c_str()) : String(""); }
  String uri() { return String(uri_.c_str()); }
  HTTPMethod method() { return method_; }
  WebClient client() { return WebClient(); }
  void sendHeader(const char *, const char *) {}
  void send(int c, const char *, const char *b) { code = c; body = b; }
  void send(int c, const char *, const String &b) { code = c; body = b.v; }
  void addMiddleware(Middleware::Function f) { mw.push_back(f); }
  void begin() {}
  // One request through the installed chain; the route's own handler answers 200.
  void handle(size_t k = 0) {
    if (k < mw.size()) { mw[k](*this, [this, k]() { handle(k + 1); return true; }); return; }
    handler_ran = 1; code = 200;
  }
};
static WebServer http;
static std::string sim_token;
static const char *admin_token_runtime() { return sim_token.c_str(); }
static void logln(const char *) {}

%(funcs)s

static int sim_full = -1;
static String status_json(bool full) { sim_full = full ? 1 : 0; return String("{}"); }
%(status)s

extern "C" {
void sim_setup(void) {
%(gate)s
}
void sim_token_set(const char *t) { sim_token = t; }
void sim_net(int mode, int client_on_ap) {
  sim_mode = mode; sim_ap_ip.a = 0xC0A80401u;                  // the AP's own address
  sim_local_ip.a = client_on_ap ? sim_ap_ip.a : 0x0A000005u;   // the interface the client hit
}
// One request: the code it was answered with, and whether the route's handler ran.
int sim_request(const char *uri, int is_post, const char *auth, int *handler_ran) {
  http.uri_ = uri; http.method_ = is_post ? HTTP_POST : HTTP_GET;
  http.has_hdr = auth != nullptr; http.hdr_name = HEAR_AUTH_HEADER; http.hdr_val = auth ? auth : "";
  http.code = 0; http.handler_ran = 0;
  http.handle();
  *handler_ran = http.handler_ran;
  return http.code;
}
void sim_headers(const char *auth) {
  http.has_hdr = auth != nullptr; http.hdr_name = HEAR_AUTH_HEADER; http.hdr_val = auth ? auth : "";
}
int sim_auth_ok(void) { return hear_auth_ok(); }
int sim_via_ap(void) { return hear_req_via_ap(); }
int sim_ota_ok(void) { return hear_ota_auth_ok(); }
int sim_recovery_open(void) { return hear_ota_recovery_open(); }
int sim_status_full(void) { sim_full = -1; h_status(); return sim_full; }
}
"""


@pytest.fixture()
def w(tmp_path):
    cxx = shutil.which("c++") or shutil.which("g++")
    if cxx is None:
        pytest.skip("no C++ compiler on PATH: the auth wiring was NOT executed by this run")
    funcs, gate, status = _sketch_parts()
    (tmp_path / "h.cpp").write_text(
        HARNESS % {"funcs": funcs, "gate": gate, "status": status}, encoding="utf-8")
    so = tmp_path / "h.so"
    r = subprocess.run([cxx, "-std=c++17", "-O1", "-fPIC", "-shared", "-w", "-I", str(FW),
                        str(tmp_path / "h.cpp"), "-o", str(so)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-4000:]
    lib = ctypes.CDLL(str(so))
    lib.sim_request.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                                ctypes.POINTER(ctypes.c_int)]
    lib.sim_token_set.argtypes = [ctypes.c_char_p]
    lib.sim_headers.argtypes = [ctypes.c_char_p]
    lib.sim_token_set(b"node-admin-tok")
    lib.sim_net(1, 0)
    lib.sim_setup()
    return lib


def req(w, uri, auth=None, post=False):
    ran = ctypes.c_int()
    code = w.sim_request(uri, 1 if post else 0, auth, ctypes.byref(ran))
    return code, ran.value


STA, AP, APSTA = 1, 2, 3


class TestTheGateSetupInstalls:
    @pytest.mark.parametrize("uri", [b"/audio", b"/sd", b"/ls", b"/log", b"/gpsraw", b"/dsp",
                                     b"/tp", b"/detections", b"/pins", b"/prov/push-token",
                                     b"/not-a-route"])
    def test_a_data_route_without_the_header_is_401_and_never_reaches_its_handler(self, w, uri):
        assert req(w, uri) == (401, 0)

    def test_twin_the_right_header_reaches_the_handler(self, w):
        assert req(w, b"/audio", b"node-admin-tok") == (200, 1)

    def test_a_wrong_token_is_401(self, w):
        assert req(w, b"/audio", b"node-admin-to") == (401, 0)

    def test_the_status_and_root_pages_stay_open(self, w):
        assert (req(w, b"/status"), req(w, b"/")) == ((200, 1), (200, 1))

    def test_a_write_to_an_open_read_route_is_gated(self, w):
        assert req(w, b"/gate", post=True) == (401, 0)

    def test_update_is_passed_to_its_own_handler_which_decides(self, w):
        assert req(w, b"/update", post=True) == (200, 1)


class TestTheApRecoveryValve:
    def test_with_a_token_configured_ota_needs_the_token_even_on_the_ap(self, w):
        w.sim_net(APSTA, 1)
        w.sim_headers(None)
        assert (w.sim_via_ap(), w.sim_ota_ok(), w.sim_recovery_open()) == (1, 0, 0)

    def test_twin_with_the_token_ota_is_allowed(self, w):
        w.sim_headers(b"node-admin-tok")
        assert w.sim_ota_ok() == 1

    def test_no_token_and_a_client_on_the_ap_may_recover(self, w):
        w.sim_token_set(b"")
        w.sim_net(APSTA, 1)
        w.sim_headers(None)
        assert (w.sim_via_ap(), w.sim_ota_ok(), w.sim_recovery_open()) == (1, 1, 1)

    def test_no_token_but_the_client_came_in_over_the_site_network_is_refused(self, w):
        w.sim_token_set(b"")
        w.sim_net(APSTA, 0)
        w.sim_headers(None)
        assert (w.sim_via_ap(), w.sim_ota_ok(), w.sim_recovery_open()) == (0, 0, 1)

    def test_no_token_and_no_ap_is_refused_and_not_open(self, w):
        w.sim_token_set(b"")
        w.sim_net(STA, 1)
        w.sim_headers(None)
        assert (w.sim_via_ap(), w.sim_ota_ok(), w.sim_recovery_open()) == (0, 0, 0)

    def test_no_token_means_no_admin_route_whatever_the_header(self, w):
        w.sim_token_set(b"")
        assert (req(w, b"/audio", b""), req(w, b"/audio")) == ((401, 0), (401, 0))


class TestStatusDetail:
    def test_status_without_the_header_is_the_trimmed_one(self, w):
        w.sim_headers(None)
        assert w.sim_status_full() == 0

    def test_twin_with_the_header_it_is_the_full_one(self, w):
        w.sim_headers(b"node-admin-tok")
        assert w.sim_status_full() == 1

    def test_a_query_string_token_is_not_the_header(self, w):
        # ?token= never becomes a header: a request carrying only that is the trimmed /status.
        w.sim_headers(None)
        assert (w.sim_auth_ok(), w.sim_status_full()) == (0, 0)
