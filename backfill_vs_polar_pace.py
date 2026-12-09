"""One-off, disk-only backfill for Objective #9's Summary Dashboard: adds
six new per-device-vs-Polar pace-divergence fields to docs/data/index.json
entries, computed purely from data already sitting in docs/data/<id>.json
(pace_hr_distribution, from Objective #8). No live API calls are made.

Scoped naturally, not hardcoded to specific IDs: only runs with real Polar
data have a "polar" bucket in pace_hr_distribution, so
analysis.worst_pace_divergence_vs_reference() returns None (all six fields
stay None) on every 2-way run without this script needing to know which
runs those are. Currently 3 of 35 manifest entries have polar_device_name
set, but this will also pick up any future 3-way run automatically if
re-run.

New manifest fields per run:
    garmin_vs_polar_worst_bucket / _gap_bpm / _true_hr_bpm
    fitbit_vs_polar_worst_bucket / _gap_bpm / _true_hr_bpm
        - the shared pace bucket (device vs Polar) with the largest mean-HR
          gap, that gap, and Polar's own mean HR at that bucket (the "true"
          HR - Polar H10 is the silver-standard reference device, so unlike
          recompute_dashboard_stats.py's worst_bucket_true_hr_bpm heuristic
          (Garmin-vs-Fitbit, presumed-accurate side inferred from manual
          flags), no heuristic is needed here).

This does NOT touch or replace worst_pace_bucket / worst_pace_bucket_gap_bpm
/ worst_bucket_true_hr_bpm (recompute_dashboard_stats.py) - those stay as
they are for 2-way-run analysis.

Run:
    python backfill_vs_polar_pace.py

Verifies and prints that every run's garmin_flags/fitbit_flags are byte-
identical before and after - a manual cadence-lock review judgment must
never be touched by an automated recompute (same check used by
recompute_dashboard_stats.py, backfill_coverage.py, and this session's
earlier TRIMP migration).
"""
from collections import Counter
import json
import math
import os

import analysis

DOCS_DATA_DIR = os.path.join("docs", "data")
INDEX_PATH = os.path.join(DOCS_DATA_DIR, "index.json")
EFFORT_CONTEXT_PATH = os.path.join(DOCS_DATA_DIR, "effort_context.json")


def _vs_polar_fields_for_payload(payload: dict) -> tuple[dict, dict]:
    time_series = payload.get("time") or []
    speed_mps = payload.get("speed_mps") or []
    polar_hr = payload.get("polar_hr") or []

    garmin_vs_polar = analysis.filtered_worst_pace_divergence_vs_reference(
        time_series, speed_mps, payload.get("garmin_hr") or [], polar_hr
    )
    fitbit_vs_polar = analysis.filtered_worst_pace_divergence_vs_reference(
        time_series, speed_mps, payload.get("fitbit_hr") or [], polar_hr
    )

    fields = {
        "garmin_vs_polar_worst_bucket": garmin_vs_polar["bucket"] if garmin_vs_polar else None,
        "garmin_vs_polar_worst_bucket_n": garmin_vs_polar["n"] if garmin_vs_polar else None,
        "garmin_vs_polar_gap_bpm": garmin_vs_polar["gap_bpm"] if garmin_vs_polar else None,
        "garmin_vs_polar_true_hr_bpm": garmin_vs_polar["reference_mean_bpm"] if garmin_vs_polar else None,
        "fitbit_vs_polar_worst_bucket": fitbit_vs_polar["bucket"] if fitbit_vs_polar else None,
        "fitbit_vs_polar_worst_bucket_n": fitbit_vs_polar["n"] if fitbit_vs_polar else None,
        "fitbit_vs_polar_gap_bpm": fitbit_vs_polar["gap_bpm"] if fitbit_vs_polar else None,
        "fitbit_vs_polar_true_hr_bpm": fitbit_vs_polar["reference_mean_bpm"] if fitbit_vs_polar else None,
    }
    return fields, {"garmin": garmin_vs_polar, "fitbit": fitbit_vs_polar}


def _bpm_band(bpm: float) -> str:
    lower = int(math.floor(bpm / 10.0) * 10)
    return f"{lower}-{lower + 10} bpm"


def _is_positive(flags: list | None) -> bool:
    return any(isinstance(f, str) and f.startswith("positive") for f in (flags or []))


