"""Recompute archived decisions, replay witnessed SQL, and repeat the transfer experiments."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from math import isclose
from pathlib import Path
import platform
import sqlite3
import sys


ROOT = Path(__file__).resolve().parent
RUNS = ROOT / "runs"
ORIGINAL = RUNS / "regime-audit-20261118"
DECISION = RUNS / "decision-check-20261118"
VERSION = RUNS / "version-trial-20261118"


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    with path.open("x", encoding="utf-8") as fp:
        json.dump(value, fp, indent=2, ensure_ascii=False, allow_nan=False)
        fp.write("\n")


def check_manifest(filename):
    manifest = read(ROOT / "repro" / filename)
    files = manifest["files"]
    if manifest["schema_version"] != 1 or manifest["algorithm"] != "sha256" or not files:
        raise ValueError(f"Unsupported or empty manifest: {filename}")
    for name, expected in files.items():
        path = (ROOT.parent / name).resolve()
        if not path.is_relative_to(ROOT.parent) or not path.is_file():
            raise ValueError(f"Missing or invalid input: {name}")
        with path.open("rb") as fp:
            if hashlib.file_digest(fp, "sha256").hexdigest() != expected:
                raise ValueError(f"Input fingerprint differs: {name}")
    return len(files)


def require_equal(actual, expected, scope):
    if actual != expected:
        raise ValueError(f"Reconstruction differs from archived evidence: {scope}")


def evaluate_schedule(profile, plan):
    threshold = plan["estimated_saving_if_all_four_distinct_cells_arrive_seconds"]
    synthesis = plan["forecast_cost_of_one_synthesis_seconds"]
    require_equal(synthesis, profile["historical_first_synthesis_seconds"], "historical generation proxy")
    orders = [(b["block"], b["workers"]) for b in profile["blocks"]]
    require_equal(orders, [(1, 1), (1, 4), (2, 4), (2, 1)], "regression block order")
    parallel, serial = [], []
    for b in profile["blocks"]:
        old, new = (b["banks"][a]["wall_seconds"] for a in ("initial", "updated"))
        require_equal(old + new, b["validation_seconds"], "validation time ledger")
        modeled = max(synthesis, old) + new
        require_equal(modeled, b["using_preupdate_synthesis_proxy"]["modeled_overlap_of_incumbent_and_synthesis_seconds"],
                      "modeled overlap with synthesis")
        if b["workers"] == 4:
            parallel.append({"validation_seconds": old + new, "modeled_update_seconds": modeled})
        else:
            serial.append(old + new)
    return {"checks": profile["checks_replayed"], "serial_validation_seconds": serial, "four_workers": parallel,
            "forecast_full_menu_savings_seconds": threshold,
            "both_modeled_costs_below_forecast": all(p["modeled_update_seconds"] < threshold for p in parallel)}


def ledger(output):
    from audit_decision_check import check_freeze
    from audit_sql_latency_regime import audit
    from compare_observed_gains import compare

    forecast, _ = check_freeze(DECISION, read(DECISION / "config.json"), read(DECISION / "manifest.json"))
    gains, latency = compare(), audit()
    for filename, value in (("sql-latency.json", latency), ("observed-gains.json", gains)):
        require_equal(value, read(ORIGINAL / filename), filename)
        write(output / filename, value)
    write(output / "forecast.json", forecast)
    plan = read(ORIGINAL / "profile-plan.json")
    if not isclose(plan["estimated_saving_if_all_four_distinct_cells_arrive_seconds"],
                   forecast["all_four_seconds"], rel_tol=0, abs_tol=1e-6):
        raise ValueError("Profile plan no longer agrees with the pre-draw forecast")
    trials = {}
    for name, record in gains["trials"].items():
        summary = read(RUNS / name / "summary.json")
        solve = {}
        for arm in ("initial", "updated"):
            rows = [r for r in summary["rows"] if r["arm"] == arm]
            if len(rows) != record["pairs"] or not all(r["verified"] for r in rows):
                raise ValueError("Missing or unwitnessed paired task")
            solve[arm] = sum(r["measurement"]["capped_solve_seconds"] + r["cache_maintenance_seconds"] for r in rows)
        saved = solve["initial"] - solve["updated"]
        if not isclose(saved, record["observed_runtime_savings_seconds"], rel_tol=0, abs_tol=1e-7):
            raise ValueError("Episode clocks disagree with paired savings")
        trials[name] = {"tasks_per_arm": record["pairs"], "solve_seconds_saved_by_update": saved,
                        "update_seconds": record["update_seconds"],
                        "seconds_saved_by_keeping_initial_including_update": record["update_seconds"] - saved}
    return {"trials": trials, "historical_sql_request_waits": latency["overall"],
            "pre_draw_choice": forecast["choice"],
            "archived_validation_profile": evaluate_schedule(read(ORIGINAL / "validation-profile.json"), plan)}


def repeat_profile(output):
    from profile_update_checks import profile

    def outcomes(bank):
        return [(r["case"], r["status"], r["verified_output_and_snapshot_sha256"])
                for r in bank["checked_against_archive"]]

    file = output / "validation-profile.json"
    profile(file)
    fresh, archived = read(file), read(ORIGINAL / file.name)
    for b, a in zip(fresh["blocks"], archived["blocks"], strict=True):
        require_equal((b["block"], b["workers"]), (a["block"], a["workers"]), "bank ordering")
        for arm in ("initial", "updated"):
            require_equal(outcomes(b["banks"][arm]), outcomes(a["banks"][arm]), "per-case program output")
    return evaluate_schedule(fresh, read(ORIGINAL / "profile-plan.json"))


def run(mode, output):
    input_count = check_manifest("input-manifest.json")
    bundle_index = ROOT / "repro" / "bundle-manifest.json"
    bundle_count = check_manifest(bundle_index.name) if bundle_index.exists() else None
    stats = {"mode": mode, "input_files_verified": input_count, "bundle_files_verified": bundle_count,
             "python": platform.python_version(), "host_sqlite": sqlite3.sqlite_version, "platform": platform.system(),
             "live_model_requests": 0}
    if mode in {"contrast", "transfer", "full"}:
        from isolated_sql import preflight_image
        stats["worker_image"] = preflight_image()
    if mode != "transfer":
        print("Recomputing forecast, paired time ledgers, and SQL request statistics ...", flush=True)
        stats["historical"] = ledger(output)
    if mode == "full":
        from repro.replay_trials import replay_trials
        from audit_warm_plans import audit

        print("Rebuilding both historical task streams; verifying reports and fallback receipts ...", flush=True)
        replay_trials(VERSION, DECISION, output / "trials")
        stats["historical_witnesses_replayed"] = {k: read(output / "trials" / f"{k}-audit.json")["physical_sql_witnesses"]
                                                  for k in ("step8", "step9")}
        print("Comparing SQLite instructions on each original pair ...", flush=True)
        path = output / "warm-plans.json"
        audit(path)
        plans = read(path)
        require_equal(plans, read(ORIGINAL / path.name), "paired SQLite instruction listings and positive control")
        stats["warm_plan_pairs"] = plans["both_cache_hits"]
        print("Timing the original regression bank again ...", flush=True)
        stats["new_local_validation_profile"] = repeat_profile(output)
    if mode in {"contrast", "full"}:
        from repro.coverage_contrast import run_contrast

        print("Comparing two and four distinct combinations at a fixed task count ...", flush=True)
        path = output / "coverage-contrast.json"
        result = run_contrast(path)
        stats["coverage_contrast"] = {"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                      "all_predictions_matched": result["all_predictions_matched"],
                                      "comparisons": result["comparisons"]}
        for row in result["comparisons"]:
            arms = row["observed"]
            print(f"{row['block']} / {row['regime']}: fallback entries "
                  f"{arms['initial']['fallback_replay']} (initial), {arms['updated']['fallback_replay']} (updated).")
    if mode in {"transfer", "full"}:
        from repro.transfer_archive import replay_transfer

        print("Replaying all three edit-transfer policies and reconciling the original clocks ...", flush=True)
        stats["transfer"] = replay_transfer(ROOT, output / "transfer")
    stats["status"] = "completed"
    write(output / "summary.json", stats)
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("ledger", "contrast", "transfer", "full"), default="ledger")
    parser.add_argument("--output", type=Path, help="new or empty output directory (default: reproductions/<timestamp>)")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error("Use Python 3.12.3 for the recorded environment (the ledger requires Python 3.11+).")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    output = (args.output or ROOT / "reproductions" / stamp).resolve()
    if output.is_relative_to(RUNS) or output.is_relative_to(ROOT / "repro"):
        parser.error("Choose an output directory outside archived evidence and reproduction sources.")
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        parser.error(f"Output directory is not empty: {output}")
    write(output / "run-settings.json", {"started_utc": stamp, "mode": args.mode})
    try:
        run(args.mode, output)
    except Exception as error:
        write(output / "failure.json", {"type": type(error).__name__, "message": str(error)})
        raise
    print(f"Completed. Results in {output}", flush=True)


if __name__ == "__main__":
    main()
