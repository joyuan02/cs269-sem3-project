"""Replay the paired initial-versus-updated trial from its two private histories."""

import argparse
from collections import Counter
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory

from audit_mapped_pilot import audit_fallback, checked_inputs, require
from audit_transfer_stream import recreate_case, step_time, validate_clock
from engine import Query, context_key, validate_parameter_contract
from fixtures import build_tasks
from isolated_builder import execute_builder, IsolatedBuilderError
from isolated_sql import IsolatedToolSession, IsolatedSqlError
from run_builder_pilot import read
from run_dynamic_pilot import ROOT, TASKS, digest, save


STREAM = ROOT / "runs/transfer-stream-20261118"
INITIAL = ROOT / "runs/builder-dev-20261118"
UPDATED = ROOT / "runs/update-dev-20261118"
ARMS = ("initial", "updated")


def load_frozen(directory, config):
    prior = read(STREAM / "config.json")
    require(digest(STREAM / "config.json") == config["stream_config_sha256"], "source stream config changed")
    require(digest(directory / "manifest.json") == config["manifest_sha256"]
            and digest(STREAM / "manifest.json") == prior["manifest_sha256"] == config["stream_manifest_sha256"]
            and digest(STREAM / "controls.json") == prior["controls_sha256"] == config["controls_sha256"],
            "manifest or verifier control changed")
    require(all(config["sources_sha256"].get(k) == h for k, h in prior["sources_sha256"].items())
            and prior["worker_image"] == config["worker_image"], "source stream code or worker changed")
    manifest = read(directory / "manifest.json")
    prior_arms = {"mapped_builder": "updated", "mapped_cache": "initial"}
    want = [dict(item, arm_order=[prior_arms[a] for a in item["arm_order"]])
            for item in read(STREAM / "manifest.json")]
    require(manifest == want and len(manifest) == 24, "paired crossover order or stream changed")
    first, revised = (read(folder / "summary.json") for folder in (INITIAL, UPDATED))
    initial_path, updated_path = INITIAL / first["frozen_candidate"], UPDATED / revised["promoted"]["path"]
    require(digest(initial_path) == first["frozen_candidate_sha256"] == config["initial_builder_sha256"]
            and digest(updated_path) == revised["promoted"]["sha256"] == config["builder_sha256"],
            "candidate program changed")
    require(config["initial_program_seconds"] == first["construction_elapsed_seconds"]
            and config["update_seconds"] == revised["update_seconds"], "historical cost changed")
    return manifest, {arm: path.read_bytes().decode("utf-8")
                      for arm, path in zip(ARMS, (initial_path, updated_path), strict=True)}


