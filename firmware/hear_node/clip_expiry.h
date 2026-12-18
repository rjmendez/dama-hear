// 24 h expiry of the clips on the card (owner rule: audio is kept 24 h at most). Pure C so
// tests/test_firmware_clip_expiry.py compiles and runs the same decisions hear_node.ino makes.
//
// A clip's name carries (boot sequence, sample index), not a time, and the node never sets the
// system clock, so FAT modification times are not a time base either. A clip's age therefore comes
// from its OWN detection row: dets.csv / dets-prev.csv name the clip in the `clip` column beside
// that detection's `utc_us`. Columns are located by NAME in each file's header, so a file written
// under an older header is read by its own layout, and a file with no such columns names nothing.
//
// Clips of the running boot are also dated from their sample index through the boot's own
// (UTC, sample) anchors, because a just-written clip has no row yet.
//
// ⚠️NOTHING IS DELETED UNTIL THIS NODE'S OWN TIME IS TRUSTWORTHY. Once it is, a clip whose time is
// unknown (no row, a row stamped 0, or a stamp in the future) counts as expired: it cannot be
// shown to be younger than 24 h, and the rule is a maximum.
#pragma once
#include <stdint.h>
#include <string.h>
#include "clip_order.h"

#define CE_MAX_AGE_US        (24LL * 3600LL * 1000000LL)
// A row stamp further than this ahead of the node's own clock is not a time; it is unknown.
#define CE_FUTURE_SLACK_US   (60LL * 1000000LL)
// 2026-01-01T00:00:00Z. A stamp before this is a clock that never locked, not a date.
#define CE_UTC_FLOOR_US      1767225600000000LL

enum { CE_WAIT = 0, CE_KEEP = 1, CE_EXPIRE = 2 };

// 1 when nm is a basename the expiry may delete: a flat "<something>.wav", nothing else. The
// caller only ever offers names listed under CLIP_DIR, so CSVs, gate.cfg and the spool, which
// live elsewhere, never reach this; a stray non-WAV inside CLIP_DIR is left alone too.
static inline int ce_is_clip_name(const char *nm) {
  size_t n = nm ? strlen(nm) : 0;
  if (n <= 4) return 0;
  if (strchr(nm, '/') || strchr(nm, '\\')) return 0;
  if (nm[0] == '.') return 0;
  return strcmp(nm + n - 4, ".wav") == 0;
}

// Field `idx` (0-based) of a comma-separated line into out (NUL-terminated, truncated to n-1).
// Returns 1 when the line has that field. Stops at CR/LF. No quoting: the node writes none.
static inline int ce_csv_field(const char *line, int idx, char *out, size_t n) {
  if (!line || idx < 0 || !out || !n) return 0;
  const char *p = line;
  for (int i = 0; i < idx; i++) {
    while (*p && *p != ',' && *p != '\n' && *p != '\r') p++;
    if (*p != ',') return 0;
    p++;
  }
  size_t k = 0;
  while (p[k] && p[k] != ',' && p[k] != '\n' && p[k] != '\r') k++;
  size_t c = k < n - 1 ? k : n - 1;
  memcpy(out, p, c);
  out[c] = 0;
  return 1;
}

// The `utc_us` and `clip` column indices of a dets header line. Returns 1 only when both exist.
static inline int ce_header_cols(const char *hdr, int *utc_col, int *clip_col) {
  int u = -1, c = -1;
  char f[32];
  for (int i = 0; i < 64; i++) {
    if (!ce_csv_field(hdr, i, f, sizeof f)) break;
    if (strcmp(f, "utc_us") == 0 && u < 0) u = i;
    else if (strcmp(f, "clip") == 0 && c < 0) c = i;
  }
  if (utc_col) *utc_col = u;
  if (clip_col) *clip_col = c;
  return u >= 0 && c >= 0;
}

// One data row -> (utc_us, clip basename). Returns 1 when the row names a clip; *utc_us is 0 when
// the row's stamp is absent, not a number, or before CE_UTC_FLOOR_US.
static inline int ce_row(const char *line, int utc_col, int clip_col,
                         int64_t *utc_us, char *base, size_t n) {
  char f[96];
  if (!ce_csv_field(line, clip_col, f, sizeof f) || !f[0]) return 0;
  const char *b = strrchr(f, '/');
  b = b ? b + 1 : f;
  if (!ce_is_clip_name(b)) return 0;
  size_t bl = strlen(b);
  if (bl >= n) return 0;
  memcpy(base, b, bl + 1);
  int64_t v = 0;
  char u[24];
  int ok = ce_csv_field(line, utc_col, u, sizeof u) && u[0];
  for (const char *q = u; ok && *q; q++) {
    if (*q < '0' || *q > '9') { ok = 0; break; }
    v = v * 10 + (*q - '0');
    if (v > 4102444800000000LL) { ok = 0; break; }   // past 2100: not a stamp
  }
  *utc_us = (ok && v >= CE_UTC_FLOOR_US) ? v : 0;
  return 1;
}

