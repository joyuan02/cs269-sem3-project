"""Develop one builder update and compare three policies on six controlled cases."""

import argparse
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import random
import sys
import time

from dynamic_sql import invoke, parse_api_key
from engine import BudgetExceeded, ExactCodeCache, Query, context_key
from fixtures import build_tasks, inventory_oracle, revenue_oracle
from isolated_builder import IsolatedBuilderError, execute_builder
from isolated_sql import IsolatedSqlError, IsolatedToolSession, preflight_image
from reference_queries import build_reference
from run_builder_pilot import REPAIR_CODES, checked_history, evaluate, frozen_sources, read, require_same_sources
from run_dynamic_pilot import EFFORT, MAX_TOKENS, MODEL, REQUEST_LIMIT, ROOT, TASK_BUDGET, TASKS, digest, run_task, save
from synthesize_update import build_request, parse_source


INITIAL_RUN = ROOT / "runs" / "builder-dev-20261118"
FAMILIES = ("revenue", "inventory")
ENROLL = tuple(f"{family}_{suffix}" for suffix in ("new_schema", "new_representation") for family in FAMILIES)
PROTECTED = tuple(f"{family}_new_contract" for family in FAMILIES)
TEST = tuple(f"{family}_{suffix}" for suffix in ("new_schema_fresh", "schema_and_contract",
                                                 "representation_and_contract") for family in FAMILIES)
ARMS = ("cache", "frozen", "updated")


def make_cache(history):
    cache = ExactCodeCache()
    for item in history:
        obs = item["observation"]
        cache.remember_verified(obs, Query(item["sql"], obs["request"]["parameters"]))
    return cache


def select_history(task, records):
    # Most recent record per exact context, up to four, shared across arms.
    selected = {}
    for item in reversed(records):
        obs = item["observation"]
        if obs["request"]["report_kind"] == task.request["report_kind"]:
            selected.setdefault(context_key(obs), item)
    return list(selected.values())[:4]


def add_combinations(tasks):
    for family, oracle in (("revenue", revenue_oracle), ("inventory", inventory_oracle)):
        original = tasks[f"{family}_new_representation"]
        changed = tasks[f"{family}_new_contract"]
        request = deepcopy(original.request)
        request["rules"] = deepcopy(changed.request["rules"])
        name = f"{family}_representation_and_contract"
        tasks[name] = replace(original, case_id=name, contract_variant="changed", request=request,
                              expected_rows=oracle(original.oracle_records, request))


def calibration(tasks):
    """Validate each rule contrast on the exact same snapshot before model calls."""
    verified = []
    for family in FAMILIES:
        for old, new in (("new_schema_fresh", "schema_and_contract"),
                         ("new_representation", "representation_and_contract")):
            base, changed = (tasks[f"{family}_{name}"] for name in (old, new))
            snapshot = digest(base.db_path)
            if snapshot != digest(changed.db_path) or base.expected_rows == changed.expected_rows:
                raise ValueError("expected identical snapshots and different oracle reports")
            base_session, new_session = IsolatedToolSession(base), IsolatedToolSession(changed)
            base_sql = build_reference(base_session.inspect())
            new_sql = build_reference(new_session.inspect())
            if (not base_session.verify(base_session.execute(base_sql))
                    or new_session.verify(new_session.execute(base_sql))
                    or not new_session.verify(new_session.execute(new_sql))):
                raise ValueError("rule contrast failed reference checking")
            verified.append({"base": base.case_id, "changed": changed.case_id, "snapshot": snapshot})
    return verified


def enroll(tasks, target, key, history, progress):
    new_records = []
    directory = target / "enrollment"
    directory.mkdir()
    for task_id in ENROLL:
        task = tasks[task_id]
        result, record, fatal = run_task(task, directory / task_id, key,
                                          select_history(task, history + new_records))
        if record is not None:
            new_records.append(record)
        progress["enrollment"].append(result)
        save(target / "new_verified_history.json", new_records)
        save(target / "summary.json", progress)
        print(json.dumps({"stage": "enrollment", "task": task_id, "verified": record is not None}), flush=True)
        if fatal:
            raise RuntimeError("enrollment infrastructure or API failure")
    return new_records


