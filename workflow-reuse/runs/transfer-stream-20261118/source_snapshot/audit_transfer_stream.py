"""Reconstruct the prospective transfer experiment from its saved inputs and outputs."""

import argparse
from collections import Counter
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from itertools import product
from math import isclose, isfinite
from pathlib import Path
import random
import sqlite3
from tempfile import TemporaryDirectory

from audit_mapped_pilot import audit_fallback, checked_inputs, require
from engine import Query, ToolSession, context_key, validate_parameter_contract
from fixtures import build_tasks, inventory_oracle, revenue_oracle
from isolated_builder import execute_builder
from isolated_sql import IsolatedToolSession
from mapped_schema import validate_mapping
from reference_queries import build_reference
from rename_fixtures import _quoted, _replace_documentation
from run_builder_pilot import read
from run_dynamic_pilot import ROOT, TASKS, TASK_BUDGET, digest, save
from stream_cases import build_stream_task


ARMS = ("mapped_cache", "mapped_builder")
PRIOR = ROOT / "runs" / "update-dev-20261118"


def validate_clock(row):
    m = row["measurement"]
    duration = m["elapsed_seconds"]
    require(m["budget_seconds"] == TASK_BUDGET and isfinite(duration) and duration >= 0,
            "invalid budget or clock")
    counts = Counter()
    ends = []
    for event in m["events"]:
        start, elapsed = event["started_seconds"], event["elapsed_seconds"]
        require(0 <= start <= duration and 0 <= elapsed and start + elapsed <= duration + 1e-5,
                "event falls outside task clock")
        counts[event["operation"]] += 1
        if event["operation"] == "verify" and event["status"] == "ok":
            ends.append(start + elapsed)
    require(all(counts[k] == n for k, n in m["primitive_counts"].items()), "primitive count mismatch")
    require(m["witness_found"] == row["verified"], "recorded outcome and clock disagree")
    witness = m["time_to_witness_seconds"]
    if row["verified"]:
        require(witness is not None and 0 < witness <= min(duration, TASK_BUDGET)
                and ends and isclose(witness, ends[-1], abs_tol=0.01),
                "recorded first witness outside final verification")
        require(witness == m["capped_solve_seconds"], "verified witness cost mismatch")
    else:
        require(witness is None and m["capped_solve_seconds"] == TASK_BUDGET,
                "unverified response escaped cap")


def counterfactual_check(task):
    """Only trusted developer-written reference SQL is run in process here."""
    oracle = revenue_oracle if task.family == "revenue" else inventory_oracle
    require(oracle(task.oracle_records, task.request) == task.expected_rows, "oracle records disagree")
    request = deepcopy(task.request)
    rules = request["rules"]
    if task.family == "revenue":
        rules["refund_time"] = {"all_successful": "before_report_end",
                                "before_report_end": "all_successful"}[rules["refund_time"]]
    else:
        rules["metric"] = {"on_hand": "available", "available": "on_hand"}[rules["metric"]]
    opposite = replace(task, request=request, expected_rows=oracle(task.oracle_records, request))
    correct, other = ToolSession(task), ToolSession(opposite)
    own_reference = build_reference(correct.inspect())
    other_reference = build_reference(other.inspect())
    require(correct.verify(correct.execute(own_reference)) and other.verify(other.execute(other_reference)),
            "independent reference or counterfactual disagrees with logical records")
    distinguishable = task.expected_rows != opposite.expected_rows
    require(correct.verify(correct.execute(other_reference)) == (not distinguishable),
            "wrong-rule result disagrees with expected contrast")
    return distinguishable


def expected_mapping(schema, family, kind):
    def alias(name, is_table):
        if kind != ("table_only" if is_table else "column_only"):
            return name
        signature = sha256(f"cs269-stream7/{family}/{kind}/{name}".encode("ascii")).hexdigest()[:10]
        return ("rel_" if is_table else "field_") + signature

    return {"tables": {t["name"]: alias(t["name"], True) for t in schema},
            "columns": {t["name"]: {c["name"]: alias(c["name"], False) for c in t["columns"]}
                        for t in schema}}


