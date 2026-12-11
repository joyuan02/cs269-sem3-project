"""Compare physical caching, normalized caching and normalized caching with a frozen builder."""

import argparse
from dataclasses import replace
import json
from pathlib import Path
import random
import time

from dynamic_sql import parse_api_key
from engine import BudgetExceeded, Query, context_key
from fixtures import build_tasks
from infer_schema_map import infer_mapping
from isolated_builder import IsolatedBuilderError, execute_builder
from isolated_sql import IsolatedSqlError, IsolatedToolSession, preflight_image
from mapped_schema import validate_mapping
from rename_fixtures import make_rename_cases
from run_builder_pilot import checked_history, frozen_sources, read, require_same_sources
from run_dynamic_pilot import MODEL, EFFORT, TASK_BUDGET, ROOT, digest, run_task, save
from run_rename_pilot import frozen_builder
from run_update_pilot import ENROLL, INITIAL_RUN, make_cache, select_history


PRIOR = ROOT / "runs" / "update-dev-20261118"
ARMS = ("native_cache", "mapped_cache", "mapped_builder")
PAIR_ORDER = (("revenue", "table_only"), ("inventory", "column_only"),
              ("revenue", "column_only"), ("inventory", "table_only"))


def get_prefix(originals):
    prefix = checked_history(originals)
    new = read(PRIOR / "new_verified_history.json")
    results = read(PRIOR / "summary.json")["enrollment"]
    counterparts = {}
    for name, record, result in zip(ENROLL, new, results, strict=True):
        task = originals[name]
        passed = [a for a in result["attempts"] if a["status"] == "verified"]
        if (result["task_id"] != name or not result["witness_found"]
                or result["snapshot_sha256"] != digest(task.db_path) or len(passed) != 1
                or passed[0]["query"]["sql"] != record["sql"]
                or IsolatedToolSession(task).inspect() != record["observation"]):
            raise ValueError("enrollment does not match its verified archive")
        if name.endswith("_new_schema"):
            counterparts[task.family] = record["observation"]
    return prefix + new, counterparts


def normalize(source, current):
    return dict(current, schema=source["schema"], documentation=source["documentation"])


def setup(output):
    originals = {t.case_id: t for t in build_tasks(output / "fixtures")}
    prefix, sources = get_prefix(originals)
    cases, checks = {}, []
    prior_cache = make_cache(prefix)
    for kind, changed, reference in make_rename_cases(output / "renamed", originals):
        family = changed.family
        original = originals[f"{family}_new_schema_fresh"]
        if original.oracle_records != changed.oracle_records or original.expected_rows == changed.expected_rows:
            raise ValueError("expected a same-data contrast with different reports")
        base = replace(changed, contract_variant="base", request=original.request,
                       expected_rows=original.expected_rows)
        for rule, task in (("base", base), ("changed", changed)):
            case = replace(task, case_id=f"{family}_{kind}_{rule}")
            cases[case.case_id] = case
        old_obs = sources[family]
        session = IsolatedToolSession(changed)
        physical = session.inspect()
        raw = infer_mapping(old_obs, physical)
        if raw is None:
            raise RuntimeError("preflight could not reconstruct the paired rename from public input")
        adapter = validate_mapping(old_obs, physical, raw)
        base_session = IsolatedToolSession(base)
        native_base = base_session.inspect()
        logical_base = normalize(old_obs, native_base)
        previous = prior_cache.lookup(logical_base)
        if (previous is None or prior_cache.lookup(normalize(old_obs, physical)) is not None
                or prior_cache.lookup(native_base) is not None or prior_cache.lookup(physical) is not None):
            raise ValueError("unexpected cache state at the registered eight-record prefix")
        adapted = adapter.adapt(previous)
        old_pass = base_session.verify(base_session.execute(adapted))
        stale_reject = not session.verify(session.execute(adapted))
        new_pass = session.verify(session.execute(reference))
        if not (old_pass and stale_reject and new_pass):
            raise ValueError("matched positive/negative controls failed")
        checks.append({"family": family, "rename_kind": kind, "base_verified": old_pass,
                       "stale_rejected_on_changed": stale_reject, "changed_reference_verified": new_pass})
    return prefix, sources, cases, checks