def revise(tasks, target, key, initial, new, old_source, progress, immutable):
    update_start = time.perf_counter()
    cache = make_cache(initial + new)
    indexed_bank = TASKS + ENROLL
    bank = indexed_bank + PROTECTED
    incumbent = {name: evaluate(tasks[name], old_source, cache) for name in bank}
    if any(row["status"] not in {"verified", "declined"} for row in incumbent.values()):
        raise RuntimeError("incumbent regression produced an unexpected outcome")
    save(target / "incumbent_regression.json", incumbent)
    body = build_request(initial, new, old_source, model=MODEL, effort=EFFORT, max_tokens=MAX_TOKENS)
    selected = None
    for number in (1, 2):
        immutable()
        save(target / f"update-request-{number}.json", body)
        response = invoke(body, key, REQUEST_LIMIT)
        call = {"status": response.status, "transport": response.transport,
                "metadata": response.metadata, "usage": response.usage}
        progress["synthesis"].append(call)
        (target / f"update-response-{number}.txt").write_text(response.text, encoding="utf-8")
        save(target / "summary.json", progress)
        if response.status != "completed":
            break
        try:
            source = parse_source(response.text)
        except ValueError as error:
            call["parse_error"] = str(error)
            body = build_request(initial, new, old_source, model=MODEL, effort=EFFORT, max_tokens=MAX_TOKENS,
                                 regression_failures=[(None, "invalid_output")])
            continue
        path = target / f"update-candidate-{number}.py"
        path.write_bytes(source.encode("utf-8"))
        results = {name: evaluate(tasks[name], source, cache) for name in bank}
        save(target / f"update-regression-{number}.json", results)
        if any(row["status"] == "infrastructure" for row in results.values()):
            raise RuntimeError("update regression infrastructure error")
        failures = [name for name in bank if results[name]["status"] not in {"verified", "declined"}
                    or (incumbent[name]["status"] == "verified" and results[name]["status"] != "verified")]
        gains = [name for name in ENROLL if incumbent[name]["status"] == "declined"
                 and results[name]["status"] == "verified"]
        call.update(candidate_sha256=digest(path), failed_gates=failures, expanded_contexts=gains)
        if not failures and gains:
            progress["promoted"] = {"path": path.name, "sha256": digest(path), "expanded_contexts": gains}
            selected = source
            break
        # A revision can refer only to cases present in the synthesis context.
        if number == 2 or not failures or any(name not in indexed_bank for name in failures):
            break
        feedback = [(indexed_bank.index(name), REPAIR_CODES[results[name]["status"]]) for name in failures]
        body = build_request(initial, new, old_source, model=MODEL, effort=EFFORT, max_tokens=MAX_TOKENS,
                             previous_source=source, regression_failures=feedback)
    progress["update_seconds"] = time.perf_counter() - update_start
    save(target / "summary.json", progress)
    return selected


def run_policy(task, directory, key, history, cache, builder):
    snapshot = digest(task.db_path)
    session = IsolatedToolSession(task, budget_seconds=TASK_BUDGET)
    observation = session.inspect()
    query = cache.lookup(observation)
    row = {"task": task.case_id, "snapshot_sha256": snapshot, "cache_hit": query is not None}
    route = "cache" if query is not None else "dynamic"
    if query is None and builder is not None:
        try:
            result = session._measure("build_query", lambda: execute_builder(
                builder, observation, timeout_seconds=min(20, session._remaining())))
            row["builder"] = result
            if result["kind"] == "ok":
                route = "builder"
                query = Query(result["sql"], result["parameters"])
        except IsolatedBuilderError as error:
            if error.kind == "infrastructure":
                raise
            row["builder_error"] = error.kind
        except BudgetExceeded:
            row["builder_error"] = "task_deadline_exceeded"
    verified = None
    if query is not None:
        try:
            if session.verify(session.execute(query)):
                verified = {"observation": observation, "sql": query.sql}
        except IsolatedSqlError as error:
            if error.kind == "infrastructure":
                raise
            row["query_error"] = error.kind
        except BudgetExceeded:
            row["query_error"] = "task_deadline_exceeded"
        if verified is None and route == "cache":
            cache.forget(observation)
    if verified is None:
        dynamic, verified, fatal = run_task(task, directory, key, history, session=session, observation=observation)
        row["fallback_attempts"] = dynamic["attempts"]
        if fatal:
            raise RuntimeError("policy fallback infrastructure or API failure")
        route = "dynamic"
    measurement = session.summary()
    maintenance = time.perf_counter()
    if verified is not None:
        cache.remember_verified(verified["observation"], Query(verified["sql"], observation["request"]["parameters"]))
    row.update(route=route, verified=verified is not None, measurement=measurement,
               cache_maintenance_seconds=time.perf_counter() - maintenance,
               sql=verified["sql"] if verified else None)
    if digest(task.db_path) != snapshot:
        raise RuntimeError("database snapshot changed during policy comparison")
    return row


