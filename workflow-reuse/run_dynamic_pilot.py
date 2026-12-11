"""Run four development tasks with the dynamic SQL solver and a local verifier."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys

from dynamic_sql import ENDPOINT, TRANSPORT_PATH, build_request, invoke, parse_api_key, parse_query
from engine import BudgetExceeded
from fixtures import build_tasks
from isolated_sql import IMAGE_ID, IsolatedSqlError, IsolatedToolSession, preflight_image


ROOT = Path(__file__).resolve().parent
TASKS = ("revenue_dev_seed", "inventory_dev_seed", "revenue_dev_fresh", "inventory_dev_fresh")
MODEL = "gpt-6.1-sol"
EFFORT = "low"
MAX_TOKENS = 4096
TASK_BUDGET = 180.0
REQUEST_LIMIT = 80.0
ATTEMPT_LIMIT = 2


def save(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def run_task(task, target, key, history, *, session=None, observation=None):
    target.mkdir()
    snapshot = digest(task.db_path)
    if session is None:
        session = IsolatedToolSession(task, budget_seconds=TASK_BUDGET)
    if observation is None:
        observation = session.inspect()
    save(target / "observation.json", observation)
    same_report = [row for row in history
                   if row["observation"]["request"]["report_kind"]
                   == observation["request"]["report_kind"]]
    repair_reason = previous_sql = None
    records = []
    verified = None
    fatal = False
    for attempt in range(1, ATTEMPT_LIMIT + 1):
        body = build_request(observation, model=MODEL, effort=EFFORT, max_tokens=MAX_TOKENS,
                             repair_reason=repair_reason, previous_sql=previous_sql,
                             history=same_report)
        prefix = target / f"attempt-{attempt}"
        save(prefix.with_suffix(".request.json"), body)
        try:
            remaining = session._remaining()
        except BudgetExceeded:
            break
        record = {"attempt": attempt, "status": "started"}
        save(prefix.with_suffix(".result.json"), record)
        records.append(record)
        try:
            result = invoke(body, key, min(REQUEST_LIMIT, remaining))
            record.update(status=result.status, transport=result.transport,
                          metadata=result.metadata, usage=result.usage)
            if result.text:
                prefix.with_suffix(".response.txt").write_text(result.text, encoding="utf-8")
            if result.status != "completed":
                # A provider/transport failure supplies no query to repair. Do
                # not retry the request. Stop early for account or schema errors.
                fatal = result.transport.get("http_status") in {400, 401, 403, 404, 429}
                break
            try:
                query = parse_query(observation, result.text)
            except ValueError as error:
                record.update(status="invalid_output", details=str(error))
                repair_reason, previous_sql = "invalid_output", None
                continue
            previous_sql = query.sql
            record["query"] = {"sql": query.sql, "parameters": query.parameters}
            try:
                report = session.execute(query)
                passed = session.verify(report)
            except IsolatedSqlError as error:
                record.update(status="sql_execution_failed", execution_error=error.kind)
                if error.kind == "infrastructure":
                    try:
                        session._remaining()
                    except BudgetExceeded:
                        record["status"] = "task_deadline_exceeded"
                    else:
                        fatal = True
                    break
                repair_reason = "sql_error"
                continue
            except BudgetExceeded:
                record["status"] = "task_deadline_exceeded"
                break
            record["status"] = "verified" if passed else "verifier_rejected"
            save(prefix.with_suffix(".report.json"), {"columns": report.columns, "rows": report.rows})
            if passed:
                verified = {"observation": observation, "sql": query.sql}
                break
            repair_reason = "verifier_rejected"
        finally:
            save(prefix.with_suffix(".result.json"), record)
    if digest(task.db_path) != snapshot:
        raise RuntimeError("Database snapshot changed during evaluation")
    summary = session.summary()
    summary.update(task_id=task.case_id, report_kind=observation["request"]["report_kind"],
                   snapshot_sha256=snapshot, history_examples=len(same_report),
                   attempts=records, fatal_infrastructure_or_api=fatal)
    save(target / "summary.json", summary)
    return summary, verified, fatal


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    run_dir = args.run_dir.resolve()
    if not run_dir.is_relative_to(ROOT / "runs"):
        parser.error("Use a new run directory under this project's runs directory")
    run_dir.mkdir(parents=True, exist_ok=False)
    fixtures = {task.case_id: task for task in build_tasks(run_dir / "fixtures")}
    config = {"scope": "four_task_development_feasibility", "task_ids": TASKS,
              "endpoint": ENDPOINT, "transport_sha256": digest(TRANSPORT_PATH),
              "worker_image": IMAGE_ID,
              "model": MODEL, "effort": EFFORT, "max_output_tokens": MAX_TOKENS,
              "budget_seconds": TASK_BUDGET, "per_request_io_timeout_limit_seconds": REQUEST_LIMIT,
              "max_requests_per_task": ATTEMPT_LIMIT, "automatic_retries": 0,
              "sources_sha256": {p.name: digest(p) for p in sorted(ROOT.glob("*.py"))}}
    save(run_dir / "config.json", config)
    if not args.execute:
        for task_id in TASKS:
            observation = IsolatedToolSession(fixtures[task_id]).inspect()
            body = build_request(observation, model=MODEL, effort=EFFORT, max_tokens=MAX_TOKENS)
            save(run_dir / f"{task_id}.initial-request.json", body)
        print(json.dumps({"status": "request_preview", "tasks": len(TASKS), "api_calls": 0}))
        return 0

    preflight_image()
    key = parse_api_key((ROOT.parent / "skill-reuse" / ".env.local").read_text(encoding="utf-8-sig"))
    summaries, history = [], []
    for task_id in TASKS:
        result, verified, fatal = run_task(fixtures[task_id], run_dir / task_id, key, history)
        summaries.append(result)
        if verified is not None:
            history.append(verified)
        counts = Counter(a["status"] for task_result in summaries for a in task_result["attempts"])
        aggregate = {"tasks_finished": len(summaries), "tasks_planned": len(TASKS),
                     "verified": len(history), "attempt_statuses": dict(counts),
                     "api_calls": sum(a.get("transport", {}).get("api_request_attempts", 0)
                                      for t in summaries for a in t["attempts"]),
                     "stopped_on_infrastructure_or_api_failure": fatal,
                     "tasks": summaries}
        save(run_dir / "verified_history.json", history)
        save(run_dir / "summary.json", aggregate)
        print(json.dumps({"task": task_id, "verified": result["witness_found"],
                          "attempts": len(result["attempts"]), "fatal": fatal}, ensure_ascii=False), flush=True)
        if fatal:
            return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        # Avoid echoing request internals or credential-file contents.
        print(f"Pilot interrupted: {type(error).__name__}. See the saved run records.", file=sys.stderr)
        sys.exit(2)
