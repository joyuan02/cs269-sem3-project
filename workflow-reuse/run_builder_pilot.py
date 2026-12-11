"""Synthesize and diagnose one builder from the four verified development traces."""

import argparse
from collections import Counter
import json
from pathlib import Path
import shutil
import sys
import time

from dynamic_sql import TRANSPORT_PATH, invoke, parse_api_key
from engine import BudgetExceeded, ExactCodeCache, Query, validate_parameter_contract
from fixtures import build_tasks
from isolated_builder import IsolatedBuilderError, execute_builder
from isolated_sql import IsolatedSqlError, IsolatedToolSession, preflight_image
from run_dynamic_pilot import EFFORT, MAX_TOKENS, MODEL, ROOT, TASKS, digest, save
from synthesize_builder import build_request, parse_source


PRIOR = ROOT / "runs" / "dynamic-dev-20261118"
CASES = (
    "new_data", "new_schema", "new_contract", "new_representation",
    "new_schema_fresh", "schema_and_contract",
)
SYNTHESIS_IO_TIMEOUT = 80.0
REPAIR_CODES = {
    "declined": "declined",
    "builder_failed": "builder_error",
    "invalid_query": "invalid_parameters",
    "sql_failed": "sql_execution_failed",
    "verifier_rejected": "verifier_rejected",
    "task_deadline_exceeded": "task_deadline_exceeded",
}


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def checked_history(tasks):
    history = read(PRIOR / "verified_history.json")
    run = read(PRIOR / "summary.json")
    if len(history) != len(TASKS) or run["verified"] != len(TASKS):
        raise ValueError("expected four verified prior records")
    if [row["task_id"] for row in run["tasks"]] != list(TASKS):
        raise ValueError("unexpected prior task order")
    for task_id, item, summary in zip(TASKS, history, run["tasks"], strict=True):
        task = tasks[task_id]
        session = IsolatedToolSession(task)
        public = session.inspect()
        if (digest(task.db_path) != summary["snapshot_sha256"]
                or item["observation"] != public or not summary["witness_found"]):
            raise ValueError("prior trace is inconsistent with the current fixture")
        verified = [a for a in summary["attempts"] if a["status"] == "verified"]
        query = Query(item["sql"], public["request"]["parameters"])
        validate_parameter_contract(public, query)
        if len(verified) != 1 or verified[0]["query"] != {"sql": query.sql, "parameters": query.parameters}:
            raise ValueError("prior trace lacks the verified query")
    return history


def frozen_sources(output):
    files = sorted(ROOT.glob("*.py")) + [TRANSPORT_PATH]
    directory = output / "source_snapshot"
    directory.mkdir()
    fingerprints = {}
    for file in files:
        copied = directory / file.name
        shutil.copyfile(file, copied)
        fingerprints[file.name] = digest(copied)
    return files, fingerprints


def require_same_sources(files, fingerprints):
    if any(digest(file) != fingerprints[file.name] for file in files):
        raise RuntimeError("pilot source changed during execution")


def evaluate(task, source, cache):
    snapshot_hash = digest(task.db_path)
    session = IsolatedToolSession(task, budget_seconds=45.0)
    observation = session.inspect()
    row = {"task": task.case_id, "stage": task.stage, "snapshot_sha256": snapshot_hash,
           "cache_hit": cache.lookup(observation) is not None}
    try:
        result = execute_builder(source, observation, timeout_seconds=20.0)
        row["builder"] = result
        if result["kind"] == "decline":
            row["status"] = "declined"
        else:
            query = Query(result["sql"], result["parameters"])
            try:
                validate_parameter_contract(observation, query)
            except ValueError as error:
                row.update(status="invalid_query", error=str(error))
            else:
                report = session.execute(query)
                passed = session.verify(report)
                row.update(status="verified" if passed else "verifier_rejected",
                           report={"columns": report.columns, "rows": report.rows})
    except IsolatedBuilderError as error:
        row.update(status="infrastructure" if error.kind == "infrastructure" else "builder_failed",
                   error_kind=error.kind, error=str(error), error_metrics=error.metrics)
    except IsolatedSqlError as error:
        row.update(status="infrastructure" if error.kind == "infrastructure" else "sql_failed",
                   error_kind=error.kind, error=str(error), error_metrics=error.metrics)
    except BudgetExceeded:
        row["status"] = "task_deadline_exceeded"
    if digest(task.db_path) != snapshot_hash:
        raise RuntimeError("database snapshot changed during diagnosis")
    row["measurement"] = session.summary()
    return row


