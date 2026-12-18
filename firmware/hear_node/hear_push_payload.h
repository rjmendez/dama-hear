#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <time.h>

// The clock context a record carries beside its stamp (2026-12-16 hear-nodes standards, item c).
// ADDITIVE: when `domain` is NULL nothing below is emitted and the "time" object is byte-for-byte
// the one the deployed receiver already takes; the receiver's time-block check ignores keys it does
// not know, so a node sending these is accepted by an old receiver too.
typedef struct {
  const char *domain;        // clock_domain(): "gps_pps" | "monotonic"; NULL = emit none of these
  long long holdover_s;      // clock_holdover_s(): -1 -> null
  int fix;                   // GPS fix as the module reports it
  int sats;                  // satellites used
  const char *sigma_source;  // clock_sigma_t.source; NULL -> null
  uint64_t sigma_anchor_ns;  // clock_sigma_t.anchor_ns
  uint64_t sigma_drift_ns;   // clock_sigma_t.drift_ns
} hear_push_clock_t;

// Node health, sent with the periodic health record to hear_rx (dama-hear#316): what says whether
// a node's audio and clock can be trusted, from every node, SD card or not. No audio. `present`
// 0 (a zero-initialised struct) emits nothing, so every existing heartbeat is byte-for-byte
// unchanged.
typedef struct {
  int present;
  int sd;                      // the card is mounted
  unsigned long drop_s;        // PPS seconds that delivered short (acq.drop_s)
  unsigned long drop_samples;  // samples those seconds were short by
  unsigned long heap_free;     // internal heap free now
  unsigned long heap_min;      // lowest internal heap free since boot
  unsigned long loop_max_ms;   // longest loop() pass in the current health window
  int gps_sats;                // satellites used
} hear_push_health_t;

typedef struct {
  const char *device_id;
  const char *node_class;
  const char *fw_version;
  unsigned long uptime_s;
  int gps_fix;
  int time_valid;
  int64_t utc_us;
  const char *clock_state;
  uint64_t sync_sigma_ns;
  uint64_t anchor_age_us;
  int64_t boot_epoch_us;
  const char *boot_id;
  unsigned int discontinuity_flags;
  hear_push_clock_t clk;
  int wifi_has_rssi;
  int wifi_rssi_dbm;
  unsigned long scene_rows_written;
  unsigned long dets_rows_written;
  unsigned long clips_written;
  unsigned long clips_evicted;
  hear_push_health_t health;
} hear_push_heartbeat_t;

typedef struct {
  const char *device_id;
  const char *node_class;
  const char *fw_version;
  unsigned long uptime_s;
  const char *event_type;
  unsigned long event_seq;
  int time_valid;
  int64_t utc_us;
  const char *clock_state;
  uint64_t sync_sigma_ns;
  uint64_t anchor_age_us;
  int64_t boot_epoch_us;
  const char *boot_id;
  unsigned int discontinuity_flags;
  hear_push_clock_t clk;
  const char *clip_basename;
  unsigned long clips_written;
  unsigned long clips_evicted;
  unsigned long dets_rows_written;
  unsigned long batch_rows;
} hear_push_event_t;

static inline int hear_push_rfc3339(int64_t utc_us, char *out, size_t n) {
  if (!out || n < 21 || utc_us < 0) return 0;
  time_t sec = (time_t)(utc_us / 1000000LL);
  struct tm tmv;
  if (!gmtime_r(&sec, &tmv)) return 0;
  int m = snprintf(out, n, "%04d-%02d-%02dT%02d:%02d:%02dZ",
                   tmv.tm_year + 1900, tmv.tm_mon + 1, tmv.tm_mday,
                   tmv.tm_hour, tmv.tm_min, tmv.tm_sec);
  return (m > 0 && (size_t)m < n) ? m : 0;
}

static inline int hear_push_ts_field(int time_valid, int64_t utc_us, char *out, size_t n) {
  if (!out || n < 5) return 0;
  if (!time_valid) {
    int m = snprintf(out, n, "null");
    return (m > 0 && (size_t)m < n) ? m : 0;
  }
  char ts[32];
  if (!hear_push_rfc3339(utc_us, ts, sizeof ts)) return 0;
  int m = snprintf(out, n, "\"%s\"", ts);
  return (m > 0 && (size_t)m < n) ? m : 0;
}

static inline long long hear_push_ts_ms(int time_valid, int64_t utc_us, unsigned long uptime_s) {
  if (time_valid) return (long long)(utc_us / 1000);
  // No wall-clock yet (no GPS fix): AWS's ingest Lambda quarantines any message whose ts_ms/ts/
  // timestamp isn't a positive number, so "ts":null (below) alone would silently drop every
  // heartbeat/event sent before first fix. This monotonic-but-not-epoch fallback only satisfies
  // that gate; consumers must not treat it as wall-clock time -- "time":{"valid":false} says so,
  // and the receiver's own "received_at" is what's trustworthy in that case.
  return (long long)uptime_s * 1000 + 1;
}

