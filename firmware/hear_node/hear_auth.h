// Which requests a hear node answers without its admin token, and how the token is checked.
// Pure C so tests/test_firmware_route_auth.py compiles and runs these exact decisions; the sketch
// calls them from ONE middleware that sees every request before its handler, so a route added
// later is covered by default rather than by remembering a guard line.
//
// ⚠️DEFAULT DENY. Only the routes in hear_open_routes[] are answered without the token. Audio
// (/audio, /sd clips), detections, the boot log, raw GPS, DSP/test-point probes and the pin map
// all need it. /status stays open because fleet health tooling reads it, and serves a trimmed
// document unless the request carries the token.
//
// ⚠️HEADER ONLY. The token travels as `X-Hear-Auth: <token>`. The old `?token=` form put it in
// URLs, which land in shell history, proxy logs and browser history.
#pragma once
#include <stdint.h>
#include <stddef.h>
#include <string.h>

#define HEAR_AUTH_HEADER "X-Hear-Auth"

enum { HEAR_ROUTE_OPEN = 0, HEAR_ROUTE_ADMIN = 1, HEAR_ROUTE_OTA = 2 };

// Answered to anyone. `get_only` routes are open for GET (and HEAD) only: POST /gate writes the
// gate floor and needs the token.
typedef struct { const char *uri; uint8_t get_only; } hear_open_route_t;
static const hear_open_route_t hear_open_routes[] = {
  {"/", 1},
  {"/status", 1},
  {"/gate", 1},      // watch.py polls GET /gate on neighbours, unattended
};

// method_is_read: the request is a GET or HEAD.
static inline int hear_route_class(const char *uri, int method_is_read) {
  if (!uri) return HEAR_ROUTE_ADMIN;
  // /update authenticates inside its upload handler, at UPLOAD_FILE_START, before a byte of flash
  // is written; a body is parsed before any middleware runs, so the decision cannot live here.
  if (strcmp(uri, "/update") == 0) return HEAR_ROUTE_OTA;
  for (size_t i = 0; i < sizeof hear_open_routes / sizeof hear_open_routes[0]; i++) {
    if (strcmp(uri, hear_open_routes[i].uri) != 0) continue;
    if (hear_open_routes[i].get_only && !method_is_read) return HEAR_ROUTE_ADMIN;
    return HEAR_ROUTE_OPEN;
  }
  return HEAR_ROUTE_ADMIN;
}

// Constant-time compare of the presented token against the configured one. A node with no
// configured token accepts NOTHING (fails closed). Every byte of the longer operand is touched.
static inline int hear_token_ok(const char *want, const char *given) {
  size_t wn = want ? strlen(want) : 0;
  size_t gn = given ? strlen(given) : 0;
  if (!wn) return 0;
  size_t n = wn > gn ? wn : gn;
  uint32_t diff = (uint32_t)(wn ^ gn);
  for (size_t i = 0; i < n; i++) {
    unsigned char a = i < wn ? (unsigned char)want[i] : 0;
    unsigned char b = i < gn ? (unsigned char)given[i] : 0;
    diff |= (uint32_t)(a ^ b);
  }
  return diff == 0;
}

// May this /update proceed? With a token configured: only with that token, on any link. With no
// token configured (an unenrolled node or one whose NVS lost it): only over the node's own
// fallback access point, which only a person next to the node can join (password on USB serial).
// That keeps every node recoverable -- token OTA, AP recovery OTA, or USB -- without leaving a
// tokenless reflash open to anything on the site network.
static inline int hear_ota_allowed(int token_configured, int token_ok, int via_fallback_ap) {
  if (token_configured) return token_ok ? 1 : 0;
  return via_fallback_ap ? 1 : 0;
}

// The fallback-AP password of a node that was never given one by enroll.py: 2*4*n hex characters
// from n words of the hardware RNG, drawn once and kept in NVS. It used to be derived from the
// node's MAC, which the AP itself broadcasts as its BSSID, so anyone in radio range could compute
// it. Returns the length written (0 when cap is too small).
static inline size_t hear_ap_pass_hex(const uint32_t *words, int n, char *out, size_t cap) {
  static const char hx[] = "0123456789abcdef";
  size_t need = (size_t)n * 8u;
  if (!out || n <= 0 || cap < need + 1) return 0;
  for (int i = 0; i < n; i++)
    for (int k = 0; k < 8; k++)
      out[i * 8 + k] = hx[(words[i] >> (28 - 4 * k)) & 0xFu];
  out[need] = 0;
  return need;
}
