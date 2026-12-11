"""Compare a verified SQL insertion with the incumbent and previously updated builders."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dynamic_sql import parse_api_key
from engine import BudgetExceeded, Query, context_key, validate_parameter_contract
from isolated_builder import IsolatedBuilderError, execute_builder
from isolated_sql import IsolatedSqlError, IsolatedToolSession, preflight_image
from repro.coverage_contrast import fresh_cache, value_hash
from repro.sql_edit_transfer import apply_patch, compile_patch
from repro.transfer_fallback import solve_fallback
from repro.transfer_inputs import load_inputs
from run_dynamic_pilot import digest, save
from run_update_pilot import select_history
from stream_cases import build_stream_task

PLAN = ROOT / "repro/transfer-plan.json"
PLAN_HASH = "942aa286ab308529ed21015ecdccba419e7d243826f47b3ed649bc0808b8fabb"
RECEIPTS = ROOT / "runs"
ARMS = ("initial", "edit", "updated")
BUDGET = 180.0


def read(path):
    return json.loads(path.read_bytes())


def historical_fallback(key):
    # This file is opened only after the controller has already selected fallback.
    trial = RECEIPTS / "version-trial-20261118"
    matches = [row for row in read(trial / "summary.json")["rows"]
               if row["arm"] == "initial" and row["route"] == "dynamic" and row["policy_context_key"] == key]
    if len(matches) != 1 or not matches[0]["verified"]:
        raise ValueError("missing historical fallback witness for public contract")
    row = matches[0]
    path = trial / "initial/fallback" / (row["case"] + "__mapped_builder") / "attempt-1.result.json"
    record = read(path)
    if record["status"] != "verified" or row["canonical_sql"] != record["query"]["sql"]:
        raise ValueError("fallback SQL disagrees with recorded witness")
    return row["canonical_sql"], digest(path)


def verify_query(session, obs, query):
    try:
        validate_parameter_contract(obs, query)
        report = session.execute(query)
        ok = session.verify(report)
        return ("verified" if ok else "wrong_report"), value_hash([report.columns, report.rows])
    except IsolatedSqlError as error:
        if error.kind == "infrastructure":
            raise
        return "sql_" + error.kind, None
    except ValueError:
        return "invalid_query", None


def episode(task, state, arm, candidate, edits, mode, key, receipt_dir):
    session = IsolatedToolSession(task, budget_seconds=BUDGET)
    obs = session.inspect()
    public_key = context_key(obs)
    query = state["cache"].lookup(obs)
    hit = query is not None
    tests = []
    builder, edit = "not_called", "not_tried"
    route = "cache" if hit else "builder"
    report_hash = None
    if not hit:
        try:
            result = execute_builder(candidate, obs, timeout_seconds=min(20, session._remaining()))
            builder = result["kind"]
            if builder == "ok":
                query = Query(result["sql"], result["parameters"])
        except IsolatedBuilderError as error:
            if error.kind == "infrastructure":
                raise
            builder = error.kind
        if builder == "decline" and arm == "edit":
            route = "edit"
            generated = None
            if public_key in edits:
                patch, base_sql = edits[public_key]
                generated = apply_patch(patch, base_sql)
            edit = "abstained" if generated is None else "proposed"
            if generated is not None:
                query = Query(generated, obs["request"]["parameters"])
    verified = False
    if query is not None:
        status, report_hash = verify_query(session, obs, query)
        verified = status == "verified"
        tests.append({"route": route, "sql": query.sql, "status": status, "report_sha256": report_hash})
        if route == "edit":
            edit = status
        if hit and not verified:
            state["cache"].forget(obs)
    attempts = []
    receipt_hash = None
    if not verified:
        route = "fallback"
        if mode == "historical":
            sql, receipt_hash = historical_fallback(public_key)
            query = Query(sql, obs["request"]["parameters"])
            status, report_hash = verify_query(session, obs, query)
            verified = status == "verified"
            attempts = [status]
        else:
            query, records = solve_fallback(session, obs, select_history(task, state["history"]),
                                            receipt_dir, key=key, replay=mode == "replay")
            attempts = [r["status"] for r in records]
            verified = query is not None
            if verified:
                report = session._reports[-1]
                report_hash = value_hash([report.columns, report.rows])
    if verified:
        state["cache"].remember_verified(obs, query)
        state["history"].append({"observation": obs, "sql": query.sql})
    elapsed = perf_counter() - session.started
    return ({"route": route, "cache_hit": hit, "builder": builder, "edit": edit, "tests": tests,
             "attempts": attempts, "historical_fallback_receipt": receipt_hash, "verified": verified,
             "verified_sql": query.sql if verified else None, "report_sha256": report_hash,
             "parameters": obs["request"]["parameters"], "public_contract_key": public_key},
            elapsed, min(elapsed, BUDGET) if verified else BUDGET)


def summarize(rows, setup):
    totals = {}
    for arm in ARMS:
        group = [r for r in rows if r["arm"] == arm]
        seconds = sum(r["capped_seconds"] for r in group)
        cost = setup["arm_seconds"][arm]
        totals[arm] = {"reports_verified": sum(r["semantic"]["verified"] for r in group),
                       "fallback_entries": sum(r["semantic"]["route"] == "fallback" for r in group),
                       "fallback_attempts": sum(len(r["semantic"]["attempts"]) for r in group),
                       "cache_hits": sum(r["semantic"]["cache_hit"] for r in group),
                       "task_seconds": seconds, "setup_seconds": cost, "decision_seconds": cost + seconds}
    return totals


def run_trial(output, *, mode, reference=None):
    if mode not in {"live", "replay", "historical"} or (mode == "replay") != (reference is not None):
        raise ValueError("replay requires a receipt directory and the other modes do not")
    if digest(PLAN) != PLAN_HASH:
        raise ValueError("experiment plan changed")
    pl = read(PLAN)
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    archive = Path(reference) if reference is not None else None
    # Load both existing builders from the decision checkpoint before timing the policies.
    old, updated = RECEIPTS / "builder-dev-20261118", RECEIPTS / "update-dev-20261118"
    original, update = read(old / "summary.json"), read(updated / "summary.json")
    program_paths = {"initial": old / original["frozen_candidate"], "updated": updated / update["promoted"]["path"]}
    if (digest(program_paths["initial"]) != original["frozen_candidate_sha256"] or
            digest(program_paths["updated"]) != update["promoted"]["sha256"]):
        raise ValueError("program fingerprint changed")
    programs = {a: p.read_text(encoding="utf-8") for a, p in program_paths.items()}
    programs["edit"] = programs["initial"]
    image = preflight_image()
    if image != read(updated / "config.json")["worker_image"]:
        raise ValueError("different worker image")
    prefix = read(RECEIPTS / "dynamic-dev-20261118/verified_history.json") + read(updated / "new_verified_history.json")
    states = {a: {"cache": fresh_cache(prefix), "history": list(prefix)} for a in ARMS}
    start = perf_counter()
    triples, evidence = load_inputs()
    edits = {k: (compile_patch(t["source_base_sql"], t["source_changed_sql"]), t["target_base_sql"])
             for k, t in triples.items()}
    edit_cost = perf_counter() - start
    setup = {"arm_seconds": {"initial": 0.0, "edit": edit_cost, "updated": update["update_seconds"]},
             "diagnoses_if_acquired_seconds": evidence["diagnostic_witness_seconds_total"],
             "edit_input_evidence": evidence}
    frozen_paths = [PLAN, Path(__file__).resolve(), *(ROOT / "repro" / n for n in
                    ("transfer_inputs.py", "sql_edit_transfer.py", "transfer_fallback.py"))]
    lock = {p.relative_to(ROOT).as_posix(): digest(p) for p in frozen_paths}
    working = {"mode": mode, "worker_image": image, "plan_sha256": PLAN_HASH, "sources_sha256": lock,
               "setup": setup, "rows": [], "status": "running"}
    save(output / "summary.json", working)
    original_run = read(archive / "summary.json") if archive else None
    if archive and (original_run["mode"] != "live" or original_run["status"] != "completed" or
                    original_run["sources_sha256"] != lock):
        raise ValueError("invalid source run for replay")
    key = (parse_api_key((ROOT.parent / "skill-reuse/.env.local").read_text(encoding="utf-8-sig"))
           if mode == "live" else None)
    with TemporaryDirectory() as work:
        for position, (cell, seed, order) in enumerate(pl["stream"], 1):
            task = build_stream_task(work, *pl["cells"][cell], "changed", seed)
            db_hash = digest(task.db_path)
            correct = value_hash([task.expected_columns, task.expected_rows])
            for arm in order:
                directory = (archive or output) / "fallback" / f"{position:02d}-{arm}"
                semantic, elapsed, capped = episode(task, states[arm], arm, programs[arm], edits, mode, key, directory)
                if semantic["verified"] and semantic["report_sha256"] != correct:
                    raise ValueError("verified report disagrees with independently computed oracle")
                row = {"position": position, "cell": cell, "seed": seed, "arm": arm, "db_sha256": db_hash,
                       "oracle_sha256": correct, "semantic": semantic, "elapsed_seconds": elapsed, "capped_seconds": capped}
                if archive:
                    expected = original_run["rows"][len(working["rows"])]
                    if any(row[k] != expected[k] for k in ("position", "cell", "seed", "arm", "db_sha256",
                                                           "oracle_sha256", "semantic")):
                        raise ValueError("replayed result differs from the live trial")
                working["rows"].append(row)
                save(output / "summary.json", working)
            if digest(task.db_path) != db_hash:
                raise ValueError("evaluation database changed")
            print(f"Verified trial progress: {position}/8 task triplets evaluated", flush=True)
    if any(digest(ROOT / p) != h for p, h in lock.items()):
        raise ValueError("sources changed while running")
    working.update(status="completed", totals=summarize(working["rows"], setup))
    working["new_sql_api_calls"] = (sum(t["fallback_attempts"] for t in working["totals"].values())
                                     if mode == "live" else 0)
    save(output / "summary.json", working)
    return working


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("historical", "live", "replay"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reference", type=Path)
    args = parser.parse_args()
    result = run_trial(args.output, mode=args.mode, reference=args.reference)
    print(json.dumps(result["totals"], indent=2))