// The clock-context keys, appended inside "time" after discontinuity_flags (leading comma), or ""
// when clk is NULL or clk->domain is NULL. With time_valid false the holdover, sigma_source and
// sigma_terms_ns are null, the same rule the receiver applies to sync_sigma_ns.
static inline int hear_push_clock_json(int time_valid, const hear_push_clock_t *clk,
                                       char *out, size_t n) {
  if (!out || !n) return 0;
  if (!clk || !clk->domain || !clk->domain[0]) { out[0] = 0; return 1; }
  char hold[24], src[40], terms[80];
  int m;
  if (time_valid && clk->holdover_s >= 0) m = snprintf(hold, sizeof hold, "%lld", clk->holdover_s);
  else m = snprintf(hold, sizeof hold, "null");
  if (m <= 0 || (size_t)m >= sizeof hold) return 0;
  if (time_valid && clk->sigma_source && clk->sigma_source[0]) {
    m = snprintf(src, sizeof src, "\"%s\"", clk->sigma_source);
    if (m <= 0 || (size_t)m >= sizeof src) return 0;
    m = snprintf(terms, sizeof terms, "{\"anchor\":%llu,\"drift\":%llu}",
                 (unsigned long long)clk->sigma_anchor_ns,
                 (unsigned long long)clk->sigma_drift_ns);
  } else {
    if (snprintf(src, sizeof src, "null") != 4) return 0;
    m = snprintf(terms, sizeof terms, "null");
  }
  if (m <= 0 || (size_t)m >= sizeof terms) return 0;
  m = snprintf(out, n,
               ",\"domain\":\"%s\",\"holdover_s\":%s,\"fix\":%d,\"sats\":%d,"
               "\"sigma_source\":%s,\"sigma_terms_ns\":%s",
               clk->domain, hold, clk->fix, clk->sats, src, terms);
  return (m > 0 && (size_t)m < n) ? m : 0;
}

static inline int hear_push_time_json_clk(int time_valid, const char *clock_state,
                                          uint64_t sync_sigma_ns, uint64_t anchor_age_us,
                                          int64_t boot_epoch_us, const char *boot_id,
                                          unsigned int discontinuity_flags,
                                          const hear_push_clock_t *clk, char *out, size_t n) {
  if (!out || !n || !clock_state || !clock_state[0] || !boot_id || !boot_id[0]) return 0;
  char sync[32], age[32], boot[32];
  if (time_valid) {
    int m = snprintf(sync, sizeof sync, "%llu", (unsigned long long)sync_sigma_ns);
    if (m <= 0 || (size_t)m >= sizeof sync) return 0;
    m = snprintf(age, sizeof age, "%llu", (unsigned long long)anchor_age_us);
    if (m <= 0 || (size_t)m >= sizeof age) return 0;
    m = snprintf(boot, sizeof boot, "%lld", (long long)boot_epoch_us);
    if (m <= 0 || (size_t)m >= sizeof boot) return 0;
  } else {
    if (snprintf(sync, sizeof sync, "null") != 4) return 0;
    if (snprintf(age, sizeof age, "null") != 4) return 0;
    if (snprintf(boot, sizeof boot, "null") != 4) return 0;
  }
  char extra[224];
  if (!hear_push_clock_json(time_valid, clk, extra, sizeof extra)) return 0;
  int m = snprintf(out, n,
                   "{\"valid\":%s,\"state\":\"%s\",\"sync_sigma_ns\":%s,"
                   "\"anchor_age_us\":%s,\"boot_epoch_us\":%s,\"boot_id\":\"%s\","
                   "\"discontinuity_flags\":%u%s}",
                   time_valid ? "true" : "false", clock_state, sync, age, boot, boot_id,
                   discontinuity_flags, extra);
  return (m > 0 && (size_t)m < n) ? m : 0;
}

static inline int hear_push_time_json(int time_valid, const char *clock_state,
                                      uint64_t sync_sigma_ns, uint64_t anchor_age_us,
                                      int64_t boot_epoch_us, const char *boot_id,
                                      unsigned int discontinuity_flags, char *out, size_t n) {
  return hear_push_time_json_clk(time_valid, clock_state, sync_sigma_ns, anchor_age_us,
                                 boot_epoch_us, boot_id, discontinuity_flags, NULL, out, n);
}