def replay_prior(tasks, history):
    for task_id, item in zip(TASKS, history, strict=True):
        session = IsolatedToolSession(tasks[task_id])
        query = Query(item["sql"], item["observation"]["request"]["parameters"])
        if not session.verify(session.execute(query)):
            raise RuntimeError("prior verified SQL did not reproduce")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    target = args.run_dir.resolve()
    if not target.is_relative_to(ROOT / "runs"):
        parser.error("Use a new run directory under this project's runs directory")
    target.mkdir(parents=True, exist_ok=False)
    files, fingerprints = frozen_sources(target)
    tasks = {task.case_id: task for task in build_tasks(target / "fixtures")}
    history = checked_history(tasks)
    cache = ExactCodeCache()
    for item in history:
        obs = item["observation"]
        cache.remember_verified(obs, Query(item["sql"], obs["request"]["parameters"]))
    body = build_request(history, model=MODEL, effort=EFFORT, max_tokens=MAX_TOKENS)
    save(target / "request-1.json", body)
    diagnosis_ids = [f"{family}_{case}" for case in CASES for family in ("revenue", "inventory")]
    config = {"scope": "initial_builder_development_diagnosis", "model": MODEL, "effort": EFFORT,
              "max_output_tokens": MAX_TOKENS, "io_timeout_seconds": SYNTHESIS_IO_TIMEOUT,
              "seed_task_ids": TASKS, "diagnosis_task_ids": diagnosis_ids,
              "history_sha256": digest(PRIOR / "verified_history.json"),
              "first_request_sha256": digest(target / "request-1.json"),
              "distinct_sql": len({item["sql"] for item in history}),
              "sources_sha256": fingerprints, "max_model_requests": 2}
    if not args.execute:
        save(target / "config.json", config)
        print(json.dumps({"status": "request_preview", "history_records": len(history),
                          "api_calls": 0}))
        return 0

    config["worker_image"] = preflight_image()
    save(target / "config.json", config)
    replay_prior(tasks, history)
    require_same_sources(files, fingerprints)
    key = parse_api_key((ROOT.parent / "skill-reuse" / ".env.local").read_text(encoding="utf-8-sig"))
    record = {"status": "started", "calls": [], "regression_runs": [], "diagnosis": []}
    save(target / "summary.json", record)
    construction_started = time.perf_counter()
    for attempt in range(1, 3):
        require_same_sources(files, fingerprints)
        invocation = invoke(body, key, SYNTHESIS_IO_TIMEOUT)
        call = {"attempt": attempt, "status": invocation.status, "transport": invocation.transport,
                "metadata": invocation.metadata, "usage": invocation.usage}
        record["calls"].append(call)
        record["api_calls"] = sum(c["transport"].get("api_request_attempts", 0) for c in record["calls"])
        (target / f"response-{attempt}.txt").write_text(invocation.text, encoding="utf-8")
        save(target / "summary.json", record)
        if invocation.status != "completed":
            record["status"] = invocation.status
            break
        try:
            source = parse_source(invocation.text)
        except ValueError as error:
            record.update(status="invalid_candidate_output", parse_error=str(error))
            if attempt == 1:
                body = build_request(history, model=MODEL, effort=EFFORT, max_tokens=MAX_TOKENS,
                                     regression_failures=[(None, "invalid_output")])
                save(target / "request-2.json", body)
                save(target / "summary.json", record)
                continue
            break
        candidate = target / f"candidate-{attempt}.py"
        candidate.write_bytes(source.encode("utf-8"))
        validation_started = time.perf_counter()
        rows = [evaluate(tasks[task_id], source, cache) for task_id in TASKS]
        reg = {"candidate_sha256": digest(candidate), "cases": rows,
               "elapsed_seconds": time.perf_counter() - validation_started}
        record["regression_runs"].append(reg)
        record["status"] = "initial_regression_failed"
        if any(row["status"] == "infrastructure" for row in rows):
            record["status"] = "infrastructure"
            break
        if all(row["status"] == "verified" for row in rows):
            record.update(status="frozen", frozen_candidate=candidate.name,
                          frozen_candidate_sha256=digest(candidate))
            break
        save(target / "summary.json", record)
        if attempt == 1:
            failures = [(index, REPAIR_CODES[row["status"]])
                        for index, row in enumerate(rows) if row["status"] != "verified"]
            body = build_request(history, model=MODEL, effort=EFFORT, max_tokens=MAX_TOKENS,
                                 previous_source=source, regression_failures=failures)
            save(target / "request-2.json", body)
    record["construction_elapsed_seconds"] = time.perf_counter() - construction_started
    save(target / "summary.json", record)
    if record["status"] == "frozen":
        source = (target / record["frozen_candidate"]).read_bytes().decode("utf-8")
        for task_id in diagnosis_ids:
            require_same_sources(files, fingerprints)
            result = evaluate(tasks[task_id], source, cache)
            record["diagnosis"].append(result)
            save(target / "summary.json", record)
            if result["status"] == "infrastructure":
                record["status"] = "infrastructure"
                break
        record["diagnosis_counts"] = dict(Counter(row["status"] for row in record["diagnosis"]))
        record["verified_exact_cache_misses"] = sum(row["status"] == "verified" and not row["cache_hit"]
                                                  for row in record["diagnosis"])
    require_same_sources(files, fingerprints)
    save(target / "summary.json", record)
    print(json.dumps({"status": record["status"], "api_calls": record["api_calls"],
                      "diagnosis": record.get("diagnosis_counts"),
                      "verified_exact_cache_misses": record.get("verified_exact_cache_misses")}))
    return 1 if record["status"] == "infrastructure" else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"Builder pilot interrupted: {type(error).__name__}. See saved records.", file=sys.stderr)
        sys.exit(2)
