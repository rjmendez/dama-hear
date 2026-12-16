# Hear node clock survey, 2026-12-16

Window: 600 s from about 21:17 UTC, GET /status only, about 1 poll per 0.9 s per node, three nodes in parallel, 0 request errors.
Firmware v0.1.10-8-g7fe5d3f on all three, no reboot seen. Tool: `tools/clock_survey.py`.
Tags: **M** measured, **D** declared by firmware, **I** inferred.

## Results

| | kasami | nyquist | ageev |
|---|---|---|---|
| samples (M) | 667 | 658 | 667 |
| GPS fix / median sats (M) | 1 / 12 (PMTK) | 3 / 24 (u-blox) | 0 / 0 |
| lock state, samples (M) | LOCKED 568, DEGRADED 89, HOLDOVER 10 | LOCKED 645, DEGRADED 13 | FAULT 667 |
| longest non-LOCKED run (M) | 7 s | 18 s | whole window |
| label rejects in window (M) | 19 (`pmtk_glitch`) | 10 (`label_rejects`) | 0 |
| PPS edges / gaps / glitches (M) | 599 / 0 / 0 | 599 / 0 / 0 | 599 / 0 / 0 |
| single PPS intervals analysed (M) | 559 | 575 | 0 (no labelled edge) |
| PPS interval std / p2p (M) | 0.68 / 8 us | 0.75 / 9 us | n/a |
| min-max spread since boot (M) | 10 us | 10 us | 18 us |
| node crystal vs PPS (M) | +26.1 ppm | +11.6 ppm | +24.1 ppm (module PPS with no fix) |
| declared time sigma, min / median / max (D) | 38 / 48 / 96 us | 27 / 37 / 168 us | none |
| oldest anchor used (M) | 3.5 s | 7.2 s | n/a |
| declared horizontal accuracy (D) | 2.23 m | 0.52 m | none |
| time to 500 us if GPS were lost, uncorrected (I) | 18 s | 41 s | n/a |
| same, declared 20 ppm (D) | 23.75 s | 23.75 s | 23.75 s |
| seconds with short audio (M, counter) | 82 of 599 | 112 of 599 | 83 of 599 |
| samples counted lost (M, counter) | 460,288 (4.8%) | 546,816 (5.7%) | 462,208 (4.8%) |

Node UTC against the survey PC (PC within 2 ms of NTP, `w32tm`): every valid sample on kasami and nyquist agreed within half its round trip; best bound +-10 ms (M). No whole-second mislabel in this window. This says nothing about microseconds.

## What it means for TDOA (budget 0.5 ms)

- **PPS latch jitter is not a problem** on the two locked nodes: interval std under 1 us (M); about 0.5 us per edge if the noise is white (I).
- **Clock-to-UTC in LOCKED is probably inside budget** (I). Stamps extrapolate from the last labelled edge without correcting the crystal, so they run late by ppm x anchor age: at most about 92 us on kasami and 83 us on nyquist in this window. A constant ISR latch delay would cancel between identical boards. Neither absolute offset is verified.
- **The declared 20 ppm envelope is below kasami's measured 26.1 ppm** (M). Its holdover sigma understates the error by about 30%.
- **The audio path is now the open item, and it is not verified.** Each node counted short audio in 14-19% of seconds (M). Live detection stamps are back-dated from the time the block is processed, not from DMA capture; DMA holds 30 ms (6 x 240 at 48 kHz), so a stamp taken after a stall could be up to about 30 ms late (I, from code). Raw-ring time mapping interpolates from one mark per second, so a loss inside a second shifts later samples in it (I).
- **Survey accuracy is also over budget:** 0.5 ms is 17 cm of sound; declared node accuracy is 0.52-2.23 m.
- **Geometry:** two nodes had a usable clock, one baseline. That gives a hyperbola, not a position. ageev needs sky view before it counts.
- Drop rate during polling (0.14, 0.19, 0.14 per s) is close to the since-boot rate on kasami and ageev (0.13, 0.13), so polling is not the main cause. nyquist since boot was 0.51.

Verdict: TDOA is not yet established. The 09-14 second-scale clock failure is gone on kasami and nyquist; audio-path timing has to be measured next.

## Not measurable from /status

- Absolute PPS latch offset from true UTC (needs a shared external edge).
- Microphone, I2S DMA and sample-to-UTC delay (needs a known acoustic or wired stimulus).
- GPS module PPS accuracy on PMTK nodes (`tacc_ns` 0, no qErr). nyquist reports tAcc 24-26 ns (D).
- Real holdover error (GPS not removed).
- Node-to-node offset below the HTTP round trip.
- Whether counted sample loss equals audio actually lost.

## Next measurement

A shared impulse at co-located nodes (outdoor noise is allowed by the owner when he chooses to make it; none was emitted here), compared through the clips' stamps; separately, find the cause of the short-audio seconds.
