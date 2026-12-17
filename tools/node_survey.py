#!/usr/bin/env python3
"""Survey the nodes from their own logged fixes -- and say honestly what that can and cannot give.

    python3 tools/node_survey.py nyquist mach --out survey.json --heights nyquist=0 mach=3.1

WHY THIS EXISTS. The nodes now log their own position, and the obvious next step -- average it and
call it a survey -- does not work, for a reason that only showed up against ground truth.

MEASURED over 7.2 hours, 26,000 epochs per node, both nodes indoors at windows:

    horizontal separation   16.29 m median, sd 1.71 m over hourly medians, 5.95 m spread
    vertical difference     wandered from -9.35 m to +4.59 m: a 14 m swing
    nyquist  east sd 4.55 m   hAcc CLAIMED 1.59 m    hell peak-to-peak 61.17 m
    mach     east sd 2.36 m   hAcc CLAIMED 1.00 m    hell peak-to-peak 56.41 m

Two things follow, and neither is fixed by averaging longer.

  1. THE RECEIVER'S OWN ACCURACY ESTIMATE IS OPTIMISTIC BY 2-4x here. hAcc/vAcc model geometry and
     signal quality; they do not model multipath, and a node at a window sees a biased half of the
     sky. So sigma must come from OBSERVED SCATTER, not from the number the receiver reports. This
     tool computes it from the series and prints the ratio, because a claimed sigma that is 4x too
     small propagates into every later residual as unearned confidence.

  2. GNSS HEIGHT IS NOT USABLE FOR THIS ARRAY AT ALL. Ground truth is that mach is one floor above
     nyquist -- about +3 m. The 26,000-epoch means said mach was 4.32 m BELOW, and the hourly
     medians swung 14 m. The true difference is buried a long way inside the error. Averaging does
     not help because this is a BIAS, not noise: each node sees its own restricted sky through its
     own window and gets its own persistent offset.

     So this tool REFUSES to write a GNSS height into a survey. Heights must be given with
     --heights, from a tape measure or a floor plan. A storey is about 3 m and a tape measure is
     good to a centimetre; GNSS here is good to about ten metres. That is not a close call.

The horizontal IS usable, at roughly +/-2 m, which is +/-6 ms of TDoA. Good enough to place nodes
on a site plan, not good enough to be the last word -- if you can measure the horizontal by hand
too, do that instead and use this only to check it.

⚠️SAY WHERE THE HEIGHT CAME FROM, NOT JUST WHAT IT IS. `--heights` is a bare number and a bare
number cannot be audited: survey.json carried mach at 3.0 m for weeks with only a hand-edited
sentence recording that it was a nominal storey, which this tool overwrote on its next run.
`--height-source` and `--sigma-u` write that sentence and its metres INTO the survey, where
`hear.backend.survey.Survey.height_provenance()` reports them.

    python3 tools/node_survey.py nyquist mach --out survey.json \
        --heights nyquist=0 mach=3.1 \
        --height-source nyquist='datum' mach='tape from nyquist sill to mach sill' \
        --sigma-u nyquist=0.0 mach=0.05

RE-MEASURED 2026-09-08 over 22.3 h (health.csv off both cards, 2661 and 2647 rows, 8 reboots
apiece). It confirms everything above and settles three questions that were being asked of the
wrong number:

  * The firmware's RUNNING MEAN is not broken. Recomputed independently against the firmware's
    own mean_lat/mean_lon it agrees to 0.03 m (nyquist, 10.40 h, n=37,362) and 0.01 m (mach,
    10.50 h, n=37,496). A "9.96 m anomaly" between a node's mean and its instantaneous fix is the
    INSTANT wandering, not the mean: over 22.3 h nyquist's 2D scatter is sd 6.08 m (east 4.46,
    north 4.12, east peak-to-peak 33.96 m) against mach's 3.40 m, and P(instant >= 9.98 m from
    its own 22.3 h median) is 8.7% on nyquist, 0.2% on mach. Live 15 s polling reproduced a
    0.45-9.06 m gap on nyquist inside four minutes.
  * hAcc is optimistic by 3.1x (nyquist) and 3.0x (mach) on this longer run -- same finding as
    the 7.2 h one, so use observed scatter as sigma, as this tool already does.
  * THE BASELINE, from hourly block medians over 23 blocks: dE -17.42 m, dN +1.04 m, d = 17.45 m,
    sd of block medians 2.92 m. 2d/c = 101.6 ms at c = 343.49 m/s (nyquist's own BMP280, 20.11 C).
    ⚠️sigma_d is between 0.61 m and about 2.1 m and this dataset cannot narrow it further: 0.61 m
    is 2.92/sqrt(23) if hourly blocks are independent (lag-1 block autocorrelation E -0.031,
    N +0.367 supports that), 2.1 m is 2.92/sqrt(1.86) if the dominant error is multipath keyed to
    the 11 h 58 m GPS ground-track repeat, of which 22.3 h contains only 1.86. An earlier write-up
    of this run quoted 0.76 m, which corresponds to N_eff = 14.8 and is not derivable from either
    stated input; it is not used here.
  * ⚠️AND THE CURRENT survey.json DISAGREES WITH THIS RUN. It says mach is at E -16.602, N -0.272
    (d = 16.60 m) from a 7.2 h run; 22.3 h says dE -17.42, dN +1.04. That is 1.55 m apart with the
    NORTH COMPONENT FLIPPING SIGN. Both sit inside 2 sigma, so it is not a contradiction -- it is
    the argument for measuring the horizontal by hand, which is what the paragraph above already
    says and what nobody has done yet.
  * The two nodes' errors DO NOT CANCEL. Correlation of 2508 time-matched simultaneous errors
    (nearest fix within 15 s -- an exact-second join yields only 226 pairs and a different r, so
    the tolerance has to be stated): r = -0.038 east, -0.022 north, +0.031 up. Observed per-epoch
    baseline scatter 7.09 m against 7.00 m predicted from fully independent errors, i.e. a
    cancellation factor of 0.99. There is no differential-GNSS shortcut available between these
    two receivers over a 17 m baseline; the only ways to shrink sigma_d are a hand measurement or
    a much longer run.

⚠️pos_n IS NOT A DURATION AND CANNOT BE READ AS ONE. The firmware comments say the count is
reported "so nobody uses a 12-sample mean as if it were an 8-hour one", but the NAV-PVT rate has
ranged 1.00 to 9.54 Hz across builds and differed between the two nodes ON THE SAME DAY (nyquist
4.94 Hz, mach 9.54 Hz at the 2026-09-07 drain; both 1.00 Hz now). n = 18,051 is therefore
anywhere from 30 minutes to 5 hours, and the two nodes' counts were not comparable to each other
at all. Read the averaging window from health.csv's uptime span, not from pos_n.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import os
import math
import statistics as st
import sys
import urllib.request
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, __file__.rsplit("/tools/", 1)[0])
from hear import geodesy as G                    # noqa: E402
# The frame/units strings come from the loader that will read this file back, never from a
# literal here. Hardcoding "enu" produced a survey the loader refused -- it wants "enu_local" --
# so the tool emitted a file it could not itself load, and nothing caught it until it was run.
from hear.backend.survey import _FRAME, _UNITS    # noqa: E402

# Above this, the receiver is telling us the epoch is bad and we believe it. This is a floor on
# obvious garbage, NOT a quality bar -- the epochs that survive it are still multipath-biased.
HACC_REJECT_M = 10.0
# Ratio of observed scatter to claimed accuracy past which the claim is called out. 2.0 is not a
# physical constant; it is "twice as bad as advertised", which is worth a line of output.
OPTIMISM_FLAG = 2.0
PMTK_LIVE_FIXES = {1, 2, 3, 4, 5}


def survey_request(node: str, env: Optional[Dict[str, str]] = None) -> urllib.request.Request:
    """GET /sd?file=/health.csv with the node's admin token in the X-Hear-Auth header (the node
    refuses /sd without it since 2026-12-16; the token never goes in the URL). The token is
    $HEAR_ADMIN_TOKEN_<NODE> for a bare node name, else $HEAR_ADMIN_TOKEN."""
    env = os.environ if env is None else env
    url = node if node.startswith("http") else "http://%s.local/sd?file=/health.csv" % node
    per_node = "" if node.startswith("http") else env.get(
        "HEAR_ADMIN_TOKEN_" + re.sub(r"[^A-Za-z0-9]", "_", node).upper(), "")
    tok = (per_node or env.get("HEAR_ADMIN_TOKEN") or "").strip()
    return urllib.request.Request(url, headers={"X-Hear-Auth": tok} if tok else {})


def fetch(node: str, timeout: float = 300.0) -> str:
    with urllib.request.urlopen(survey_request(node), timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _as_int(v: object) -> Optional[int]:
    try:
        return int(str(v).strip())
    except (AttributeError, TypeError, ValueError):
        return None


def epochs(text: str) -> List[Dict]:
    """Protocol-valid position rows with a usable position. Everything else is dropped, never zeroed."""
    rows = list(csv.DictReader(io.StringIO(text)))
    have_ubx_pvt = bool(rows and "ubx_pvt" in (rows[0].keys() if rows[0] else ()))
    # `health.csv` reuses the raw `fix` column for two GPS protocols. When the file carries the
    # modern `ubx_pvt` column, any non-zero value proves a UBX log and only fixType 3 (3D) is a
    # surveyable position, matching the firmware's own position mean. If the column exists but is
    # zero throughout, this is a PMTK/NMEA log where GGA qualities 1-5 are live fixes and 6 is
    # estimated/dead-reckoning. Old logs with no `ubx_pvt` column stay on the historical UBX-only
    # rule rather than silently widening what an old fixture means.
    is_pmtk = have_ubx_pvt and not any((_as_int(r.get("ubx_pvt")) or 0) > 0 for r in rows)
    out = []
    for r in rows:
        try:
            fix = _as_int(r.get("fix"))
            fix_ok = fix in PMTK_LIVE_FIXES if is_pmtk else fix == 3
            if not fix_ok or not r.get("lat") or r["lat"] in ("", "0.0000000"):
                continue
            ha = float(r["hacc_m"])
            if not (0.0 < ha <= HACC_REJECT_M):
                continue
            out.append({"utc_us": int(r["utc_us"]), "lat": float(r["lat"]), "lon": float(r["lon"]),
                        "hell": float(r["hell_m"]), "hacc": ha, "vacc": float(r["vacc_m"]),
                        "sats": int(r["sats"])})
        except (KeyError, ValueError, TypeError):
            continue
    return out


# Block length for the sigma estimate. It must be long enough that consecutive blocks are close
# to independent, and MUST NOT be near the period of whatever is actually moving: an error whose
# period equals the block length has the same shape in every block, so every block median matches
# and the estimator confidently reports sigma 0. Multipath follows the GPS ground-track repeat of
# about 11 h 58 m, so an hour is clear of it -- but that is why this is a named constant with a
# reason attached rather than a number chosen because it looked round.
BLOCK_S = 3600.0


def _block_medians(rows: Sequence[Dict], enu: Sequence[Tuple[float, float, float]],
                   block_s: float = BLOCK_S):
    """Median position per time block. The unit of independent information, not the epoch."""
    t0 = rows[0]["utc_us"]
    buckets: Dict[int, List[Tuple[float, float, float]]] = {}
    for r, p in zip(rows, enu):
        buckets.setdefault(int((r["utc_us"] - t0) / (block_s * 1e6)), []).append(p)
    return [tuple(st.median(v[k] for v in b) for k in range(3))
            for b in buckets.values() if len(b) >= 3]


def summarise(rows: Sequence[Dict], origin: Tuple[float, float, float]) -> Dict:
    """Median position and EMPIRICAL scatter in the local frame.

    Median, not mean. The firmware keeps a running mean because it cannot store the series, and a
    mean is dragged by the 60 m outliers this data has; the median is not. Where both are
    available the median is the one to survey from.
    """
    enu = [G.geodetic_to_enu(r["lat"], r["lon"], r["hell"], *origin) for r in rows]
    e = [p[0] for p in enu]
    n = [p[1] for p in enu]
    u = [p[2] for p in enu]
    med = (st.median(e), st.median(n), st.median(u))
    # SIGMA OF THE SURVEYED POSITION, not of a single epoch. These are different by a lot and
    # picking the wrong one is the whole game:
    #
    #   per-epoch scatter          6.05 m  -- what one fix is worth; far too pessimistic for a
    #                                         position averaged over 26,000 of them
    #   scatter / sqrt(N_epochs)   0.04 m  -- what independence would give, and independence is
    #                                         exactly what multipath does not provide
    #   scatter of hourly medians  1.71 m  -- what was actually observed hour to hour
    #
    # The third is the honest one. Multipath is driven by the satellite geometry, which repeats
    # slowly, so consecutive epochs are strongly correlated and sqrt(N) over epochs is a fantasy.
    # Blocking to an hour and looking at how much the block medians move measures the correlated
    # error directly, without needing a model of it.
    blocks = _block_medians(rows, enu)
    if len(blocks) >= 3:
        be = [b[0] for b in blocks]
        bn = [b[1] for b in blocks]
        # sd of the block medians / sqrt(n_blocks): the standard error of their mean.
        sigma_h = math.hypot(st.pstdev(be), st.pstdev(bn)) / math.sqrt(len(blocks))
        sigma_src = "%d hourly blocks" % len(blocks)
    else:
        rad = sorted(math.hypot(a - med[0], b - med[1]) for a, b in zip(e, n))
        sigma_h = rad[int(0.68 * (len(rad) - 1))]
        sigma_src = "per-epoch scatter (too few blocks to do better)"
    rad = sorted(math.hypot(a - med[0], b - med[1]) for a, b in zip(e, n))
    return {
        "horiz_sigma_m": sigma_h,
        "sigma_source": sigma_src,
        "n_blocks": len(blocks),
        "epoch_sigma_m": rad[int(0.68 * (len(rad) - 1))],
        "n_epochs": len(rows),
        "e_m": med[0], "n_m": med[1], "u_m": med[2],
        "e_sd_m": st.pstdev(e), "n_sd_m": st.pstdev(n), "u_sd_m": st.pstdev(u),
        "u_ptp_m": max(u) - min(u),
        "hacc_claimed_m": st.median([r["hacc"] for r in rows]),
        "vacc_claimed_m": st.median([r["vacc"] for r in rows]),
        "sats_median": st.median([r["sats"] for r in rows]),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("nodes", nargs="+", help="node names (uses http://<name>.local) or full URLs")
    ap.add_argument("--out", help="write a survey JSON here")
    ap.add_argument("--heights", nargs="*", default=[], metavar="NAME=METRES",
                    help="HAND-MEASURED height per node, metres, any consistent datum. "
                         "Required to write a survey: GNSS height is refused.")
    ap.add_argument("--ids", nargs="*", default=[], metavar="NAME=ID",
                    help="node_id per node; defaults to 1..N in the order given")
    ap.add_argument("--height-source", nargs="*", default=[], metavar="NAME=TEXT",
                    help="how that node's --heights value was obtained, e.g. "
                         "'tape from the sill' or 'RTK, 2 min static'. Free text.")
    ap.add_argument("--sigma-u", nargs="*", default=[], metavar="NAME=METRES",
                    help="1-sigma on that node's height, metres. OMITTED IS NOT ZERO: a node "
                         "with no --sigma-u is reported as unmeasured by "
                         "Survey.height_provenance().")
    a = ap.parse_args(argv)

    bad: List[str] = []

    def _kv(pairs, cast, what, ok=lambda v: True, need=""):
        out = {}
        for kv in pairs:
            k, sep, v = kv.partition("=")
            if not sep or not k:
                bad.append("--%s %r: want NAME=VALUE" % (what, kv))
                continue
            try:
                val = cast(v)
            except ValueError:
                bad.append("--%s %r: %r is not a valid value" % (what, kv, v))
                continue
            if not ok(val):
                bad.append("--%s %r: need %s" % (what, kv, need))
                continue
            out[k] = val
        return out

    heights = _kv(a.heights, float, "heights", math.isfinite, "a finite number of metres")
    ids = _kv(a.ids, int, "ids")
    height_source = _kv(a.height_source, str, "height-source")
    sigma_u = _kv(a.sigma_u, float, "sigma-u", lambda v: math.isfinite(v) and v >= 0.0,
                  "a finite, non-negative number of metres")
    if bad:
        # A nan or a negative sigma would be written into a survey the loader then refuses, and
        # json.dump emits NaN/Infinity as non-standard tokens; refuse here, naming every bad pair.
        print("refusing: %s" % "; ".join(bad), file=sys.stderr)
        return 3

    series = {}
    for name in a.nodes:
        rows = epochs(fetch(name))
        if not rows:
            print("%s: no usable 3D fixes" % name, file=sys.stderr)
            return 2
        series[name] = rows

    # One origin for every node, so the numbers are comparable. Height zero: the vertical from
    # GNSS is not trusted here and must not leak into the frame through the anchor either.
    first = series[a.nodes[0]]
    origin = (st.median([r["lat"] for r in first]), st.median([r["lon"] for r in first]), 0.0)

    print("origin  %.7f, %.7f  (median of %s)\n" % (origin[0], origin[1], a.nodes[0]))
    print("%-10s %6s %9s %9s %8s %9s   %8s %7s   %s"
          % ("node", "n", "east", "north", "epoch_sd", "sigma_pos", "hAcc", "ratio", "vertical"))
    S = {}
    for name in a.nodes:
        s = summarise(series[name], origin)
        S[name] = s
        ratio = s["epoch_sigma_m"] / s["hacc_claimed_m"] if s["hacc_claimed_m"] else float("inf")
        print("%-10s %6d %9.2f %9.2f %8.2f %9.2f   %8.2f %6.1fx   sd %.1f m, spread %.1f m"
              % (name, s["n_epochs"], s["e_m"], s["n_m"], s["epoch_sigma_m"],
                 s["horiz_sigma_m"], s["hacc_claimed_m"], ratio, s["u_sd_m"], s["u_ptp_m"]))
        if ratio > OPTIMISM_FLAG:
            print("           ^ observed scatter is %.1fx the receiver's own hAcc: multipath, "
                  "which hAcc does not model. Survey sigma uses the observed number." % ratio)

    if len(a.nodes) == 2:
        p, q = (S[n] for n in a.nodes)
        d = math.hypot(q["e_m"] - p["e_m"], q["n_m"] - p["n_m"])
        sig = math.hypot(p["horiz_sigma_m"], q["horiz_sigma_m"])
        print("\nhorizontal separation %.2f m +/- %.2f m  ->  max |TDoA| %.1f +/- %.1f ms"
              % (d, sig, d / 343.0 * 1000.0, sig / 343.0 * 1000.0))

    print("\nVERTICAL FROM GNSS IS NOT USED. Measured here: per-node spread of %.0f m against a "
          "storey of about 3 m." % max(s["u_ptp_m"] for s in S.values()))

    if a.out:
        missing = [n for n in a.nodes if n not in heights]
        if missing:
            print("\nrefusing to write %s: no --heights for %s. A survey with a GNSS height in it "
                  "is worse than no survey, because nothing downstream can tell."
                  % (a.out, ", ".join(missing)), file=sys.stderr)
            return 3
        stray = (set(height_source) | set(sigma_u)) - set(a.nodes)
        if stray:
            print("\nrefusing to write %s: --height-source/--sigma-u name %s, which is not "
                  "being surveyed. A typo here attaches a provenance to nothing and leaves the "
                  "real node unlabelled." % (a.out, ", ".join(sorted(stray))), file=sys.stderr)
            return 3
        nodes = []
        for i, name in enumerate(a.nodes, 1):
            s = S[name]
            # sigma_m is the east/north scatter only; it is never reused as the vertical sigma.
            entry = {"node_id": ids.get(name, i), "name": name,
                     "e_m": round(s["e_m"], 3), "n_m": round(s["n_m"], 3),
                     "u_m": heights[name],
                     "sigma_m": round(s["horiz_sigma_m"], 3),
                     "u_source": height_source.get(
                         name, "--heights argument; provenance NOT stated")}
            if name in sigma_u:
                entry["sigma_u_m"] = sigma_u[name]
            nodes.append(entry)
        doc = {"frame": _FRAME, "units": _UNITS,
               "origin": {"lat_deg": origin[0], "lon_deg": origin[1], "h_ell_m": 0.0,
                          "source": "median of %s; height datum is the --heights argument, "
                                    "NOT GNSS" % a.nodes[0]},
               "nodes": nodes}
        with open(a.out, "w") as f:
            json.dump(doc, f, indent=2)
            f.write("\n")
        print("\nwrote %s -- horizontal from GNSS medians, heights from --heights, sigma from "
              "observed scatter" % a.out)
        bare = [n for n in a.nodes if n not in sigma_u or n not in height_source]
        if bare:
            print("  ^ %s: no --height-source was given (the survey says 'provenance NOT "
                  "stated') and/or no --sigma-u. The survey loads, and "
                  "Survey.height_provenance() reports them as unmeasured." % ", ".join(bare))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
