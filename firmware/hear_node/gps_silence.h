#pragma once

// GPS "pulsing but not talking" accounting, host-compilable so the arithmetic runs in tests.
//
// A node has a PPS edge on its own pin and a time report over the UART. The silence run counts
// seconds where the edge advanced and the receiver's time report counter did not. While the run
// is non-zero the clock is HOLDOVER (clock_raw_state in hear_node.ino).
//
// The report counter depends on the receiver protocol:
//   u-blox (GPS_UBX):  NAV-PVT messages decoded (ubx_pvt).
//   MediaTek (GPS_PMTK): checksummed RMC sentences parsed (pmtk_rmc).
// Both arrive once per second with or without a fix, so a run of silent seconds means the link,
// never the sky. Counting ubx_pvt on a PMTK receiver, which never sends UBX, made every
// esp32s3-i2s-gps node (L86) report HOLDOVER for its whole uptime: ageev held HOLDOVER for
// 17.8 days with ubx_silent_s equal to its PPS edge count.

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

static inline uint32_t gps_time_reports(bool proto_is_pmtk, uint32_t ubx_pvt, uint32_t pmtk_rmc) {
  return proto_is_pmtk ? pmtk_rmc : ubx_pvt;
}

// One pass over `span` PPS edges. `seen` is the report count at the previous pass. A pass that a
// probe disturbed (`probed`) is not charged: a bring-up sweep detaches the UART on purpose.
static inline void gps_silence_step(volatile uint32_t *seen, volatile uint32_t *total,
                                    volatile uint32_t *run, volatile uint32_t *max,
                                    uint32_t reports, uint32_t span, bool probed) {
  if (reports == *seen) {
    if (!probed) {
      *total += span;
      *run += span;
      if (*run > *max) *max = *run;
    }
  } else {
    *seen = reports;
    *run = 0;
  }
}

#ifdef __cplusplus
}
#endif