def main():
    with open(INDEX_PATH, "r") as f:
        manifest = json.load(f)

    flags_before = {run["id"]: (run.get("garmin_flags"), run.get("fitbit_flags")) for run in manifest}

    updated = 0
    missing_run_json = []
    polar_rows = []
    polar_payloads = []

    for run in manifest:
        activity_id = run["id"]
        run_path = os.path.join(DOCS_DATA_DIR, f"{activity_id}.json")
        if not os.path.exists(run_path):
            missing_run_json.append(activity_id)
            run["garmin_vs_polar_worst_bucket"] = None
            run["garmin_vs_polar_worst_bucket_n"] = None
            run["garmin_vs_polar_gap_bpm"] = None
            run["garmin_vs_polar_true_hr_bpm"] = None
            run["fitbit_vs_polar_worst_bucket"] = None
            run["fitbit_vs_polar_worst_bucket_n"] = None
            run["fitbit_vs_polar_gap_bpm"] = None
            run["fitbit_vs_polar_true_hr_bpm"] = None
            continue

        with open(run_path, "r") as f:
            payload = json.load(f)

        fields, details = _vs_polar_fields_for_payload(payload)
        run.update(fields)
        updated += 1
        if run.get("polar_device_name"):
            polar_rows.append((run, details))
            polar_payloads.append(payload)

    flags_after = {run["id"]: (run.get("garmin_flags"), run.get("fitbit_flags")) for run in manifest}
    mismatches = [
        activity_id for activity_id in flags_before
        if flags_before[activity_id] != flags_after.get(activity_id)
    ]

    with open(INDEX_PATH, "w") as f:
        json.dump(manifest, f, indent=2)

    effort_context = analysis.build_effort_context_summary(polar_payloads)
    with open(EFFORT_CONTEXT_PATH, "w") as f:
        json.dump(effort_context, f, indent=2)

    print(f"Runs in manifest: {len(manifest)}")
    print(f"Updated: {updated}")
    with_polar = sum(1 for run in manifest if run.get("garmin_vs_polar_worst_bucket") or run.get("fitbit_vs_polar_worst_bucket"))
    print(f"Runs with a non-null vs-Polar bucket on at least one device: {with_polar}")
    if missing_run_json:
        print(f"Missing docs/data/<id>.json (fields set to null): {missing_run_json}")
    if mismatches:
        print(f"Flag mismatches: {mismatches}")
    else:
        print("Flag mismatches: NONE - all flags preserved")

    if polar_rows:
        print("\nDisagreement-Second Polar H10 Runs (|err|>=10 bpm, startup>=15s, +/-2s GPS align, pace 2:30-10:00/km, Polar HR 90-215 bpm, total_n>=5):")
        for run, details in polar_rows:
            date_str = (run.get("start") or "")[:10]
            print(f"  {date_str} ({run['id']}) | G_flags={run.get('garmin_flags')} | F_flags={run.get('fitbit_flags')}")
            for dev in ("garmin", "fitbit"):
                d = details[dev]
                if d:
                    print(
                        f"    {dev:6s}: {d['bucket']:12s} n={d['n']:3d}/{d['total_n']:3d} | "
                        f"MAE={d['gap_bpm']:4.1f} (signed={d['signed_gap_bpm']:+5.1f}, med={d['median_gap_bpm']:+5.1f}) bpm | "
                        f"Polar true HR mean={d['reference_mean_bpm']:5.1f}, med={d['reference_median_bpm']:5.1f} bpm"
                    )
                else:
                    print(f"    {dev:6s}: NONE (<5 qualified running disagreement seconds)")

        print("\nOverall Suspected Breakdown (Disagreement-Second Running Context):")
        for dev in ("garmin", "fitbit"):
            sus = [(run, details[dev]) for run, details in polar_rows if _is_positive(run.get(f"{dev}_flags")) and details[dev]]
            paces = [d["bucket"] for _, d in sus]
            hr_bands = [_bpm_band(d["reference_mean_bpm"]) for _, d in sus]
            gaps = [d["gap_bpm"] for _, d in sus]
            pace_mode = Counter(paces).most_common(1)[0] if paces else None
            hr_mode = Counter(hr_bands).most_common(1)[0] if hr_bands else None
            avg_gap = sum(gaps) / len(gaps) if gaps else None
            print(
                f"  {dev:6s} ({len(sus)} qualified suspected runs): "
                f"most_common_pace={pace_mode}, avg_MAE={avg_gap:.1f} bpm, most_common_true_hr={hr_mode}"
            )

    print(f"\nWrote {EFFORT_CONTEXT_PATH} ({effort_context['run_count']} Polar H10 runs):")
    for dev in ("garmin", "fitbit"):
        d = effort_context["devices"][dev]
        print(
            f"  {dev:6s}: {d['error_gt10_s']}/{d['total_paired_s']} s ({d['error_gt10_pct']}%) | "
            f"high={d['too_high_pct']}% (med {d['too_high_median_bpm']:+.1f}) / low={d['too_low_pct']}% (med {d['too_low_median_bpm']:+.1f}) | "
            f"Polar med={d['polar_hr_median']} {d['polar_hr_iqr']} vs Watch med={d['watch_hr_median']} {d['watch_hr_iqr']}"
        )


if __name__ == "__main__":
    main()
