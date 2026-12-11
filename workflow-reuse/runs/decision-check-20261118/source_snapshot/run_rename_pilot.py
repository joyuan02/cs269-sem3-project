"""Probe frozen query builders on identifier changes with fixed semantics."""

import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys

from dynamic_sql import build_request, parse_api_key
from engine import context_key
from fixtures import build_tasks
from isolated_sql import IsolatedToolSession, preflight_image
from reference_queries import build_reference
from rename_fixtures import make_rename_cases
from run_builder_pilot import checked_history, evaluate, frozen_sources, read, require_same_sources
from run_dynamic_pilot import EFFORT, MAX_TOKENS, MODEL, ROOT, digest, run_task, save
from run_update_pilot import INITIAL_RUN, make_cache, select_history


PRIOR = ROOT / "runs" / "update-dev-20261118"
FAMILIES = ("revenue", "inventory")


def frozen_builder(directory, name, expected):
    path = directory / name
    if digest(path) != expected:
        raise ValueError("frozen candidate fingerprint does not match")
    return path.read_bytes().decode("utf-8")


def checked_prefix(originals):
    """Use verified history and the prior cache arm's exact B1 queries."""
    history = checked_history(originals) + read(PRIOR / "new_verified_history.json")
    prior = read(PRIOR / "summary.json")
    for family in FAMILIES:
        name = f"{family}_schema_and_contract"
        previous = [row for row in prior["comparison"] if row["task"] == name and row["arm"] == "cache"]
        task = originals[name]
        if len(previous) != 1 or not previous[0]["verified"] or digest(task.db_path) != previous[0]["snapshot_sha256"]:
            raise ValueError("original B1 task does not match the prior result")
        observation = IsolatedToolSession(task).inspect()
        history.append({"observation": observation, "sql": previous[0]["sql"]})
    return history


def describe_schema(observation):
    return {table["name"]: [column["name"] for column in table["columns"]]
            for table in observation["schema"]}


