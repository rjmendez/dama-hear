#pragma once
// What a stamp is worth, split into its terms, and the clock context a record carries beside it.
// Pure C so tests/test_firmware_clock_fields.py compiles and runs exactly this code.
//
// The two-term model and its constants are argued in hear_node.ino above stamp_sigma_ns().
// What this adds is the ONE MEASURED TERM the node has: the GPS module's own time-accuracy
// estimate (u-blox NAV-PVT tAcc). It is used for the anchor term when it is larger than the PPS
// edge-latch envelope -- a module with a poor fix says so, and the declared sigma then grows with
// it instead of claiming the 25 us the envelope assumes for a good one. A module that reports
// nothing (tAcc 0, e.g. PMTK) leaves the envelope in place. The total is still anchor + drift,
// ADDED and not RSS'd, exactly as before; with tAcc at or under the envelope (every node measured
// so far: 21-38 ns) the number is bit-for-bit what it was.

#include <stddef.h>
#include <stdint.h>

#define CLOCK_SIGMA_ANCHOR_ENVELOPE_NS 25000ull
#define CLOCK_SIGMA_DRIFT_PPM_MAX 20.0

// sigma_source values: which number the anchor term came from.
#define CLOCK_SIGMA_SRC_ENVELOPE "pps_envelope"
#define CLOCK_SIGMA_SRC_TACC "gps_tacc"

typedef struct {
  uint64_t anchor_ns;   // anchor term: max(envelope, measured tAcc)
  uint64_t drift_ns;    // free-run since the anchor, at the drift envelope
  uint64_t total_ns;    // anchor_ns + drift_ns: the sync_sigma_ns every record already carries
  const char *source;   // CLOCK_SIGMA_SRC_*
} clock_sigma_t;

// age_us: |stamp - anchor edge| in microseconds. tacc_ns: the module's latest tAcc, 0 = none.
static inline clock_sigma_t clock_sigma_terms(uint64_t age_us, uint32_t tacc_ns) {
  clock_sigma_t s;
  double drift = (double)age_us * CLOCK_SIGMA_DRIFT_PPM_MAX / 1000.0;
  s.drift_ns = (uint64_t)(drift + 0.5);
  if ((uint64_t)tacc_ns > CLOCK_SIGMA_ANCHOR_ENVELOPE_NS) {
    s.anchor_ns = tacc_ns;
    s.source = CLOCK_SIGMA_SRC_TACC;
  } else {
    s.anchor_ns = CLOCK_SIGMA_ANCHOR_ENVELOPE_NS;
    s.source = CLOCK_SIGMA_SRC_ENVELOPE;
  }
  s.total_ns = s.anchor_ns + s.drift_ns;
  return s;
}

// Clock domain of a record's time: "gps_pps" when it is anchored to a GPS PPS edge, "monotonic"
// when it is not (the node then only has uptime; ts_ms is uptime-derived). The two names are the
// ingest schema's clock tiers (contracts/schemas/hear.ingest.v1.schema.json, clock.tier).
#define CLOCK_DOMAIN_GPS_PPS "gps_pps"
#define CLOCK_DOMAIN_MONOTONIC "monotonic"

static inline const char *clock_domain(int time_valid) {
  return time_valid ? CLOCK_DOMAIN_GPS_PPS : CLOCK_DOMAIN_MONOTONIC;
}

// Seconds the clock has been free-running on the crystal: the anchor age while the state is
// HOLDOVER or DEGRADED (holdover=1), 0 while LOCKED. Whole seconds, floored. -1 = no anchor at all,
// which the encoder writes as null.
static inline long long clock_holdover_s(int time_valid, int in_holdover, uint64_t anchor_age_us) {
  if (!time_valid) return -1;
  if (!in_holdover) return 0;
  return (long long)(anchor_age_us / 1000000ull);
}