def arm_replay(directory, row, task, canonical, adapter, state, source):
    arm, case, route = row["arm"], row["case"], row["route"]
    key = context_key(canonical)
    cached = state["cache"].get(key)
    require(row["hit"] == (cached is not None) and key == row["policy_context_key"], "cache mismatch")
    validate_clock(row)
    calls, tokens = audit_fallback(directory / arm, dict(row, arm="mapped_builder"),
                                   canonical, state["history"], task)
    fallback_dir = directory / arm / "fallback" / f"{case}__mapped_builder"
    require(fallback_dir.is_dir() == (route == "dynamic") and tokens == row["total_tokens"],
            "fallback route or token count disagrees with receipts")
    if fallback_dir.is_dir():
        require(read(fallback_dir / "observation.json") == canonical, "incorrect fallback observation")
    attempts = sum(e["operation"] == "build_query" for e in row["measurement"]["events"])
    require(attempts == int(cached is None), "unexpected number of program invocations")
    outcome = "not_called"
    if cached is not None:
        if route == "cache":
            require(cached == row["canonical_sql"] and calls == 0, "cache SQL or call count mismatch")
        else:
            require(route == "dynamic" and row["errors"], "cache fell back without a recorded failure")
            del state["cache"][key]
    else:
        try:
            candidate = execute_builder(source, canonical, timeout_seconds=20)
        except IsolatedBuilderError as error:
            if error.kind == "infrastructure":
                raise
            outcome = error.kind
            require(route == "dynamic" and "builder_" + error.kind in row["errors"], "builder error mismatch")
        else:
            outcome = candidate["kind"]
            if outcome == "decline":
                require(route == "dynamic" and "builder_declined" in row["errors"], "decline mismatch")
            elif outcome == "ok":
                direct = Query(candidate["sql"], candidate["parameters"])
                validate_parameter_contract(canonical, direct)
                if route == "builder":
                    require(row["verified"] and direct.sql == row["canonical_sql"] and calls == 0,
                            "replayed program did not produce the recorded directly verified SQL")
                else:
                    require(route == "dynamic" and row["errors"], "valid candidate fell back without a failure")
                    session = IsolatedToolSession(task)
                    try:
                        query_ok = session.verify(session.execute(adapter.adapt(direct)))
                    except (IsolatedSqlError, ValueError) as error:
                        if getattr(error, "kind", "") == "infrastructure":
                            raise
                        query_ok = False
                    require(not query_ok, "recorded candidate rejection did not reproduce")
            else:
                raise ValueError(f"unexpected program result {outcome!r}")
    if row["verified"]:
        query = Query(row["canonical_sql"], row["parameters"])
        validate_parameter_contract(canonical, query)
        physical = adapter.adapt(query)
        require(physical.sql == row["physical_sql"], "physical translation differs")
        session = IsolatedToolSession(task)
        report = session.execute(physical)
        require(session.verify(report), f"final SQL replay failed: {case}/{arm}")
        if fallback_dir.is_dir():
            records = [p for p in fallback_dir.glob("attempt-*.result.json") if read(p)["status"] == "verified"]
            require(len(records) == 1, "no unique verified model reply")
            report_path = records[0].with_name(records[0].name.replace(".result.json", ".report.json"))
            require(read(report_path) == {"columns": list(report.columns), "rows": [list(r) for r in report.rows]},
                    "saved model-produced report and physical query replay disagree")
        state["cache"][key] = query.sql
        state["history"].append({"observation": canonical, "sql": query.sql})
    else:
        require(row["canonical_sql"] is None and row["physical_sql"] is None and route == "dynamic",
                "unverified episode recorded a witness")
    return outcome


def check_ledgers(summary, config, manifest):
    cumulative = {"initial": 0.0, "updated": config["update_seconds"]}
    newly_covered = []
    require(len(summary["pairs"]) == len(summary["cumulative"]) == len(manifest), "missing paired ledger")
    for n, (pair, point, item) in enumerate(zip(summary["pairs"], summary["cumulative"], manifest, strict=True)):
        rows = {r["arm"]: r for r in summary["rows"][2*n:2*n+2]}
        first, last = (rows[a] for a in ARMS)
        additional = (not first["hit"] and not last["hit"] and first["route"] == "dynamic"
                      and last["route"] == "builder" and first["verified"] and last["verified"])
        if additional:
            newly_covered.append(item["case"])
        require(all(pair[k] == item[k] for k in ("index", "case", "family", "layout", "rule", "bucket"))
                and pair["calls_saved"] == first["api_calls"] - last["api_calls"]
                and isclose(pair["seconds_saved"], step_time(first)-step_time(last), abs_tol=1e-8)
                and pair["additional_direct_coverage"] == additional, "incorrect paired attribution")
        require(point["index"] == item["index"] and point["case"] == item["case"], "cumulative order differs")
        for arm, row in rows.items():
            cumulative[arm] += step_time(row)
            require(all(pair[f"{arm}_{field}"] == row[field] for field in ("route", "api_calls", "verified"))
                    and isclose(point[arm], cumulative[arm]), "pair or cumulative ledger differs")
        require(isclose(point["updated_minus_initial_seconds"], cumulative["updated"]-cumulative["initial"],
                        abs_tol=1e-8), "cumulative difference mismatch")
    for arm in ARMS:
        rows = [r for r in summary["rows"] if r["arm"] == arm]
        total = summary["totals"][arm]
        groups = [(rows, total)] + [([r for r in rows if r["bucket"] == b], g[arm])
                                    for b, g in summary["by_bucket"].items()]
        require(set(summary["by_bucket"]) == {r["bucket"] for r in rows}, "bucket missing")
        for group, saved in groups:
            require(saved["tasks"] == len(group) and saved["verified"] == sum(r["verified"] for r in group)
                    and saved["api_calls"] == sum(r["api_calls"] for r in group)
                    and isclose(saved["evaluation_seconds"], sum(step_time(r) for r in group)), "aggregate differs")
        require(total["total_tokens"] == sum(r["total_tokens"] for r in rows)
                and total["incremental_update_seconds"] == (config["update_seconds"] if arm == "updated" else 0)
                and isclose(total["decision_seconds"], cumulative[arm])
                and isclose(total["total_seconds"], cumulative[arm] + config["initial_program_seconds"]),
                "incorrect accounting for the common initial build and update")
    return newly_covered