def totals(rows, initial_seconds, update_seconds):
    result = {}
    for arm in ARMS:
        selected = [row for row in rows if row["arm"] == arm]
        cost = (0 if arm == "cache" else initial_seconds) + (update_seconds if arm == "updated" else 0)
        task_seconds = sum(row["measurement"]["capped_solve_seconds"] + row["cache_maintenance_seconds"] for row in selected)
        result[arm] = {"tasks": len(selected), "verified": sum(row["verified"] for row in selected),
                       "api_calls": sum(a["transport"]["api_request_attempts"] for row in selected
                                        for a in row.get("fallback_attempts", []) if "transport" in a),
                       "evaluation_seconds": task_seconds,
                       "actual_episode_seconds": sum(row["measurement"]["elapsed_seconds"] + row["cache_maintenance_seconds"]
                                                     for row in selected),
                       "program_construction_seconds": cost,
                       "total_seconds": task_seconds + cost}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    target = args.run_dir.resolve()
    if not target.is_relative_to(ROOT / "runs"):
        parser.error("Use a new directory under this project's runs directory")
    target.mkdir(parents=True, exist_ok=False)
    files, fingerprints = frozen_sources(target)
    def immutable():
        require_same_sources(files, fingerprints)
    tasks = {task.case_id: task for task in build_tasks(target / "fixtures")}
    add_combinations(tasks)
    initial = checked_history(tasks)
    previous = read(INITIAL_RUN / "summary.json")
    previous_path = INITIAL_RUN / previous["frozen_candidate"]
    if digest(previous_path) != previous["frozen_candidate_sha256"]:
        raise ValueError("frozen incumbent changed")
    old_source = previous_path.read_bytes().decode("utf-8")
    (target / "incumbent.py").write_bytes(old_source.encode("utf-8"))
    order = {}
    rng = random.Random(269)
    for name in TEST:
        order[name] = rng.sample(ARMS, k=len(ARMS))
    config = {"enrollment": ENROLL, "tested_after_freeze": TEST, "preservation_checks": PROTECTED,
              "sources_sha256": fingerprints, "arm_order": order, "incumbent_sha256": digest(previous_path),
              "model": MODEL, "effort": EFFORT, "task_budget_seconds": TASK_BUDGET,
              "initial_program_seconds_from_step_3": previous["construction_elapsed_seconds"],
              "mode": "execute" if args.execute else "offline_preflight"}
    config["worker_image"] = preflight_image()
    save(target / "config.json", config)
    save(target / "calibration.json", calibration(tasks))
    if not args.execute:
        print(json.dumps({"status": "calibrated", "matched_rule_pairs": 4, "api_calls": 0}))
        return 0
    immutable()
    key = parse_api_key((ROOT.parent / "skill-reuse" / ".env.local").read_text(encoding="utf-8-sig"))
    progress = {"status": "enrolling", "enrollment": [], "synthesis": [], "comparison": []}
    new = enroll(tasks, target, key, initial, progress)
    if len(new) != len(ENROLL):
        progress["status"] = "incomplete_enrollment"
        save(target / "summary.json", progress)
        return 1
    progress["status"] = "updating"
    updated = revise(tasks, target, key, initial, new, old_source, progress, immutable)
    if updated is None:
        progress["status"] = "update_not_promoted"
        save(target / "summary.json", progress)
        return 0
    progress["status"] = "comparing"
    history = initial + new
    caches = {arm: make_cache(history) for arm in ARMS}
    builders = dict(zip(ARMS, (None, old_source, updated), strict=True))
    for name in TEST:
        for arm in order[name]:
            immutable()
            row = run_policy(tasks[name], target / f"{name}__{arm}", key,
                             select_history(tasks[name], history), caches[arm], builders[arm])
            row["arm"] = arm
            progress["comparison"].append(row)
            save(target / "summary.json", progress)
        print(json.dumps({"stage": "comparison", "task": name}), flush=True)
    immutable()
    progress["totals"] = totals(progress["comparison"], previous["construction_elapsed_seconds"], progress["update_seconds"])
    progress["status"] = "completed"
    save(target / "summary.json", progress)
    print(json.dumps(progress["totals"]), flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"Update pilot interrupted: {type(error).__name__}. See saved records.", file=sys.stderr)
        sys.exit(2)