def rows_at(path, table, columns):
    db = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(db, uri=True)) as conn:
        sql = "SELECT " + ", ".join(_quoted(c) for c in columns) + " FROM " + _quoted(table)
        return Counter(conn.execute(sql))


def recreate_case(directory, working, item):
    canonical_task = build_stream_task(working, item["family"], item["layout"], item["rule"], item["seed"])
    canonical = ToolSession(canonical_task).inspect()
    expected = expected_mapping(canonical["schema"], item["family"], item["rename"])
    db = directory / "databases" / (item["case"] + ".sqlite")
    renamed = dict(expected["tables"])
    for cols in expected["columns"].values():
        renamed.update(cols)
    renamed = {old: new for old, new in renamed.items() if old != new}
    doc = _replace_documentation(canonical_task.documentation, renamed) if renamed else canonical_task.documentation
    task = replace(canonical_task, case_id=item["case"], db_path=db, documentation=doc)
    physical = ToolSession(task).inspect()
    adapter = validate_mapping(canonical, physical, expected)
    for table, columns in expected["columns"].items():
        orig = rows_at(canonical_task.db_path, table, columns)
        current = rows_at(db, expected["tables"][table], columns.values())
        require(orig == current, f"saved physical rows differ from seeded records: {task.case_id}/{table}")
    return task, canonical, physical, expected, adapter, counterfactual_check(canonical_task)


def step_time(row):
    require(isfinite(row["cache_maintenance_seconds"]) and row["cache_maintenance_seconds"] >= 0,
            "invalid maintenance time")
    return row["measurement"]["capped_solve_seconds"] + row["cache_maintenance_seconds"]


def audit_ledgers(summary, config, manifest):
    initial = read(ROOT / "runs/builder-dev-20261118/summary.json")["construction_elapsed_seconds"]
    update = read(PRIOR / "summary.json")["update_seconds"]
    require(initial == config["initial_program_seconds"] and update == config["update_seconds"],
            "setup cost differs from original run")
    cumulative = {"mapped_cache": 0.0, "mapped_builder": initial + update}
    rows = summary["rows"]
    for item, saved in zip(manifest, summary["cumulative"], strict=True):
        require(item["index"] == saved["index"] and item["case"] == saved["case"], "cumulative index mismatch")
        for row in rows:
            if row["case"] == item["case"]:
                cumulative[row["arm"]] += step_time(row)
        require(all(isclose(cumulative[a], saved[a]) for a in ARMS)
                and isclose(cumulative["mapped_builder"] - cumulative["mapped_cache"],
                            saved["builder_minus_cache_seconds"], abs_tol=1e-8), "prefix ledger mismatch")
    for arm in ARMS:
        episodes = [r for r in rows if r["arm"] == arm]
        buckets = summary["by_bucket"]
        for group, totals in [(episodes, summary["totals"][arm])] + [
            ([r for r in episodes if r["bucket"] == bucket], result[arm]) for bucket, result in buckets.items()
        ]:
            require(totals["tasks"] == len(group) and totals["verified"] == sum(r["verified"] for r in group)
                    and totals["api_calls"] == sum(r["api_calls"] for r in group)
                    and isclose(totals["evaluation_seconds"], sum(step_time(r) for r in group)),
                    "task/verification/call/time aggregates disagree")
        totals = summary["totals"][arm]
        require(set(buckets) == {r["bucket"] for r in episodes}
                and totals["total_tokens"] == sum(r["total_tokens"] for r in episodes)
                and isclose(totals["total_seconds"], cumulative[arm])
                and isclose(totals["program_construction_seconds"], initial + update if arm == "mapped_builder" else 0),
                "total ledger mismatch")