def check_pair(kind, baseline, task, observation, baseline_observation):
    if (task.request != baseline.request or task.expected_columns != baseline.expected_columns
            or task.expected_rows != baseline.expected_rows or task.oracle_records != baseline.oracle_records):
        raise ValueError("paired cases must preserve public contract and logical oracle data")
    original_schema, new_schema = map(describe_schema, (baseline_observation, observation))
    if kind == "table_only":
        if (set(original_schema) & set(new_schema)
                or sorted(original_schema.values()) != sorted(new_schema.values())):
            raise ValueError("table-only contrast must change the tables and preserve their columns")
    elif kind == "column_only":
        if (set(original_schema) != set(new_schema)
                or not all(len(original_schema[t]) == len(new_schema[t])
                           and not (set(original_schema[t]) & set(new_schema[t])) for t in original_schema)):
            raise ValueError("column-only contrast must preserve tables and rename columns")
    elif kind == "documentation_only":
        if observation["schema"] != baseline_observation["schema"] or digest(task.db_path) != digest(baseline.db_path):
            raise ValueError("documentation control must preserve physical schema and data")
    elif kind != "original":
        raise ValueError("unknown contrast")
    if (context_key(observation) == context_key(baseline_observation)) != (kind == "original"):
        raise ValueError("unexpected exact-cache identity")
    schema_only = dict(baseline_observation, schema=observation["schema"])
    schema_changes_key = context_key(schema_only) != context_key(baseline_observation)
    if schema_changes_key != (kind in {"table_only", "column_only"}):
        raise ValueError("schema-only counterfactual key did not behave as expected")
    return schema_changes_key


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--execute", action="store_true", help="run dynamic generation after local controls")
    args = parser.parse_args()
    output = args.run_dir.resolve()
    if not output.is_relative_to(ROOT / "runs"):
        parser.error("use a fresh path under runs")
    output.mkdir(parents=True, exist_ok=False)
    files, fingerprints = frozen_sources(output)
    originals = {task.case_id: task for task in build_tasks(output / "fixtures")}
    cases = make_rename_cases(output / "renamed", originals)
    base = {family: originals[f"{family}_schema_and_contract"] for family in FAMILIES}
    for family, task in base.items():
        query = build_reference(IsolatedToolSession(task).inspect())
        cases.append(("original", task, query))
        note = replace(task, case_id=f"{family}_documentation_only",
                       documentation=task.documentation + "\nThis report uses the database snapshot supplied for the request.\n")
        cases.append(("documentation_only", note, query))

    frozen_run = read(INITIAL_RUN / "summary.json")
    updated = read(PRIOR / "summary.json")["promoted"]
    sources = {
        "frozen": frozen_builder(INITIAL_RUN, frozen_run["frozen_candidate"], frozen_run["frozen_candidate_sha256"]),
        "updated": frozen_builder(PRIOR, updated["path"], updated["sha256"]),
    }
    history = checked_prefix(originals)
    cache = make_cache(history)
    config = {"scope": "development_diagnostic", "worker_image": preflight_image(),
              "model": MODEL, "effort": EFFORT, "sources_sha256": fingerprints,
              "frozen_sha256": frozen_run["frozen_candidate_sha256"], "updated_sha256": updated["sha256"],
              "cases": [{"kind": kind, "task": task.case_id} for kind, task, _ in cases]}
    save(output / "config.json", config)
    summary = {"status": "local_controls", "cases": [], "api_calls": 0}
    for kind, task, reference in cases:
        require_same_sources(files, fingerprints)
        fingerprint = digest(task.db_path)
        session = IsolatedToolSession(task)
        observation = session.inspect()
        baseline = base[task.family]
        baseline_observation = IsolatedToolSession(baseline).inspect()
        schema_changes_key = check_pair(kind, baseline, task, observation, baseline_observation)
        if not session.verify(session.execute(reference)):
            raise ValueError("trusted calibration query failed under the independent oracle")
        cached = cache.lookup(observation)
        cache_verified = None
        if cached is not None:
            cache_verified = session.verify(session.execute(cached))
        if (cached is not None) != (kind == "original") or cache_verified is False:
            raise ValueError("cached original control did not behave as expected")
        row = {"task": task.case_id, "condition": kind, "snapshot_sha256": fingerprint,
               "reference_verified": True, "observation": observation,
               "schema_alone_changes_cache_key": schema_changes_key,
               "cache_hit": cached is not None, "cache_verified": cache_verified,
               "builders": {arm: evaluate(task, source, cache) for arm, source in sources.items()}}
        if any(item["status"] == "infrastructure" for item in row["builders"].values()):
            raise RuntimeError("isolated worker failed")
        if kind == "original" and row["builders"]["updated"]["status"] != "verified":
            raise RuntimeError("updated program did not reproduce the unrenamed control")
        if digest(task.db_path) != fingerprint:
            raise RuntimeError("database snapshot changed")
        summary["cases"].append(row)
        save(output / "summary.json", summary)

    dynamic_cases = {task.case_id: task for kind, task, _ in cases if kind in {"table_only", "column_only"}}
    for name, task in dynamic_cases.items():
        body = build_request(IsolatedToolSession(task).inspect(), model=MODEL, effort=EFFORT,
                             max_tokens=MAX_TOKENS, history=select_history(task, history))
        save(output / f"{name}.initial-request.json", body)
    if args.execute:
        key = parse_api_key((ROOT.parent / "skill-reuse" / ".env.local").read_text(encoding="utf-8-sig"))
        for row in summary["cases"]:
            name = row["task"]
            if name not in dynamic_cases:
                continue
            require_same_sources(files, fingerprints)
            task = dynamic_cases[name]
            directory = output / name
            actual, _, fatal = run_task(task, directory, key, select_history(task, history))
            if read(directory / "attempt-1.request.json") != read(output / f"{name}.initial-request.json"):
                raise RuntimeError("dynamic request did not match the audited preview")
            row["dynamic"] = actual
            summary["api_calls"] += sum(a.get("transport", {}).get("api_request_attempts", 0) for a in actual["attempts"])
            save(output / "summary.json", summary)
            print(json.dumps({"task": name, "dynamic_verified": actual["witness_found"]}), flush=True)
            if fatal:
                summary["status"] = "stopped_on_api_or_infrastructure_failure"
                save(output / "summary.json", summary)
                return 1
    require_same_sources(files, fingerprints)
    summary["status"] = "completed" if args.execute else "offline_verified"
    save(output / "summary.json", summary)
    print(json.dumps({"status": summary["status"], "cases": len(cases), "api_calls": summary["api_calls"]}), flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"Rename diagnostic interrupted: {type(error).__name__}. See run records.", file=sys.stderr)
        sys.exit(2)
