"""Independently reconstruct the workload draw, prior forecast and both policies' responses."""

import argparse
from collections import Counter
from itertools import product
from math import isclose
from pathlib import Path
import random
from tempfile import TemporaryDirectory

from audit_mapped_pilot import checked_inputs, require
from audit_transfer_stream import recreate_case
from audit_version_trial import ARMS, INITIAL, UPDATED, arm_replay, check_ledgers
from decision_forecast import make_forecast
from engine import Query, context_key
from fixtures import build_tasks
from isolated_sql import IsolatedToolSession
from run_builder_pilot import read
from run_dynamic_pilot import ROOT, TASKS, digest, save


HORIZON = 12
CELLS = tuple(product(("revenue", "inventory"), ("v1", "v2", "v3"), ("base", "changed")))


def programs(config):
    inc, rev = (read(directory / "summary.json") for directory in (INITIAL, UPDATED))
    old, new = INITIAL / inc["frozen_candidate"], UPDATED / rev["promoted"]["path"]
    require(digest(old) == inc["frozen_candidate_sha256"] == config["initial_builder_sha256"]
            and digest(new) == rev["promoted"]["sha256"] == config["builder_sha256"],
            "frozen programs differ from historical artifacts")
    require(inc["construction_elapsed_seconds"] == config["initial_program_seconds"]
            and rev["update_seconds"] == config["update_seconds"], "historical construction costs changed")
    return {arm: path.read_bytes().decode("utf-8") for arm, path in zip(ARMS, (old, new), strict=True)}


def replay(directory, working, config, summary, manifest):
    sources = programs(config)
    templates = {t.case_id: t for t in build_tasks(working / "prefix")}
    history = checked_inputs(directory, templates)
    for name, entry in zip(TASKS, history[:len(TASKS)], strict=True):
        session = IsolatedToolSession(templates[name])
        query = Query(entry["sql"], entry["observation"]["request"]["parameters"])
        require(session.verify(session.execute(query)), "initial prefix failed re-verification")
    prefix = {context_key(t["observation"]): t["sql"] for t in history}
    require(len(prefix) == 6 and len(history) == 8, "prefix differs from the deployment checkpoint")
    states = {arm: {"cache": dict(prefix), "history": list(history), "maps": set()} for arm in ARMS}
    snapshots, cells, reconstructed = set(), Counter(), {a: Counter() for a in ARMS}
    witnesses = Counter()
    controls = read(directory / "controls.json")
    require(len(controls) == len(manifest) == HORIZON, "unexpected number of tasks")
    require([(r["case"], r["arm"]) for r in summary["rows"]] ==
            [(item["case"], a) for item in manifest for a in item["arm_order"]], "policy order differs")
    for n, (item, control) in enumerate(zip(manifest, controls, strict=True)):
        task, canonical, physical, mapping, adapter, opposite_rejected = recreate_case(directory, working / "tasks", item)
        cell = tuple(item[k] for k in ("family", "layout", "rule"))
        cells[cell] += 1
        key = context_key(canonical)
        occurrence = cells[cell]
        bucket = "repeat" if occurrence > 1 else ("prefix_first" if key in prefix else "uncovered_first")
        require(item["occurrence"] == occurrence and item["bucket"] == bucket and item["index"] == n + 1
                and item["case"] == f"task_{n+1:02d}", "replication, starting coverage or index differs")
        require(item["rename"] == (("table_only" if occurrence % 2 else "column_only")
                                   if item["layout"] == "v2" else "identity"), "rename condition differs")
        require(control["case"] == task.case_id and control["logical_key"] == key
                and control["snapshot_sha256"] == digest(task.db_path)
                and control["snapshot_sha256"] not in snapshots and control["reference_verified"]
                and control["opposite_rule_rejected"] == opposite_rejected, "saved snapshot or control changed")
        snapshots.add(control["snapshot_sha256"])
        private = directory / "verifier_inputs" / (item["case"] + ".json")
        expect = {"documentation": physical["documentation"], "request": physical["request"],
                  "expected_rows": [list(r) for r in task.expected_rows], "output_columns": physical["output_columns"]}
        require(read(private) == expect and digest(private) == control["verifier_input_sha256"]
                and control["parameters"] == physical["request"]["parameters"]
                and control["row_count"] == len(task.expected_rows), "private verifier input changed")
        for row in summary["rows"][2*n:2*n+2]:
            a = row["arm"]
            state = states[a]
            map_key = cell[:2] + (item["rename"],)
            require(all(row[k] == item[k] for k in ("index", "case", "family", "layout", "rule", "rename",
                                                    "bucket", "occurrence")) and not row["fatal"]
                    and row["mapping"] == mapping and row["snapshot_sha256"] == control["snapshot_sha256"]
                    and row["parameters"] == physical["request"]["parameters"]
                    and row["map_hit"] == (map_key in state["maps"]), "runtime input or mapping differs")
            state["maps"].add(map_key)
            result = arm_replay(directory, row, task, canonical, adapter, state, sources[a])
            reconstructed[a][result] += 1
            witnesses[a] += row["verified"]
    observed_buckets = {r["bucket"] for r in summary["rows"]}
    for bucket, results in summary["by_bucket"].items():
        if bucket not in observed_buckets:
            require(all(not any(stats.values()) for stats in results.values()), "nonempty ledger for absent bucket")
    ledger = dict(summary, by_bucket={k: v for k, v in summary["by_bucket"].items() if k in observed_buckets})
    added = check_ledgers(ledger, config, manifest)
    return {"physical_sql_witnesses": witnesses, "actual_builder_responses": reconstructed,
            "additional_coverage_cases": added, "unique_cells": len(cells),
            "distinct_databases": len(snapshots), "prefix_records_replayed": len(history),
            "historical_and_online_query_states_reconciled": True,
            "physical_queries_counterfactuals_and_paired_ledgers_reconciled": True}