def audit(directory, working):
    summary, config = (read(directory / p) for p in ("summary.json", "config.json"))
    manifest = read(directory / "manifest.json")
    controls = read(directory / "controls.json")
    require(summary["status"] == "completed", "run is incomplete")
    require(digest(directory / "manifest.json") == config["manifest_sha256"], "manifest fingerprint mismatch")
    require(digest(directory / "controls.json") == config["controls_sha256"]
            and len(controls) == len(manifest), "frozen control fingerprint/length mismatch")
    previous_sources = read(ROOT / "runs/mapped-dev-20261118/config.json")["sources_sha256"]
    require(all(config["sources_sha256"].get(k) == h for k, h in previous_sources.items()),
            "a frozen policy dependency differs from step 6")
    templates = {t.case_id: t for t in build_tasks(working / "prefix")}
    prefix = checked_inputs(directory, templates)
    for name, item in zip(TASKS, prefix[:len(TASKS)], strict=True):
        s = IsolatedToolSession(templates[name])
        require(s.verify(s.execute(Query(item["sql"], item["observation"]["request"]["parameters"]))),
                f"initial prefix did not reproduce: {name}")
    prefix_cache = {context_key(i["observation"]): i["sql"] for i in prefix}
    require(len(prefix) == 8 and len(prefix_cache) == 6, "unexpected prefix")
    promoted = read(PRIOR / "summary.json")["promoted"]
    source = (PRIOR / promoted["path"]).read_bytes().decode("utf-8")
    histories = {a: list(prefix) for a in ARMS}
    caches = {a: dict(prefix_cache) for a in ARMS}
    seen_maps = {a: set() for a in ARMS}
    routes = {a: Counter() for a in ARMS}
    counts, distinct, replays = Counter(), [], Counter()
    builder_trials, model_calls, verified_prompts, tokens = 0, 0, 0, 0
    rows = summary["rows"]
    require(len(manifest) == 24 and len(set(i["seed"] for i in manifest)) == 24,
            "expected 24 different task seeds")
    rng = random.Random(config["schedule_seed"])
    contexts = list(product(("revenue", "inventory"), ("v1", "v2", "v3"), ("base", "changed"))) * 2
    first_arms = list(ARMS) * 12
    rng.shuffle(contexts)
    rng.shuffle(first_arms)
    expected_seeds = rng.sample(range(1_000_000, 9_999_999), 24)
    require(contexts == [(i["family"], i["layout"], i["rule"]) for i in manifest]
            and expected_seeds == [i["seed"] for i in manifest]
            and first_arms == [i["arm_order"][0] for i in manifest], "seeded schedule differs")
    expected_order = [(i["case"], a) for i in manifest for a in i["arm_order"]]
    require([(r["case"], r["arm"]) for r in rows] == expected_order, "policy execution order differs")
    physical_hashes = set()
    for index, item in enumerate(manifest, 1):
        fam, layout, rule = (item[k] for k in ("family", "layout", "rule"))
        counts[(fam, layout, rule)] += 1
        occ = counts[(fam, layout, rule)]
        require(item["case"] == f"task_{index:02d}" and item["index"] == index
                and occ == item["occurrence"] and sorted(item["arm_order"]) == sorted(ARMS),
                "manifest item is incomplete")
        kind = ("table_only" if occ == 1 else "column_only") if layout == "v2" else "identity"
        require(item["rename"] == kind, "manifest rename schedule differs")
        task, canonical, physical, expected, adapter, identifiable = recreate_case(directory, working / "rebuild", item)
        key = context_key(canonical)
        bucket = "repeat" if occ > 1 else ("prefix_first" if key in prefix_cache else "uncovered_first")
        require(bucket == item["bucket"], "prefix coverage class mismatch")
        if identifiable:
            distinct.append(item["case"])
        snapshot = digest(task.db_path)
        control = controls[index - 1]
        private_path = directory / "verifier_inputs" / (task.case_id + ".json")
        reconstructed = {"request": physical["request"], "documentation": physical["documentation"],
                         "output_columns": physical["output_columns"],
                         "expected_rows": [list(values) for values in task.expected_rows]}
        require(private_path.is_file() and digest(private_path) == control["verifier_input_sha256"]
                and read(private_path) == reconstructed and control["parameters"] == physical["request"]["parameters"]
                and control["case"] == task.case_id and control["snapshot_sha256"] == snapshot
                and control["opposite_rule_rejected"] == identifiable and control["reference_verified"]
                and control["logical_key"] == key and control["row_count"] == len(task.expected_rows),
                "frozen verifier input or control differs from regenerated task")
        require(snapshot not in physical_hashes, "duplicate physical stream snapshot")
        physical_hashes.add(snapshot)
        for row in rows[2 * (index - 1):2 * index]:
            arm = row["arm"]
            require(all(row[k] == item[k] for k in ("index", "case", "family", "layout", "rule", "rename",
                                                      "bucket", "occurrence")), "row labels differ from manifest")
            require(snapshot == row["snapshot_sha256"] and key == row["policy_context_key"]
                    and row["mapping"] == expected and row["parameters"] == canonical["request"]["parameters"],
                    f"database, mapping, public context or bindings differ: {item['case']}/{arm}")
            map_key = (fam, layout, kind)
            require(row["map_hit"] == (map_key in seen_maps[arm]), "mapping cache state mismatch")
            seen_maps[arm].add(map_key)
            cached = caches[arm].get(key)
            require(row["hit"] == (cached is not None), "query cache state mismatch")
            validate_clock(row)
            calls, usage = audit_fallback(directory, row, canonical, histories[arm], task)
            require(calls == row["api_calls"] and usage == row["total_tokens"], "model use differs from receipts")
            folder = directory / "fallback" / f"{item['case']}__{arm}"
            if folder.is_dir():
                require(read(folder / "observation.json") == canonical, "fallback used a different observation")
                verified_prompts += len(list(folder.glob("attempt-*.request.json")))
            model_calls += calls
            tokens += usage
            routes[arm][row["route"]] += 1
            m = row["measurement"]
            attempts = [e for e in m["events"] if e["operation"] == "build_query"]
            should_call = arm == "mapped_builder" and cached is None
            require(len(attempts) == int(should_call), "unexpected number of builder calls")
            if should_call and row["route"] == "builder":
                candidate = execute_builder(source, canonical, timeout_seconds=20)
                require(candidate["kind"] == "ok" and candidate["sql"] == row["canonical_sql"]
                        and candidate["parameters"] == row["parameters"], "frozen builder output did not reproduce")
                builder_trials += 1
            if row["route"] == "dynamic":
                require(folder.is_dir(), "dynamic fallback lacks an attempt record")
            elif row["route"] == "cache":
                require(cached is not None and calls == 0 and row["canonical_sql"] == cached, "incorrect cache route")
            else:
                require(row["route"] == "builder" and should_call and calls == 0, "incorrect builder route")
            if not row["verified"]:
                if cached is not None:
                    del caches[arm][key]
                continue
            query = Query(row["canonical_sql"], row["parameters"])
            validate_parameter_contract(canonical, query)
            actual = adapter.adapt(query)
            require(actual.sql == row["physical_sql"], "physical SQL projection differs")
            session = IsolatedToolSession(task)
            require(session.verify(session.execute(actual)), f"SQL replay failed: {task.case_id}/{arm}")
            replays[arm] += 1
            caches[arm][key] = query.sql
            histories[arm].append({"observation": canonical, "sql": query.sql})
    require(len(counts) == 12 and set(counts.values()) == {2}, "expected 12 contexts twice each")
    audit_ledgers(summary, config, manifest)
    return {"status": "verified", "tasks": len(manifest), "distinct_snapshots_checked": len(physical_hashes),
            "prefix_records_replayed": len(prefix), "unique_prefix_contexts": len(prefix_cache),
            "final_physical_sql_replayed": dict(replays), "routes": routes,
            "successful_builder_outputs_reproduced": builder_trials,
            "counterfactual_reference_pairs_checked": len(manifest), "opposite_rule_rejected": distinct,
            "dynamic_requests_reconstructed": verified_prompts, "api_calls": model_calls, "total_tokens": tokens,
            "source_and_manifest_hashes_verified": True, "order_history_and_cache_states_reconstructed": True,
            "source_and_target_rows_reconciled": True, "per_prefix_and_bucket_ledgers_reconciled": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    directory = parser.parse_args().run_dir.resolve()
    with TemporaryDirectory() as working:
        result = audit(directory, Path(working))
    save(directory / "audit.json", result)
    print(result)


if __name__ == "__main__":
    main()
