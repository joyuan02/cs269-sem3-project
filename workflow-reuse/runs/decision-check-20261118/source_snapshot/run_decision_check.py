"""Lock a history-only choice, draw a fresh workload, and measure both alternatives."""

import argparse
from collections import Counter
from itertools import product
from pathlib import Path
import random
import secrets
from tempfile import TemporaryDirectory

from decision_forecast import make_forecast
from dynamic_sql import TRANSPORT_PATH, parse_api_key
from engine import context_key
from isolated_sql import preflight_image
from run_builder_pilot import frozen_sources, read, require_same_sources
from run_dynamic_pilot import ROOT, digest, save
from run_mapped_pilot import episode
from run_transfer_stream import FAMILIES, LAYOUTS, RULES, freeze_task, load_task, prior_inputs
from run_update_pilot import make_cache
from run_version_trial import ARMS, conclude, frozen_versions


HORIZON = 12
PREVIOUS = ROOT / "runs/version-trial-20261118"


def lock_forecast(output):
    output.mkdir(parents=True, exist_ok=False)
    forecast = make_forecast(HORIZON)
    save(output / "forecast.json", forecast)
    files, hashes = frozen_sources(output)
    old = read(PREVIOUS / "config.json")
    if any(hashes.get(k) != v for k, v in old["sources_sha256"].items()):
        raise ValueError("a policy or parent dependency changed")
    _, provenance = frozen_versions()
    config = {k: old[k] for k in ("seed_history_sha256", "enrollment_sha256", "worker_image",
                                   "model", "effort", "task_budget_seconds", "source_catalog")}
    config.update(provenance, forecast_sha256=digest(output / "forecast.json"), sources_sha256=hashes,
                  horizon=HORIZON, distribution="IID uniform with replacement over the 12 registered logical cells",
                  scope="one new controlled workload after forecast lock; both versions reused",
                  choice_rule="choose updated only when expected runtime saving exceeds estimated update cost",
                  scoring="same verified outcomes, compare task solving plus the measured incremental update cost",
                  arm_order="six requests each arm first, shuffled independently of the sampled cells",
                  timing_note="actual historical setup cost is for scoring, excluded from the forecast",
                  consumer="experimenter with local pre-update telemetry and specified workload distribution")
    save(output / "config.json", config)
    require_same_sources(files, hashes)
    print({"plan_sha256": digest(output / "config.json"), "fixed_choice": forecast["choice"],
           "expected_saved_seconds": forecast["expected_seconds_saved"],
           "estimated_update_cost": forecast["update_cost_proxy_seconds"]}, flush=True)