static inline int hear_push_heartbeat_json(const hear_push_heartbeat_t *hb, char *out, size_t n) {
  if (!hb || !out || !n || !hb->device_id || !hb->node_class || !hb->fw_version) return 0;
  char ts[40], rssi[16], time_json[448];
  if (!hear_push_ts_field(hb->time_valid, hb->utc_us, ts, sizeof ts)) return 0;
  if (!hear_push_time_json_clk(hb->time_valid, hb->clock_state, hb->sync_sigma_ns,
                               hb->anchor_age_us, hb->boot_epoch_us, hb->boot_id,
                               hb->discontinuity_flags, &hb->clk, time_json,
                               sizeof time_json)) return 0;
  if (hb->wifi_has_rssi) {
    int m = snprintf(rssi, sizeof rssi, "%d", hb->wifi_rssi_dbm);
    if (m <= 0 || (size_t)m >= sizeof rssi) return 0;
  } else {
    int m = snprintf(rssi, sizeof rssi, "null");
    if (m <= 0 || (size_t)m >= sizeof rssi) return 0;
  }
  char health[224] = "";
  if (hb->health.present) {
    const hear_push_health_t *h = &hb->health;
    int k = snprintf(health, sizeof health,
                     ",\"health\":{\"sd\":%s,\"drop_s\":%lu,\"drop_samples\":%lu,\"heap_free\":%lu,"
                     "\"heap_min\":%lu,\"loop_max_ms\":%lu,\"gps_sats\":%d}",
                     h->sd ? "true" : "false", h->drop_s, h->drop_samples, h->heap_free,
                     h->heap_min, h->loop_max_ms, h->gps_sats);
    if (k <= 0 || (size_t)k >= sizeof health) return 0;
  }
  int m = snprintf(
      out, n,
      "{\"telemetry_path\":\"hear/heartbeat\",\"telemetry_schema_version\":1,"
      "\"device_id\":\"%s\",\"ts\":%s,\"ts_ms\":%lld,\"class\":\"%s\",\"fw_version\":\"%s\","
      "\"uptime_s\":%lu,\"gps\":{\"fix\":%d},\"time\":%s,"
      "\"wifi\":{\"rssi_dbm\":%s},\"counters\":{\"scene_rows_written\":%lu,"
      "\"dets_rows_written\":%lu,\"clips_written\":%lu,\"clips_evicted\":%lu}%s}",
      hb->device_id, ts, hear_push_ts_ms(hb->time_valid, hb->utc_us, hb->uptime_s),
      hb->node_class, hb->fw_version, hb->uptime_s, hb->gps_fix,
      time_json, rssi, hb->scene_rows_written, hb->dets_rows_written,
      hb->clips_written, hb->clips_evicted, health);
  return (m > 0 && (size_t)m < n) ? m : 0;
}

static inline int hear_push_event_json(const hear_push_event_t *ev, char *out, size_t n) {
  if (!ev || !out || !n || !ev->device_id || !ev->node_class || !ev->fw_version || !ev->event_type)
    return 0;
  char ts[40], time_json[448];
  if (!hear_push_ts_field(ev->time_valid, ev->utc_us, ts, sizeof ts)) return 0;
  if (!hear_push_time_json_clk(ev->time_valid, ev->clock_state, ev->sync_sigma_ns,
                               ev->anchor_age_us, ev->boot_epoch_us, ev->boot_id,
                               ev->discontinuity_flags, &ev->clk, time_json,
                               sizeof time_json)) return 0;
  long long ts_ms = hear_push_ts_ms(ev->time_valid, ev->utc_us, ev->uptime_s);
  int m = 0;
  if (ev->clip_basename && ev->clip_basename[0]) {
    m = snprintf(
        out, n,
        "{\"telemetry_path\":\"hear/event\",\"telemetry_schema_version\":1,"
        "\"device_id\":\"%s\",\"ts\":%s,\"ts_ms\":%lld,\"class\":\"%s\",\"fw_version\":\"%s\","
        "\"uptime_s\":%lu,\"time\":%s,\"event_type\":\"%s\",\"event_seq\":%lu,"
        "\"event\":{\"clip_basename\":\"%s\",\"clips_written\":%lu,\"clips_evicted\":%lu}}",
        ev->device_id, ts, ts_ms, ev->node_class, ev->fw_version, ev->uptime_s, time_json,
        ev->event_type,
        ev->event_seq, ev->clip_basename, ev->clips_written, ev->clips_evicted);
  } else {
    m = snprintf(
        out, n,
        "{\"telemetry_path\":\"hear/event\",\"telemetry_schema_version\":1,"
        "\"device_id\":\"%s\",\"ts\":%s,\"ts_ms\":%lld,\"class\":\"%s\",\"fw_version\":\"%s\","
        "\"uptime_s\":%lu,\"time\":%s,\"event_type\":\"%s\",\"event_seq\":%lu,"
        "\"event\":{\"dets_rows_written\":%lu,\"batch_rows\":%lu}}",
        ev->device_id, ts, ts_ms, ev->node_class, ev->fw_version, ev->uptime_s, time_json,
        ev->event_type,
        ev->event_seq, ev->dets_rows_written, ev->batch_rows);
  }
  return (m > 0 && (size_t)m < n) ? m : 0;
}