def check_freeze(directory, config, manifest):
    forecast, draw, lock = (read(directory / name) for name in ("forecast.json", "draw.json", "lock.json"))
    for name in ("config", "draw", "forecast", "manifest", "controls"):
        require(lock[name + "_sha256"] == digest(directory / (name + ".json")), "frozen input changed: " + name)
    require(draw["config_sha256"] == lock["config_sha256"] and config["forecast_sha256"] == lock["forecast_sha256"],
            "seed draw does not reference frozen forecast")
    # These hashes establish what the draw was linked to; OS entropy provenance
    # and lack of discarded alternative runs cannot be certified from local files.
    rng = random.Random(draw["seed"])
    selected = [rng.choice(CELLS) for _ in range(HORIZON)]
    database_seeds = rng.sample(range(20_000_000, 90_000_000), HORIZON)
    first_arms = list(ARMS) * (HORIZON // 2)
    rng.shuffle(first_arms)
    for item, cell, seed, first in zip(manifest, selected, database_seeds, first_arms, strict=True):
        require(tuple(item[k] for k in ("family", "layout", "rule")) == cell and seed == item["seed"]
                and item["arm_order"] == [first, next(a for a in ARMS if a != first)], "draw differs")
    require(forecast == make_forecast(HORIZON), "forecast differs from prior-only recomputation")
    evidence = {"runs/builder-dev-20261118/summary.json"}
    evidence.update(f"runs/update-dev-20261118/enrollment/{family}_{kind}/summary.json"
                    for family in ("revenue", "inventory") for kind in ("new_schema", "new_representation"))
    require(set(forecast["evidence_sha256"]) == evidence, "forecast used unregistered evidence sources")
    require(all(digest(ROOT / name) == h for name, h in forecast["evidence_sha256"].items()),
            "historical evidence changed")
    probabilities = 1 - (11 / 12) ** HORIZON
    gains = {(c["family"], c["layout"], c["rule"]): c for c in forecast["cells"]}
    expected_cells = {cell for cell in CELLS if cell[1] != "v1" and cell[2] == "changed"}
    require(set(gains) == expected_cells and len(forecast["cells"]) == len(expected_cells),
            "modeled candidate cells changed")
    for c in gains.values():
        difference = (c["base_rule_decline_seconds"] + c["base_rule_dynamic_witness_seconds"]
                      - c["original_layout_changed_rule_direct_seconds"])
        require(isclose(c["seconds_saved_if_success"], difference), "cell saving arithmetic changed")
    expected = probabilities * sum(c["seconds_saved_if_success"] for c in gains.values())
    update = sum(forecast[k] for k in ("synthesis_proxy_seconds", "incumbent_validation_proxy_seconds",
                                       "candidate_validation_proxy_seconds"))
    require(forecast["context_count"] == 12 and forecast["horizon"] == HORIZON
            and isclose(forecast["appearance_probability"], probabilities)
            and isclose(forecast["expected_distinct_eligible_contexts"], probabilities*len(gains))
            and isclose(forecast["expected_seconds_saved"], expected) and isclose(forecast["update_cost_proxy_seconds"], update)
            and forecast["choice"] == ("updated" if expected > update else "initial"), "forecast choice differs")
    return forecast, gains


def check_decision(summary, manifest, forecast, gains, added):
    outcome = summary["decision_check"]
    observed = {tuple(i[k] for k in ("family", "layout", "rule")) for i in manifest} & gains.keys()
    projected = sum(gains[cell]["seconds_saved_if_success"] for cell in observed)
    initial, updated = (summary["totals"][a] for a in ARMS)
    both_passed_all = initial["verified"] == updated["verified"] == len(manifest)
    best = None
    if initial["verified"] == updated["verified"]:
        if initial["decision_seconds"] == updated["decision_seconds"]:
            best = "tie"
        else:
            best = min(ARMS, key=lambda a: summary["totals"][a]["decision_seconds"])
    chosen = forecast["choice"]
    alternative = next(a for a in ARMS if chosen != a)
    difference = summary["totals"][chosen]["decision_seconds"] - summary["totals"][alternative]["decision_seconds"]
    realized = initial["evaluation_seconds"] - updated["evaluation_seconds"]
    require(outcome["choice"] == chosen and outcome["actual_lowest_time_arm"] == best
            and outcome["correct_on_all_tasks"] == both_passed_all
            and outcome["eligible_distinct"] == len(observed)
            and isclose(outcome["realized_solve_seconds_saved"], realized, abs_tol=1e-8)
            and isclose(outcome["projected_saving_for_draw_seconds"], projected, abs_tol=1e-8),
            "realized score or conditional prediction disagrees")
    # In the archive the observed count or the concrete cases can be reported;
    # require exact match in either representation.
    require(outcome["observed_additional_direct_cases"] in (added, len(added)),
            "observed incremental direct coverage differs")
    if best is None and outcome["chosen_minus_alternative_seconds"] is None:
        pass
    else:
        require(isclose(outcome["chosen_minus_alternative_seconds"], difference, abs_tol=1e-8),
                "cost of chosen deployment differs")
    return {"prior_choice": chosen, "realized_lowest_time_arm": best, "distinct_eligible_drawn": len(observed),
            "actual_additional_direct_cases": added, "realized_execution_saving_seconds": realized}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    directory = parser.parse_args().run_dir.resolve()
    config, summary, manifest = (read(directory / name) for name in ("config.json", "summary.json", "manifest.json"))
    require(summary["status"] == "completed", "run is incomplete")
    forecast, gains = check_freeze(directory, config, manifest)
    with TemporaryDirectory() as working:
        result = replay(directory, Path(working), config, summary, manifest)
    result["decision_check"] = check_decision(summary, manifest, forecast, gains, result["additional_coverage_cases"])
    result.update(status="verified", forecast_hash_chain_and_draw_reproduced=True,
                  forecast_recomputed_from_prior_sources=True,
                  api_calls={a: summary["totals"][a]["api_calls"] for a in ARMS})
    save(directory / "audit.json", result)
    print(result)


if __name__ == "__main__":
    main()