def schedule(seed):
    rng = random.Random(seed)
    cells = list(product(FAMILIES, LAYOUTS, RULES))
    sampled = [rng.choice(cells) for _ in range(HORIZON)]
    seeds = rng.sample(range(20_000_000, 90_000_000), HORIZON)
    first = list(ARMS) * (HORIZON // 2)
    rng.shuffle(first)
    counts = Counter()
    manifest = []
    for i, (cell, db_seed, arm) in enumerate(zip(sampled, seeds, first, strict=True), 1):
        family, layout, rule = cell
        counts[cell] += 1
        n = counts[cell]
        rename = ("table_only" if n % 2 else "column_only") if layout == "v2" else "identity"
        bucket = "repeat" if n > 1 else ("prefix_first" if rule == "base" else "uncovered_first")
        manifest.append({"index": i, "case": f"task_{i:02d}", "family": family, "layout": layout, "rule": rule,
                         "occurrence": n, "seed": db_seed, "rename": rename, "bucket": bucket,
                         "arm_order": [arm, next(a for a in ARMS if a != arm)]})
    return manifest


def check_plan(output, expected):
    if digest(output / "config.json") != expected:
        raise ValueError("plan fingerprint changed")
    cfg = read(output / "config.json")
    if (cfg["forecast_sha256"] != digest(output / "forecast.json")
            or make_forecast(HORIZON) != read(output / "forecast.json")):
        raise ValueError("forecast or its historical inputs changed")
    files = [TRANSPORT_PATH if n == TRANSPORT_PATH.name else ROOT / n for n in cfg["sources_sha256"]]
    require_same_sources(files, cfg["sources_sha256"])
    return cfg, files


def draw(output, expected):
    check_plan(output, expected)
    # Reserve the single draw before generating or inspecting any outcomes.
    with (output / "draw.json").open("x", encoding="utf-8") as file:
        import json
        seed = secrets.randbits(63)
        json.dump({"seed": seed, "config_sha256": expected}, file, indent=2)
    manifest = schedule(seed)
    save(output / "manifest.json", manifest)
    for folder in ("databases", "verifier_inputs"):
        (output / folder).mkdir()
    prefix, catalog = prior_inputs()
    prefix_keys = {context_key(item["observation"]) for item in prefix}
    with TemporaryDirectory() as tmp:
        controls = [freeze_task(output, Path(tmp), spec, catalog[(spec["family"], spec["layout"])], prefix_keys)
                    for spec in manifest]
    if len({r["snapshot_sha256"] for r in controls}) != HORIZON:
        raise ValueError("duplicate fresh database")
    save(output / "controls.json", controls)
    save(output / "lock.json", {f"{name}_sha256": digest(output / f"{name}.json")
                                for name in ("config", "forecast", "draw", "manifest", "controls")})
    print({"cases": len(manifest), "lock_sha256": digest(output / "lock.json"),
           "distinguishable_rules": sum(r["opposite_rule_rejected"] for r in controls)}, flush=True)


def score(summary, forecast, manifest):
    totals = summary["totals"]
    choice = forecast["choice"]
    alternative = next(a for a in ARMS if a != choice)
    all_verified = all(totals[a]["verified"] == len(manifest) for a in ARMS)
    diff = totals[choice]["decision_seconds"] - totals[alternative]["decision_seconds"]
    comparable = all(p["initial_verified"] == p["updated_verified"] for p in summary["pairs"])
    winner = None
    if comparable:
        winner = "tie" if diff == 0 else (choice if diff < 0 else alternative)
    potential = {(r["family"], r["layout"]) for r in manifest if r["layout"] != "v1" and r["rule"] == "changed"}
    return {"choice": choice, "actual_lowest_time_arm": winner,
            "chosen_minus_alternative_seconds": diff,
            "realized_solve_seconds_saved": totals["initial"]["evaluation_seconds"] - totals["updated"]["evaluation_seconds"],
            "projected_saving_for_draw_seconds": sum(r["seconds_saved_if_success"] for r in forecast["cells"]
                                                    if (r["family"], r["layout"]) in potential),
            "eligible_distinct": len(potential),
            "observed_additional_direct_cases": [p["case"] for p in summary["pairs"] if p["additional_direct_coverage"]],
            "correct_on_all_tasks": all_verified}


def run(output, expected):
    if digest(output / "lock.json") != expected:
        raise ValueError("draw fingerprint changed")
    locked = read(output / "lock.json")
    if any(digest(output / f"{n}.json") != locked[f"{n}_sha256"]
           for n in ("config", "forecast", "draw", "manifest", "controls")):
        raise ValueError("a locked input changed")
    cfg, files = check_plan(output, locked["config_sha256"])
    if preflight_image() != cfg["worker_image"]:
        raise ValueError("worker changed")
    manifest = read(output / "manifest.json")
    draw_record = read(output / "draw.json")
    if manifest != schedule(draw_record["seed"]) or draw_record["config_sha256"] != locked["config_sha256"]:
        raise ValueError("manifest disagrees with recorded draw")
    tasks = [load_task(output, spec, r) for spec, r in zip(manifest, read(output / "controls.json"), strict=True)]
    prefix, catalog = prior_inputs()
    if (digest(ROOT / "runs/dynamic-dev-20261118/verified_history.json") != cfg["seed_history_sha256"]
            or digest(ROOT / "runs/update-dev-20261118/new_verified_history.json") != cfg["enrollment_sha256"]):
        raise ValueError("starting history changed")
    builders, provenance = frozen_versions()
    if any(cfg[k] != v for k, v in provenance.items()):
        raise ValueError("frozen versions changed")
    private = {a: {"cache": make_cache(prefix), "mappings": {}, "history": list(prefix)} for a in ARMS}
    key = parse_api_key((ROOT.parent / "skill-reuse/.env.local").read_text(encoding="utf-8-sig"))
    for a in ARMS:
        (output / a / "fallback").mkdir(parents=True, exist_ok=False)
    summary = {"status": "running", "rows": []}
    save(output / "summary.json", summary)
    for spec, task in zip(manifest, tasks, strict=True):
        for arm in spec["arm_order"]:
            require_same_sources(files, cfg["sources_sha256"])
            row = episode(task, "mapped_builder", private[arm], catalog[(task.family, spec["layout"])],
                          builders[arm], key, output / arm)
            row.update({k: spec[k] for k in ("index", "layout", "rename", "bucket", "occurrence")}, arm=arm)
            summary["rows"].append(row)
            save(output / "summary.json", summary)
            if row["fatal"]:
                raise RuntimeError("infrastructure failure; partial rows saved")
        print({"paired": spec["index"]}, flush=True)
    require_same_sources(files, cfg["sources_sha256"])
    summary.update(conclude(summary["rows"], cfg, manifest))
    summary["by_bucket"] = {k: v for k, v in summary["by_bucket"].items() if v["initial"]["tasks"]}
    summary["decision_check"] = score(summary, read(output / "forecast.json"), manifest)
    summary["status"] = "completed"
    save(output / "summary.json", summary)
    print(summary["decision_check"], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--draw-plan")
    mode.add_argument("--execute-draw")
    args = parser.parse_args()
    output = args.run_dir.resolve()
    if not output.is_relative_to(ROOT / "runs"):
        parser.error("choose a fresh path under runs")
    if args.draw_plan:
        draw(output, args.draw_plan)
    elif args.execute_draw:
        run(output, args.execute_draw)
    else:
        lock_forecast(output)


if __name__ == "__main__":
    main()