class QuerySession(IsolatedToolSession):
    """Keep one physical task clock; verified SQL may be generated in canonical coordinates."""

    adapter = None
    last_physical = None

    def execute(self, query):
        self.last_physical = None
        try:
            physical = self.adapter.adapt(query) if self.adapter else query
        except ValueError as exc:
            raise IsolatedSqlError("query", "query cannot be projected onto the physical schema") from exc
        self.last_physical = physical
        return super().execute(physical)


def lookup_adapter(state, source, current, session):
    # Reuse structural work across rules only if both public schema/doc pairs match exactly.
    key = json.dumps([(obs["schema"], obs["documentation"]) for obs in (source, current)],
                     ensure_ascii=False, sort_keys=True)
    cache = state["mappings"]
    hit = key in cache
    if not hit:
        def construct():
            mapping = infer_mapping(source, current)
            if mapping is not None:
                try:
                    return mapping, validate_mapping(source, current, mapping)
                except ValueError:
                    pass
            return None, None
        cache[key] = session._measure("infer_and_check_mapping", construct)
    mapping, adapter = cache[key]
    return mapping, adapter, hit


def episode(task, arm, state, source, builder, key, output):
    fingerprint = digest(task.db_path)
    session = QuerySession(task, budget_seconds=TASK_BUDGET)
    current = session.inspect()
    observation = current
    mapping = map_hit = None
    if arm != "native_cache":
        mapping, session.adapter, map_hit = lookup_adapter(state, source, current, session)
        if session.adapter is not None:
            observation = normalize(source, current)
    query = state["cache"].lookup(observation)
    hit = query is not None
    route = "cache"
    errors = []
    if not hit and arm == "mapped_builder" and session.adapter is not None:
        try:
            result = session._measure("build_query", lambda: execute_builder(
                builder, observation, timeout_seconds=min(20.0, session._remaining())))
            if result["kind"] == "ok":
                query = Query(result["sql"], result["parameters"])
                route = "builder"
            else:
                errors.append("builder_declined")
        except IsolatedBuilderError as error:
            if error.kind == "infrastructure":
                raise
            errors.append("builder_" + error.kind)
        except BudgetExceeded:
            errors.append("builder_deadline")
    verified = False
    if query is not None:
        try:
            verified = session.verify(session.execute(query))
            if not verified:
                errors.append("verification_failed")
        except IsolatedSqlError as error:
            if error.kind == "infrastructure":
                raise
            errors.append("sql_" + error.kind)
        except BudgetExceeded:
            errors.append("query_deadline")
        if not verified and hit:
            state["cache"].forget(observation)
    attempts = []
    fatal = False
    if not verified:
        route = "dynamic"
        directory = output / "fallback" / f"{task.case_id}__{arm}"
        dynamic, record, fatal = run_task(task, directory, key, select_history(task, state["history"]),
                                          session=session, observation=observation)
        attempts = dynamic["attempts"]
        verified = record is not None
        query = Query(record["sql"], observation["request"]["parameters"]) if verified else None
    measurement = session.summary()
    start = time.perf_counter()
    if verified:
        state["cache"].remember_verified(observation, query)
        state["history"].append({"observation": observation, "sql": query.sql})
    cache_seconds = time.perf_counter() - start
    if digest(task.db_path) != fingerprint:
        raise RuntimeError("physical snapshot changed during evaluation")
    return {"case": task.case_id, "family": task.family, "rule": task.contract_variant,
            "rename_kind": task.schema_variant.removeprefix("v2_"), "arm": arm, "route": route,
            "verified": verified, "hit": hit, "map_hit": map_hit, "mapping": mapping,
            "policy_context_key": context_key(observation), "errors": errors,
            "canonical_sql": query.sql if verified else None,
            "physical_sql": session.last_physical.sql if verified else None,
            "parameters": current["request"]["parameters"], "snapshot_sha256": fingerprint,
            "api_calls": sum(a.get("transport", {}).get("api_request_attempts", 0) for a in attempts),
            "total_tokens": sum((a.get("usage") or {}).get("total_tokens", 0) for a in attempts),
            "measurement": measurement, "cache_maintenance_seconds": cache_seconds,
            "fatal": fatal}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    output = args.run_dir.resolve()
    if not output.is_relative_to(ROOT / "runs"):
        parser.error("use a fresh directory under runs")
    output.mkdir(parents=True, exist_ok=False)
    files, hashes = frozen_sources(output)
    initial_cost = read(INITIAL_RUN / "summary.json")["construction_elapsed_seconds"]
    prior = read(PRIOR / "summary.json")
    promoted = prior["promoted"]
    builder = frozen_builder(PRIOR, promoted["path"], promoted["sha256"])
    rng = random.Random(26906)
    order = {f"{family}_{kind}_{rule}": rng.sample(ARMS, len(ARMS))
             for family, kind in PAIR_ORDER for rule in ("base", "changed")}
    config = {"mode": "execute" if args.execute else "preflight", "scope": "rename_development_replay",
              "order": order, "model": MODEL, "effort": EFFORT, "worker_image": preflight_image(),
              "known_counterpart": "paired original v2 public schema and documentation from prefix",
              "mapping_scope": "order-preserving rename with matching public documentation",
              "seed_history_sha256": digest(ROOT / "runs/dynamic-dev-20261118/verified_history.json"),
              "enrollment_sha256": digest(PRIOR / "new_verified_history.json"),
              "sources_sha256": hashes, "builder_sha256": promoted["sha256"],
              "initial_program_seconds": initial_cost, "update_seconds": prior["update_seconds"],
              "task_budget_seconds": TASK_BUDGET, "max_sql_requests_per_episode": 2}
    save(output / "config.json", config)
    prefix, sources, cases, checks = setup(output)
    save(output / "controls.json", checks)
    require_same_sources(files, hashes)
    if not args.execute:
        print(json.dumps({"status": "preflight_passed", "matched_pairs": len(checks), "model_calls": 0}))
        return
    key = parse_api_key((ROOT.parent / "skill-reuse/.env.local").read_text(encoding="utf-8-sig"))
    (output / "fallback").mkdir()
    state = {arm: {"cache": make_cache(prefix), "mappings": {}, "history": list(prefix)} for arm in ARMS}
    summary = {"status": "running", "rows": [], "totals": {}}
    save(output / "summary.json", summary)
    for name, arms in order.items():
        task = cases[name]
        for arm in arms:
            require_same_sources(files, hashes)
            row = episode(task, arm, state[arm], sources[task.family], builder, key, output)
            summary["rows"].append(row)
            save(output / "summary.json", summary)
            if row["fatal"]:
                raise RuntimeError("provider or worker unavailable; partial records saved")
        print(json.dumps({"completed": name}), flush=True)
    require_same_sources(files, hashes)
    for arm in ARMS:
        rows = [row for row in summary["rows"] if row["arm"] == arm]
        eval_time = sum(r["measurement"]["capped_solve_seconds"] + r["cache_maintenance_seconds"] for r in rows)
        construction = initial_cost + prior["update_seconds"] if arm == "mapped_builder" else 0
        summary["totals"][arm] = {"verified": sum(row["verified"] for row in rows), "tasks": len(rows),
                                  "api_calls": sum(r["api_calls"] for r in rows),
                                  "total_tokens": sum(r["total_tokens"] for r in rows),
                                  "evaluation_seconds": eval_time, "program_construction_seconds": construction,
                                  "total_seconds": eval_time + construction}
    summary["status"] = "completed"
    save(output / "summary.json", summary)
    print(json.dumps(summary["totals"]), flush=True)


if __name__ == "__main__":
    main()
