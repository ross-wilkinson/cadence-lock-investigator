"""Publishes the latest Garmin/Fitbit run as static JSON for the GitHub Pages
site under docs/. Run locally, or by .github/workflows/publish.yml.

Each device gets its own manual review verdict (Objective #3's real
detection heuristic doesn't exist yet) - you review the chart yourself and
pass a per-device judgment call in, naming which failure mode(s) (if any)
that specific device showed:

    python publish_run.py --garmin-flags positive_lag --fitbit-flags positive_cadence

FLAG_CHOICES is deliberately failure-mode-based, not just "positive/negative" -
different devices have shown genuinely different failure modes on the same
run (see PROJECT_DIRECTIVE.md Objectives #3, #10, #11): positive_cadence is
Fitbit-style cadence substitution, positive_lag is Garmin's delayed/over-
smoothed signal, positive_blunder is a bounded excursion-and-recovery
dropout unrelated to cadence. A device's flags are now a list, since a
single run can show more than one failure mode on the same device at once
(e.g. a lag artifact AND a dropout) - one or more positive_* values may
co-occur. "unreviewed" and "negative" are singleton states: if either
appears, it must be the only element (see normalize_flags()).
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import date

import pandas as pd

import analysis
import main


DOCS_DATA_DIR = os.path.join("docs", "data")

# Shared by every publish entry point (publish_run.py, publish_reference_run.py,
# publish_polar_run.py) so the vocabulary only has to change in one place.
FLAG_CHOICES = ["unreviewed", "negative", "positive_cadence", "positive_lag", "positive_blunder"]


def normalize_flags(flags: list[str]) -> list[str]:
    """Validates a per-device flags list before it's written into the
    manifest. Rules (see module docstring): non-empty; every value must be
    in FLAG_CHOICES; "unreviewed"/"negative" are singleton-only states -
    if either appears, it must be the sole element (mutually exclusive with
    everything else, including each other). One or more positive_* values
    may otherwise co-occur freely. Returns flags unchanged (as a list) when
    valid; raises ValueError with a clear message otherwise.
    """
    if not flags:
        raise ValueError("flags list must not be empty.")

    invalid = [f for f in flags if f not in FLAG_CHOICES]
    if invalid:
        raise ValueError(f"Invalid flag value(s) {invalid!r} - must be one of {FLAG_CHOICES}.")

    singleton_present = [f for f in flags if f in ("unreviewed", "negative")]
    if singleton_present and len(flags) > 1:
        raise ValueError(
            f"{singleton_present!r} must be the only element when present, "
            f"but got {flags!r}."
        )

    return flags


def _resolve_hr_max() -> float | None:
    """Resolves the HRmax used for the TRIMP training-load comparison: prefers the
    explicit HR_MAX env var, falls back to the rough 220-age estimate
    (age derived from BIRTH_YEAR against the current year, so it doesn't
    need updating annually) if BIRTH_YEAR is set, else None (zone-based
    fields are simply omitted).
    """
    hr_max_env = os.getenv("HR_MAX")
    if hr_max_env:
        try:
            return float(hr_max_env)
        except ValueError:
            pass

    birth_year_env = os.getenv("BIRTH_YEAR")
    if birth_year_env:
        try:
            age = date.today().year - int(birth_year_env)
            return 220 - age
        except ValueError:
            pass

    return None


def _get_refresh_token() -> str:
    env_token = os.getenv("GOOGLE_REFRESH_TOKEN")
    if env_token:
        return env_token

    if os.path.exists("investigator.db"):
        conn = sqlite3.connect("investigator.db")
        cursor = conn.cursor()
        cursor.execute("SELECT refresh_token FROM auth_tokens WHERE provider = 'google'")
        row = cursor.fetchone()
        conn.close()
        if row and row[0]:
            return row[0]

    raise RuntimeError(
        "No Google refresh token available. Set GOOGLE_REFRESH_TOKEN, or run "
        "/login/google locally (which now persists a refresh_token) and retry."
    )


def _get_polar_access_token() -> str | None:
    """Same env-var-first, local-db-fallback pattern as _get_refresh_token,
    but returns None instead of raising when neither is available - Polar
    is an optional enrichment (not every run has an H10 reference device
    on it), so callers should treat "no token" as "skip Polar", not a hard
    failure. Unlike Google's GOOGLE_REFRESH_TOKEN, POLAR_ACCESS_TOKEN is a
    long-lived access token used directly, not exchanged for one - Polar's
    v3 AccessLink endpoint has never issued this project a refresh_token
    (confirmed empirically, see main.py's polar_callback), so there's
    nothing to refresh it with.
    """
    env_token = os.getenv("POLAR_ACCESS_TOKEN")
    if env_token:
        return env_token

    if os.path.exists("investigator.db"):
        conn = sqlite3.connect("investigator.db")
        cursor = conn.cursor()
        cursor.execute("SELECT access_token FROM auth_tokens WHERE provider = 'polar'")
        row = cursor.fetchone()
        conn.close()
        if row and row[0]:
            return row[0]

    return None


def compute_trimp_stats(time: list, garmin_hr: list, fitbit_hr: list, polar_hr: list | None = None) -> dict:
    """Objective #4: training-load overestimation via Stagno's Modified
    TRIMP (Stagno, Thatcher & van Someren, 2007) - only computed if an
    HRmax could be resolved (explicit HR_MAX, or 220-AGE fallback). Uses
    analysis.paired_trimp() for a fair, window-intersected comparison (real
    internal gaps interpolated identically for every device, so all totals
    come from the exact same number of samples at the exact same instants)
    rather than each device's naive whole-series total (which inflates
    whichever device has more raw samples, or a longer recording window, or
    fewer/uneven real dropouts). Shared by _summarize() (fresh publishes)
    and reprocess_runs.py (recomputing for already-published runs).

    Replaces the earlier Active Zone Minutes replication: AZM is Fitbit's
    own undisclosed algorithm, and matching it turned out to require
    arbitrary free parameters (bin width) with no principled way to choose
    them. TRIMP is a published formula - every device is scored by the same
    exact method, so there's nothing to reverse-engineer.

    polar_hr is optional - a Polar H10 chest-strap reference stream, present
    only on runs where one was worn (see main.merge_telemetry). When absent
    (None, or entirely-null on older published runs) this behaves exactly
    as the original two-device comparison.

    trimp_difference is garmin - fitbit, a plain signed point difference,
    not a percentage: a % requires picking one device as the reference
    denominator. Once a Polar H10 is present it IS the reference (silver-
    standard chest strap), so trimp_difference_garmin_polar and
    trimp_difference_fitbit_polar are also included - each is that device's
    TRIMP minus Polar's, i.e. positive means that device overestimated
    training load relative to the reference.
    """
    empty = {
        "total_trimp_garmin": None, "total_trimp_fitbit": None, "total_trimp_polar": None,
        "trimp_difference": None, "trimp_difference_garmin_polar": None, "trimp_difference_fitbit_polar": None,
    }
    hr_max = _resolve_hr_max()
    if hr_max is None:
        return empty

    ts = pd.to_datetime(time, utc=True)
    # utc=True is load-bearing, not defensive-for-its-own-sake: a naive parse
    # crashes with "Mixed timezones detected" on a run straddling a DST
    # transition (differing -07:00/-08:00 suffixes in the serialized time).
    offsets = list((ts - ts[0]).total_seconds())

    series_by_device = {"garmin": garmin_hr, "fitbit": fitbit_hr}
    if polar_hr is not None:
        series_by_device["polar"] = polar_hr

    result = analysis.paired_trimp(offsets, series_by_device, hr_max)
    if result is None:
        return empty

    total_trimp_garmin = round(result["garmin"], 2) if "garmin" in result else None
    total_trimp_fitbit = round(result["fitbit"], 2) if "fitbit" in result else None
    total_trimp_polar = round(result["polar"], 2) if "polar" in result else None

    return {
        "total_trimp_garmin": total_trimp_garmin,
        "total_trimp_fitbit": total_trimp_fitbit,
        "total_trimp_polar": total_trimp_polar,
        "trimp_difference": round(total_trimp_garmin - total_trimp_fitbit, 1) if total_trimp_garmin is not None and total_trimp_fitbit is not None else None,
        "trimp_difference_garmin_polar": round(total_trimp_garmin - total_trimp_polar, 1) if total_trimp_garmin is not None and total_trimp_polar is not None else None,
        "trimp_difference_fitbit_polar": round(total_trimp_fitbit - total_trimp_polar, 1) if total_trimp_fitbit is not None and total_trimp_polar is not None else None,
    }


def _coverage_pct(non_null_count: int, elapsed_seconds: float | None) -> float | None:
    """Objective #9: what % of a naive "1 sample per second for the run's
    duration" expectation a device actually delivered. All three devices
    are judged against the same flat 1Hz assumed baseline - Garmin's and
    Fitbit's true advertised HR sampling rates aren't reliably known, and
    Polar H10's real spec (130Hz ECG) isn't the right comparison either -
    so this is a deliberately fair, not manufacturer-accurate, baseline
    (the dashboard caveats this; this function just gets the numbers
    right). None (not 0.0) when elapsed_seconds can't support a rate at
    all - a device present but delivering zero samples over a valid window
    is a real 0.0%, not an undefined one.
    """
    if not elapsed_seconds:
        return None
    return round(min(100.0, non_null_count / elapsed_seconds * 100), 1)


def _summarize(payload: dict, garmin_flags: list[str], fitbit_flags: list[str], pace_hr_distribution: dict | None = None) -> dict:
    hr_values = [v for v in payload["garmin_hr"] if v is not None]
    fitbit_values = [v for v in payload["fitbit_hr"] if v is not None]
    polar_values = [v for v in payload.get("polar_hr") or [] if v is not None]
    cadence_values = [v for v in payload["cadence_spm"] if v is not None and v > 0]
    elevation_values = [v for v in payload.get("elevation_m") or [] if v is not None]

    trimp_stats = compute_trimp_stats(payload["time"], payload["garmin_hr"], payload["fitbit_hr"], payload.get("polar_hr"))

    ts = pd.to_datetime(payload["time"], utc=True)
    offsets = list((ts - ts[0]).total_seconds()) if len(ts) else []
    garmin_rate = analysis.median_sample_rate_hz(offsets, payload["garmin_hr"])
    fitbit_rate = analysis.median_sample_rate_hz(offsets, payload["fitbit_hr"])
    polar_rate = analysis.median_sample_rate_hz(offsets, payload.get("polar_hr") or [])

    # elapsed_seconds < 2 real timestamps collapses to an empty offsets list
    # above (or a single [0.0] entry), so this also naturally covers the
    # "fewer than 2 entries" case from the coverage spec, not just None/0.
    elapsed_seconds = offsets[-1] if len(offsets) >= 2 else None
    garmin_coverage_pct = _coverage_pct(len(hr_values), elapsed_seconds)
    fitbit_coverage_pct = _coverage_pct(len(fitbit_values), elapsed_seconds)
    polar_coverage_pct = _coverage_pct(len(polar_values), elapsed_seconds)

    # Objective #9 (Part B): spike-free paired-sample pace-divergence directly
    # against Polar H10 (excluding startup transient, non-running paces, invalid
    # Polar HR, and low-sample pace bins). All six fields stay None on 2-way runs.
    time_series = payload.get("time") or []
    speed_mps = payload.get("speed_mps") or []
    polar_hr = payload.get("polar_hr") or []
    garmin_vs_polar = analysis.filtered_worst_pace_divergence_vs_reference(
        time_series, speed_mps, payload.get("garmin_hr") or [], polar_hr
    )
    fitbit_vs_polar = analysis.filtered_worst_pace_divergence_vs_reference(
        time_series, speed_mps, payload.get("fitbit_hr") or [], polar_hr
    )

    return {
        "id": payload["activity_id"],
        "start": payload["time"][0] if payload["time"] else None,
        "end": payload["time"][-1] if payload["time"] else None,
        "duration_seconds": len(payload["time"]),
        "avg_garmin_hr": round(sum(hr_values) / len(hr_values), 1) if hr_values else None,
        "avg_fitbit_hr": round(sum(fitbit_values) / len(fitbit_values), 1) if fitbit_values else None,
        "avg_polar_hr": round(sum(polar_values) / len(polar_values), 1) if polar_values else None,
        "avg_cadence_spm": round(sum(cadence_values) / len(cadence_values), 1) if cadence_values else None,
        # Base altitude, not in-run hilliness (that's the grade/elevation
        # panel on the run detail page) - a run's mean elevation is a
        # physiologically relevant confound (reduced O2 availability changes
        # the HR/effort relationship) distinct from terrain within the run.
        "avg_elevation_m": round(sum(elevation_values) / len(elevation_values), 1) if elevation_values else None,
        "garmin_flags": garmin_flags,
        "fitbit_flags": fitbit_flags,
        "garmin_device_name": payload.get("garmin_device_name"),
        "fitbit_device_name": payload.get("fitbit_device_name"),
        "polar_device_name": payload.get("polar_device_name"),
        "garmin_sample_rate_hz": round(garmin_rate, 3) if garmin_rate else None,
        "fitbit_sample_rate_hz": round(fitbit_rate, 3) if fitbit_rate else None,
        "polar_sample_rate_hz": round(polar_rate, 3) if polar_rate else None,
        "garmin_coverage_pct": garmin_coverage_pct,
        "fitbit_coverage_pct": fitbit_coverage_pct,
        "polar_coverage_pct": polar_coverage_pct,
        "garmin_vs_polar_worst_bucket": garmin_vs_polar["bucket"] if garmin_vs_polar else None,
        "garmin_vs_polar_worst_bucket_n": garmin_vs_polar["n"] if garmin_vs_polar else None,
        "garmin_vs_polar_gap_bpm": garmin_vs_polar["gap_bpm"] if garmin_vs_polar else None,
        "garmin_vs_polar_true_hr_bpm": garmin_vs_polar["reference_mean_bpm"] if garmin_vs_polar else None,
        "fitbit_vs_polar_worst_bucket": fitbit_vs_polar["bucket"] if fitbit_vs_polar else None,
        "fitbit_vs_polar_worst_bucket_n": fitbit_vs_polar["n"] if fitbit_vs_polar else None,
        "fitbit_vs_polar_gap_bpm": fitbit_vs_polar["gap_bpm"] if fitbit_vs_polar else None,
        "fitbit_vs_polar_true_hr_bpm": fitbit_vs_polar["reference_mean_bpm"] if fitbit_vs_polar else None,
        "temperature_c": payload.get("temperature_c"),
        "humidity_pct": payload.get("humidity_pct"),
        **trimp_stats,
    }


def write_run(payload: dict, garmin_flags: list[str], fitbit_flags: list[str]) -> dict:
    """Writes a run payload to docs/data/<id>.json and upserts its summary
    into docs/data/index.json. Shared by the single-run publish() flow and
    sync_runs.py's bulk backfill, so there's exactly one write path.
    """
    activity_id = payload.get("activity_id")
    if not activity_id:
        raise RuntimeError("No Garmin activity_id in the fetched payload - nothing to publish.")

    os.makedirs(DOCS_DATA_DIR, exist_ok=True)

    # Objective #8: pace-bucketed HR distribution, independently for each
    # device (both keyed off Garmin's speed_mps - Fitbit/Google Health
    # supplies no independent pace signal in this pipeline). Doesn't need
    # HR_MAX, only speed_mps + an HR series, so this always populates.
    dist_garmin = analysis.hr_distribution_by_pace(payload["speed_mps"], payload["garmin_hr"])
    dist_fitbit = analysis.hr_distribution_by_pace(payload["speed_mps"], payload["fitbit_hr"])
    dist_polar = analysis.hr_distribution_by_pace(payload["speed_mps"], payload.get("polar_hr") or [])
    payload["pace_hr_distribution"] = {"garmin": dist_garmin, "fitbit": dist_fitbit, "polar": dist_polar}

    run_path = os.path.join(DOCS_DATA_DIR, f"{activity_id}.json")
    with open(run_path, "w") as f:
        json.dump(payload, f)

    index_path = os.path.join(DOCS_DATA_DIR, "index.json")
    manifest = []
    if os.path.exists(index_path):
        with open(index_path, "r") as f:
            manifest = json.load(f)

    entry = _summarize(payload, garmin_flags, fitbit_flags, pace_hr_distribution=payload["pace_hr_distribution"])

    # Lightweight summary stat for the gallery: how many pace buckets
    # present in both devices' distributions show a mean-HR gap > 10 bpm
    # (threshold is a starting judgment call, easy to tune later).
    shared_buckets = set(dist_garmin) & set(dist_fitbit)
    entry["total_pace_buckets"] = len(shared_buckets)
    entry["buckets_with_hr_divergence"] = sum(
        1
        for bucket in shared_buckets
        if abs(dist_fitbit[bucket]["mean"] - dist_garmin[bucket]["mean"]) > 10
    )

    manifest = [run for run in manifest if run.get("id") != activity_id]
    manifest.append(entry)
    manifest.sort(key=lambda run: run.get("start") or "", reverse=True)

    with open(index_path, "w") as f:
        json.dump(manifest, f, indent=2)

    if payload.get("polar_device_name"):
        polar_payloads = []
        for run in manifest:
            if not run.get("polar_device_name"):
                continue
            p_path = os.path.join(DOCS_DATA_DIR, f"{run['id']}.json")
            if os.path.exists(p_path):
                with open(p_path, "r") as pf:
                    polar_payloads.append(json.load(pf))
        effort_context = analysis.build_effort_context_summary(polar_payloads)
        with open(os.path.join(DOCS_DATA_DIR, "effort_context.json"), "w") as ef:
            json.dump(effort_context, ef, indent=2)

    return entry


def publish(garmin_flags: list[str], fitbit_flags: list[str]) -> dict:
    refresh_token = _get_refresh_token()
    access_token = main.refresh_google_token(refresh_token)
    payload = main.build_run_payload(access_token, use_garmin_cache=False)
    return write_run(payload, garmin_flags, fitbit_flags)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--garmin-flags", nargs="+", choices=FLAG_CHOICES, default=["unreviewed"])
    parser.add_argument("--fitbit-flags", nargs="+", choices=FLAG_CHOICES, default=["unreviewed"])
    args = parser.parse_args()

    try:
        garmin_flags = normalize_flags(args.garmin_flags)
        fitbit_flags = normalize_flags(args.fitbit_flags)
        entry = publish(garmin_flags, fitbit_flags)
    except Exception as e:
        print(f"Publish failed: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"Published run {entry['id']} ({entry['start']} -> {entry['end']}), garmin_flags={entry['garmin_flags']}, fitbit_flags={entry['fitbit_flags']}")
