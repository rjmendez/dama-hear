#!/usr/bin/env python3
"""Read-only clock survey: poll GET /status on hear nodes and summarise what it can prove.

    python3 tools/clock_survey.py kasami=aa:bb:cc:dd:ee:ff --arp-cmd "ssh fw arp -an"
    python3 tools/clock_survey.py kasami=<host> --duration 600 --samples out.jsonl

Only GET /status is requested. No token, no other route, no write to the node.

MEASURED here (from the node's counters and timestamps):
  PPS interval in the node's own esp_timer ticks, recovered from successive (edge UTC,
  boot_epoch_us) pairs; lock state; counter deltas; acquisition drops; and the node's UTC against
  this host's, bounded by half the HTTP round trip (enough to exclude a whole-second mislabel,
  nowhere near enough to verify microseconds).
DECLARED by the firmware, reported as such: time.sync_sigma_ns (a constant plus 20 ppm of anchor
age, hear_node.ino stamp_sigma_ns), pos.hacc_m.

⚠️/status carries the site's position. Only the keys in KEEP are retained or written.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
from typing import Callable, Dict, List, Optional, Sequence

# hear_node.ino STAMP_ANCHOR_SIGMA_US / STAMP_DRIFT_PPM_MAX
DECLARED_ANCHOR_SIGMA_NS = 25_000
DECLARED_DRIFT_PPM = 20.0
BUDGET_US = 500.0

KEEP = {
    "node": None,
    "fw": None,
    "uptime_s": None,
    "gps": ("fix", "sats", "tacc_ns", "pmtk_glitch", "qerr_valid"),
    "pos": ("hacc_m",),
    "pps": ("edges", "glitches", "probe_resyncs", "gaps", "interval_min_us",
            "interval_max_us", "spread_us"),
    "i2s": ("measured_hz", "ppm", "clean_s", "samples"),
    "acq": ("fs_used_hz", "drop_s", "drop_samples", "over_s"),
    "esp_clock": ("ppm_vs_gps", "pps_intervals"),
    "time": ("valid", "state", "utc_us", "since_edge_us", "sync_sigma_ns", "anchor_age_us",
             "boot_epoch_us", "boot_id", "discontinuity_flags", "label_rejects"),
}

COUNTERS = (("pps", "edges"), ("pps", "glitches"), ("pps", "gaps"), ("pps", "probe_resyncs"),
            ("gps", "pmtk_glitch"), ("time", "label_rejects"), ("acq", "drop_s"),
            ("acq", "drop_samples"), ("acq", "over_s"))

NOT_MEASURABLE = (
    "absolute offset of the PPS latch from true UTC (ISR latency; needs a shared external edge)",
    "microphone, I2S DMA and sample-to-UTC mapping delay (needs a known acoustic or wired stimulus)",
    "PPS output accuracy of the GPS module (tacc_ns is 0 and qerr_valid false on PMTK receivers)",
    "holdover error with GPS removed (not induced: read-only survey)",
    "node-to-node offset below the HTTP round trip",
)


def parse_arp(text: str) -> Dict[str, str]:
    """`arp -an` output (BSD or Linux) to {mac: ip}."""
    out = {}
    for ip, mac in re.findall(r"\((\d+\.\d+\.\d+\.\d+)\) at ([0-9a-fA-F:]{17})", text):
        out[mac.lower()] = ip
    return out


def resolve(spec: str, arp: Dict[str, str]) -> "tuple[str, str]":
    name, sep, target = spec.partition("=")
    if not sep or not name or not target:
        raise ValueError("node spec must be name=mac-or-host: %r" % spec)
    if re.fullmatch(r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}", target):
        if target.lower() not in arp:
            raise LookupError("%s: MAC %s not in the ARP table" % (name, target))
        return name, arp[target.lower()]
    return name, target


def reduce_status(status: dict) -> dict:
    """Allow-list projection: anything not named in KEEP never leaves this function."""
    out = {}
    for key, subkeys in KEEP.items():
        if key not in status:
            continue
        if subkeys is None:
            out[key] = status[key]
        elif not isinstance(status[key], dict):
            # A node answering without the admin header trims /status: "pos": null. Nothing to
            # keep from it, and nothing to crash the polling thread over.
            continue
        else:
            out[key] = {k: status[key][k] for k in subkeys if k in status[key]}
    return out


ADMIN_HEADER = "X-Hear-Auth"


def status_request(host: str, token: Optional[str] = None) -> urllib.request.Request:
    """GET /status, with the node's admin token in the header when there is one: without it the
    node answers the trimmed /status ("pos": null, so no hacc_m), never an error."""
    req = urllib.request.Request("http://%s/status" % host)
    if token:
        req.add_header(ADMIN_HEADER, token)
    return req


def fetch_status(host: str, timeout: float = 5.0, token: Optional[str] = None) -> dict:
    with urllib.request.urlopen(status_request(host, token), timeout=timeout) as r:
        return json.load(r)


def poll(host: str, duration_s: float, interval_s: float,
         fetch: Callable[[str], dict] = fetch_status,
         clock: Callable[[], float] = time.time,
         sleep: Callable[[float], None] = time.sleep) -> "tuple[list, list]":
    records, errors = [], []
    end = clock() + duration_s
    while clock() < end:
        t0 = clock()
        try:
            status = fetch(host)
            t1 = clock()
            rec = reduce_status(status)
            rec["host"] = {"t_send": t0, "t_recv": t1}
            records.append(rec)
        except (OSError, ValueError) as exc:
            errors.append({"t": t0, "error": type(exc).__name__})
        sleep(max(0.0, interval_s - (clock() - t0)))
    return records, errors


def anchors(records: Sequence[dict]) -> "tuple[list, int]":
    """Unique (boot_id, edge UTC second, local us of that edge), and the count rejected.

    utc_us - since_edge_us is the labelled PPS edge; subtracting boot_epoch_us gives the
    esp_timer value the ISR latched for it.
    """
    out, rejected, seen = [], 0, set()
    for r in records:
        t = r.get("time", {})
        if not t.get("valid") or t.get("boot_epoch_us") is None:
            continue
        edge_utc = t["utc_us"] - t["since_edge_us"]
        if edge_utc % 1_000_000:
            rejected += 1
            continue
        key = (t["boot_id"], edge_utc // 1_000_000)
        if key in seen:
            continue
        seen.add(key)
        out.append((key[0], key[1], edge_utc - t["boot_epoch_us"]))
    return sorted(out), rejected


def interval_stats(anch: Sequence[tuple]) -> dict:
    """PPS intervals in node ticks. Single-second pairs feed the jitter figure."""
    singles, total_us, total_s = [], 0, 0
    for (b0, s0, l0), (b1, s1, l1) in zip(anch, anch[1:]):
        if b0 != b1:
            continue
        k = s1 - s0
        total_us += l1 - l0
        total_s += k
        if k == 1:
            singles.append(l1 - l0)
    out = {"seconds_spanned": total_s, "single_intervals": len(singles),
           "esp_ppm": None, "interval_std_us": None, "interval_p2p_us": None,
           "interval_step_rms_us": None}
    if total_s:
        out["esp_ppm"] = (total_us / total_s / 1e6 - 1.0) * 1e6
    if len(singles) >= 2:
        out["interval_std_us"] = statistics.stdev(singles)
        out["interval_p2p_us"] = max(singles) - min(singles)
        # successive differences: removes slow temperature drift of the node crystal
        steps = [b - a for a, b in zip(singles, singles[1:])]
        out["interval_step_rms_us"] = (sum(d * d for d in steps) / len(steps)) ** 0.5
    return out


def _spread(values: Sequence[float]) -> Optional[dict]:
    if not values:
        return None
    return {"min": min(values), "median": statistics.median(values), "max": max(values)}


def analyse(records: Sequence[dict], errors: Sequence[dict] = ()) -> dict:
    out = {"samples": len(records), "errors": len(errors), "not_measurable": list(NOT_MEASURABLE)}
    if not records:
        out["result"] = "no_data"
        return out
    out["result"] = "ok"
    first, last = records[0], records[-1]
    times = [r.get("time", {}) for r in records]
    states, flags = {}, set()
    for t in times:
        s = t.get("state", "absent")
        states[s] = states.get(s, 0) + 1
        flags.add(t.get("discontinuity_flags"))
    boots = sorted({t["boot_id"] for t in times if "boot_id" in t})
    out.update({
        "fw": last.get("fw"),
        "window_s": last["host"]["t_recv"] - first["host"]["t_send"],
        "states": states,
        "discontinuity_flags": sorted(f for f in flags if f is not None),
        "boot_ids": len(boots),
        "rebooted": len(boots) > 1,
        "gps_fix": _spread([r["gps"]["fix"] for r in records if "fix" in r.get("gps", {})]),
        "gps_sats": _spread([r["gps"]["sats"] for r in records if "sats" in r.get("gps", {})]),
        "tacc_ns": _spread([r["gps"]["tacc_ns"] for r in records if "tacc_ns" in r.get("gps", {})]),
    })

    anch, rejected = anchors(records)
    measured = interval_stats(anch)
    measured["anchors"] = len(anch)
    measured["anchors_off_second"] = rejected
    out["measured_pps"] = measured

    if len(boots) <= 1:
        out["counter_delta"] = {
            "%s.%s" % (g, k): last[g][k] - first[g][k]
            for g, k in COUNTERS if k in first.get(g, {}) and k in last.get(g, {})}
    else:
        out["counter_delta"] = None
    pps = last.get("pps", {})
    out["pps_envelope_since_boot_or_probe_us"] = {
        "min": pps.get("interval_min_us"), "max": pps.get("interval_max_us"),
        "spread": pps.get("spread_us")}
    out["esp_clock_ppm_node_cumulative"] = last.get("esp_clock", {}).get("ppm_vs_gps")

    sig = [(t["sync_sigma_ns"], t["anchor_age_us"]) for t in times
           if t.get("valid") and t.get("sync_sigma_ns")]
    out["declared"] = {
        "sync_sigma_ns": _spread([s for s, _ in sig]),
        # 1 us of slack: the node reads its timer twice while formatting
        "samples_not_matching_formula": sum(
            1 for s, age in sig
            if abs(s - (DECLARED_ANCHOR_SIGMA_NS + DECLARED_DRIFT_PPM * age / 1000.0)) > 1000),
        "hacc_m": (last.get("pos") or {}).get("hacc_m"),
    }

    timed = [r for r in records if r.get("time", {}).get("valid")]
    if timed:
        best = min(timed, key=lambda r: r["host"]["t_recv"] - r["host"]["t_send"])
        h = best["host"]
        mid_us = (h["t_send"] + h["t_recv"]) / 2.0 * 1e6
        out["host_compare"] = {
            "node_minus_host_ms": (best["time"]["utc_us"] - mid_us) / 1000.0,
            "bound_ms": (h["t_recv"] - h["t_send"]) / 2.0 * 1000.0,
        }
    else:
        out["host_compare"] = None

    ppm = measured["esp_ppm"]
    room = BUDGET_US - DECLARED_ANCHOR_SIGMA_NS / 1000.0
    out["holdover_to_500us_s"] = {
        "extrapolated_from_measured_ppm": room / abs(ppm) if ppm else None,
        "declared_formula": room / DECLARED_DRIFT_PPM,
    }
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("nodes", nargs="+", metavar="name=mac-or-host")
    ap.add_argument("--arp-cmd", help="command printing `arp -an`, needed for MAC specs")
    ap.add_argument("--duration", type=float, default=600.0)
    ap.add_argument("--interval", type=float, default=0.9)
    ap.add_argument("--samples", help="write the reduced samples (no position) as JSON lines")
    args = ap.parse_args(argv)

    arp = {}
    if args.arp_cmd:
        arp = parse_arp(subprocess.run(args.arp_cmd, shell=True, capture_output=True, text=True,
                                       timeout=30, check=True).stdout)
    targets = [resolve(spec, arp) for spec in args.nodes]
    results = {}

    def run(name: str, host: str) -> None:
        # HEAR_ADMIN_TOKEN_<NAME>, else HEAR_ADMIN_TOKEN (hear_drain's convention); none: trimmed.
        token = (os.environ.get("HEAR_ADMIN_TOKEN_" + name.upper().replace("-", "_"))
                 or os.environ.get("HEAR_ADMIN_TOKEN") or None)
        results[name] = poll(host, args.duration, args.interval,
                             fetch=lambda h: fetch_status(h, token=token))

    threads = [threading.Thread(target=run, args=t) for t in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    if args.samples:
        with open(args.samples, "w", encoding="utf-8") as fh:
            for name, (records, _) in results.items():
                for r in records:
                    fh.write(json.dumps(dict(r, survey_name=name)) + "\n")
    summary = {name: analyse(*results[name]) for name, _ in targets if name in results}
    json.dump(summary, sys.stdout, indent=2)
    print()
    ok = len(summary) == len(targets) and all(s["samples"] for s in summary.values())
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