def audit(directory, working):
    config, summary = (read(directory / name) for name in ("config.json", "summary.json"))
    manifest, programs = load_frozen(directory, config)
    require(summary["status"] == "completed", "incomplete run")
    order = [(i["case"], a) for i in manifest for a in i["arm_order"]]
    require(order == [(r["case"], r["arm"]) for r in summary["rows"]], "rows missing or out of order")
    templates = {t.case_id: t for t in build_tasks(working / "prefix")}
    prefix = checked_inputs(directory, templates)
    for name, example in zip(TASKS, prefix[:len(TASKS)], strict=True):
        session = IsolatedToolSession(templates[name])
        query = Query(example["sql"], example["observation"]["request"]["parameters"])
        require(session.verify(session.execute(query)), "initial prefix witness failed")
    cache = {context_key(r["observation"]): r["sql"] for r in prefix}
    require(len(prefix) == 8 and len(cache) == 6, "unexpected starting coverage")
    states = {arm: {"cache": dict(cache), "history": list(prefix), "maps": set()} for arm in ARMS}
    kinds = {arm: Counter() for arm in ARMS}
    routes = {arm: Counter() for arm in ARMS}
    witnesses = Counter()
    controls = read(STREAM / "controls.json")
    for index, (item, control) in enumerate(zip(manifest, controls, strict=True)):
        task, canonical, physical, mapping, adapter, distinct = recreate_case(STREAM, working, item)
        oracle_input = STREAM / "verifier_inputs" / (item["case"] + ".json")
        expected = {"documentation": physical["documentation"], "request": physical["request"],
                    "expected_rows": [list(r) for r in task.expected_rows], "output_columns": physical["output_columns"]}
        require(read(oracle_input) == expected and digest(oracle_input) == control["verifier_input_sha256"]
                and digest(task.db_path) == control["snapshot_sha256"] and control["case"] == task.case_id
                and distinct == control["opposite_rule_rejected"], "physical data or oracle mismatch")
        for row in summary["rows"][2*index:2*index+2]:
            arm = row["arm"]
            state = states[arm]
            map_key = (item["family"], item["layout"], item["rename"])
            require(all(row[k] == item[k] for k in ("index", "case", "family", "layout", "rule", "rename",
                                                     "bucket", "occurrence"))
                    and row["mapping"] == mapping and row["snapshot_sha256"] == control["snapshot_sha256"]
                    and row["parameters"] == canonical["request"]["parameters"] and not row["fatal"]
                    and row["map_hit"] == (map_key in state["maps"]), "row or mapping mismatch")
            state["maps"].add(map_key)
            kind = arm_replay(directory, row, task, canonical, adapter, state, programs[arm])
            kinds[arm][kind] += 1
            routes[arm][row["route"]] += 1
            witnesses[arm] += row["verified"]
    additional = check_ledgers(summary, config, manifest)
    return {"status": "verified", "cases": len(manifest), "historical_prefix_replayed": len(prefix),
            "physical_sql_witnesses": witnesses, "builder_results_on_replay": kinds, "observed_routes": routes,
            "additional_direct_coverage_cases": additional,
            "receipt_model_calls": {arm: summary["totals"][arm]["api_calls"] for arm in ARMS},
            "original_stream_databases_and_oracles_reconciled": True, "both_private_histories_reconciled": True,
            "program_sources_and_prompts_reconciled": True, "paired_cumulative_ledgers_reconciled": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    directory = parser.parse_args().run_dir.resolve()
    with TemporaryDirectory() as working:
        result = audit(directory, Path(working))
    save(directory / "audit.json", result)
    print(result)


if __name__ == "__main__":
    main()
