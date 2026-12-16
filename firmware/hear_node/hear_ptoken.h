#pragma once
// Changing ONLY a node's push token, over the network or USB, without resending the whole PROV
// record and without a reboot (docs/hear-node-push-tokens.md, "Firmware changes needed").
//
//   POST /prov/push-token   body:  ptoken=<hex of token> crc=<8 hex>
//   USB                     line:  PROV SET ptoken=<hex of token> crc=<8 hex>
//
// The framing is the PROV line's own (hear_prov_line.h): hex-encoded value, CRC-32 (zlib) of
// everything before " crc=". On USB the "PROV SET " prefix is NOT part of the signed text, so the
// two carry byte-identical signed bodies and tools/hear_node_token.py's net_body() serves both.
// Pure C: tests/test_firmware_push_token.py compiles and runs this file.

#include <stddef.h>
#include <string.h>
#include "hear_prov_line.h"

#define HEAR_PTOKEN_BODY_MAX (7 + 2 * HEAR_PROV_TOKEN_MAX + 13)   // "ptoken=" hex " crc=" 8
#define HEAR_PTOKEN_USB_PREFIX "PROV SET "
#define HEAR_PTOKEN_CAP "prov_push_token_v1"

// Parses one signed body of exactly `n` bytes (a single trailing CR/LF is tolerated). On success
// writes the token (NUL-terminated, 1..HEAR_PROV_TOKEN_MAX bytes) to out and returns NULL; else
// returns why. out must hold HEAR_PROV_TOKEN_MAX + 1 bytes.
static inline const char *hear_ptoken_parse(const char *body, size_t n, char *out, size_t cap) {
  char line[HEAR_PTOKEN_BODY_MAX + 1];
  if (!body || !out || cap < HEAR_PROV_TOKEN_MAX + 1) return "internal";
  out[0] = 0;
  while (n && (body[n - 1] == '\n' || body[n - 1] == '\r')) n--;
  if (n > HEAR_PTOKEN_BODY_MAX) return "body too long";
  if (memchr(body, 0, n)) return "NUL in body";
  memcpy(line, body, n);
  line[n] = 0;
  const char *why = NULL;
  const char *end = hear_prov_signed_end(line, &why);
  if (!end) return why;
  if (strncmp(line, "ptoken=", 7) != 0) return "not a ptoken body";
  const char *h = line + 7;
  size_t hn = (size_t)(end - h);
  if (hn == 0) return "empty token";
  char tok[HEAR_PROV_TOKEN_MAX + 1];
  int len = hear_prov_unhex(h, hn, tok, sizeof tok);
  if (len < 0) return "bad hex";
  for (int i = 0; i < len; i++) {
    unsigned char c = (unsigned char)tok[i];
    if (c <= ' ' || c == 0x7f) return "whitespace or control byte in token";
  }
  memcpy(out, tok, (size_t)len + 1);
  return NULL;
}

// Is this USB line a single-field push-token update? (It must be routed here BEFORE the full PROV
// record parser, which would refuse it.)
static inline int hear_ptoken_is_usb(const char *line) {
  return line && strncmp(line, HEAR_PTOKEN_USB_PREFIX, sizeof HEAR_PTOKEN_USB_PREFIX - 1) == 0;
}

static inline const char *hear_ptoken_parse_usb(const char *line, char *out, size_t cap) {
  if (!hear_ptoken_is_usb(line)) return "not a PROV SET line";
  const char *b = line + sizeof HEAR_PTOKEN_USB_PREFIX - 1;
  return hear_ptoken_parse(b, strlen(b), out, cap);
}