// What to do with one clip, from what the node knows about it. This is the ONE call
// clip_expiry_tick() makes per clip, so these inputs are the whole decision.
//   time_ok     the node's own UTC is trustworthy now (GPS-anchored, holdover or locked)
//   now_us      that UTC
//   this_boot   the clip was written by the running boot (its random tag)
//   row_utc     utc_us of the dets row naming the clip, 0 = no dated row (yet)
//   sample_utc  this boot only: the clip's sample index through the running boot's (UTC, sample)
//               anchors, 0 = not mappable. A clip just written has no row for up to ~10 s, so
//               without this a node up for more than 24 h would delete its newest clip.
//
// The clip's time is the row's, else (this boot) the sample's; a time more than
// CE_FUTURE_SLACK_US ahead of now is not a time. With a time: expire at >= max_age_us. Without:
// another boot's clip expires (it cannot be shown to be young); this boot's is kept.
static inline int ce_judge(int time_ok, int64_t now_us, int this_boot, int64_t row_utc,
                           int64_t sample_utc, int64_t max_age_us) {
  if (!time_ok || now_us < CE_UTC_FLOOR_US) return CE_WAIT;
  int64_t t = 0;
  if (row_utc >= CE_UTC_FLOOR_US && row_utc <= now_us + CE_FUTURE_SLACK_US) t = row_utc;
  else if (this_boot && sample_utc >= CE_UTC_FLOOR_US && sample_utc <= now_us + CE_FUTURE_SLACK_US)
    t = sample_utc;
  if (t) return now_us - t >= max_age_us ? CE_EXPIRE : CE_KEEP;
  return this_boot ? CE_KEEP : CE_EXPIRE;
}

// Is a card clip young enough to upload (hear_node.ino sdclip_begin)? 1 only when its time is
// known -- the dets row's utc, or for a clip of the running boot its sample's -- the node's clock is
// anchored, and it is under max_age_us old. The receiver ages a stored clip from when it arrived,
// so a clip uploaded at age A lives A + the receiver's retention in all: uploads stop at a small
// A, and an older clip stays on the card until the 24 h expiry deletes it.
// The clip's capture time as ce_young judges it: its dets row stamp, else (running boot only) its
// sample's UTC through the boot's anchors; 0 when neither is a time.
static inline int64_t ce_capture_utc(int64_t now_us, int this_boot, int64_t row_utc,
                                     int64_t sample_utc) {
  if (row_utc >= CE_UTC_FLOOR_US && row_utc <= now_us + CE_FUTURE_SLACK_US) return row_utc;
  if (this_boot && sample_utc >= CE_UTC_FLOOR_US && sample_utc <= now_us + CE_FUTURE_SLACK_US)
    return sample_utc;
  return 0;
}

static inline int ce_young(int time_ok, int64_t now_us, int this_boot, int64_t row_utc,
                           int64_t sample_utc, int64_t max_age_us) {
  if (!time_ok || now_us < CE_UTC_FLOOR_US) return 0;
  int64_t t = ce_capture_utc(now_us, this_boot, row_utc, sample_utc);
  return t && now_us - t < max_age_us;
}

// Was the clip named nm written by the running boot? Every boot draws a fresh CLIP_RAND_HEX
// random tag and puts it in each clip name after the sequence (clip_order.h); the sequence alone
// cannot say, because it is recomputed from what is left on the card after an eviction.
// Needs clip_order.h for the name layout.
static inline int ce_this_boot(const char *nm, const char *boot_rand) {
  clip_key_t k;
  if (!nm || !boot_rand || strlen(boot_rand) != CLIP_RAND_HEX) return 0;
  if (!clip_parse(nm, &k)) return 0;
  const size_t tail = 1 + CLIP_BOOT_HEX + 1 + CLIP_SAMPLE_DIGITS + 4;
  const char *r = nm + strlen(nm) - tail + 1 + CLIP_SEQ_HEX;
  return strncmp(r, boot_rand, CLIP_RAND_HEX) == 0;
}
