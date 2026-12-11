"""Lock, run, and offline-replay the dispatch report SQL edit experiment."""

import argparse
from itertools import permutations
import json
from math import fsum
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from dynamic_sql import parse_api_key
from engine import Query, context_key
from isolated_sql import IsolatedToolSession, preflight_image
from repro.coverage_contrast import fresh_cache, value_hash
from repro.heldout_fixtures import BASE_SQL, LAYOUTS, SOURCE_CHANGED_SQL, build_case
from repro.schema_gate import prepare_on_public_schema
from repro.sql_edit_transfer import apply_patch, compile_patch
from repro.transfer_costs import fallback_waits, historical_waits
from repro.transfer_fallback import CONFIG, solve_fallback
from repro.transfer_inputs import load_inputs
from repro.transfer_trial import verify_query
from run_dynamic_pilot import ROOT, digest, save

PLAN = ROOT / "repro/heldout-plan.json"
STAGE12 = ROOT / "runs/edit-transfer-reference"
BUDGET = 180.0
FILE_NAMES = (
    "repro/heldout-plan.json", "repro/heldout_trial.py", "repro/heldout_fixtures.py",
    "repro/schema_gate.py", "repro/sql_edit_transfer.py", "repro/transfer_fallback.py",
    "repro/transfer_inputs.py", "repro/transfer_trial.py", "repro/transfer_costs.py",
    "repro/coverage_contrast.py", "engine.py", "isolated_sql.py", "sqlite_worker.py",
    "fixtures.py", "dynamic_sql.py", "run_dynamic_pilot.py",
    "../skill-reuse/scripts/run_solver_once.py",
)


def check(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_bytes())


def session(task):
    return IsolatedToolSession(task, budget_seconds=BUDGET)


def snapshot_sources():
    return {name: digest(ROOT / name) for name in FILE_NAMES}


def records_for(archive, row, history):
    sem = row["semantic"]
    if sem["route"] != "fallback":
        check(not sem["attempts"] and sem["verified"], "inconsistent non-fallback path")
        return []
    check(sem["verified"], "fixed-trace pricing requires completion")
    return fallback_waits(archive / receipt_path(row), row, history)


def calibrate():
    history, ids, history_hash = historical_waits()
    triples, _ = load_inputs()
    summary = STAGE12 / "summary.json"
    prior = read(summary)
    cases = []
    for row in prior["rows"]:
        if row["arm"] != "edit" or row["position"] > 4:
            continue
        sem = row["semantic"]
        example = triples[sem["public_contract_key"]]
        patch = compile_patch(example["source_base_sql"], example["source_changed_sql"])
        proposed = apply_patch(patch, example["target_base_sql"])
        check(proposed == sem["tests"][0]["sql"], "step 12 candidate differs")
        obs = dict(example["target_base_observation"])
        obs["request"] = dict(example["source_changed_observation"]["request"], parameters=sem["parameters"])
        check(context_key(obs) == sem["public_contract_key"], "step 12 observation changed")
        prepared = prepare_on_public_schema(obs, proposed)
        receipt_dir = STAGE12 / "fallback" / f'{row["position"]:02d}-edit'
        calls = fallback_waits(receipt_dir, row, history) if sem["route"] == "fallback" else []
        check(all(entry[0] not in ids for entry in calls), "a calibration receipt overlaps prior service history")
        elapsed = row["elapsed_seconds"]
        waiting = fsum(c[1] for c in calls)
        check(0 <= waiting < elapsed < BUDGET, "invalid calibration episode time")
        cases.append({"cell": row["cell"], "prepares": prepared, "edit_outcome": sem["edit"],
                      "local_seconds": elapsed - waiting, "source_receipts_sha256": [c[3] for c in calls]})
    check(prior["status"] == "completed" and len(cases) == 4, "expected four completed calibration edits")
    n = sum(c["prepares"] for c in cases)
    successes = sum(c["prepares"] and c["edit_outcome"] == "verified" for c in cases)
    p = (successes + 1) / (n + 2)
    waiting = history["overall"]["median_seconds"]
    cost = median(c["local_seconds"] for c in cases)
    return {"prior_edit_cases": cases, "prior_successes_among_preparable": successes, "prior_preparable": n,
            "estimated_success_if_preparable": p, "historical_wait_seconds": waiting,
            "local_attempt_cost_proxy_seconds": cost, "estimated_net_seconds_saved": p * waiting - cost,
            "historical_waits_sha256": history_hash, "step12_summary_sha256": digest(summary),
            "history_model": history["model"], "history_effort": history["effort"],
            "history_ended_utc": history["last_finished_at_utc"]}


def forecast():
    plan = read(PLAN)
    check(set(LAYOUTS) == set(BASE_SQL) - {"source"}, "support inventory disagrees with layouts")
    for block in plan["blocks"]:
        items = block["tasks"]
        check(sorted(tuple(order) for _, _, order in items) == sorted(permutations(plan["arms"])),
              "invalid or unbalanced arm order")
        check(set(lay for lay, _, _ in items[:4]) == set(LAYOUTS), "block must start with all four layouts")
    return {"design": plan["design"], "plan_sha256": digest(PLAN), "sources_sha256": snapshot_sources(),
            "preflight": calibrate(), "fallback_config": CONFIG}


def identity(observation):
    request = observation["request"]
    return value_hash([observation["schema"], observation["documentation"], observation["output_columns"],
                       request["report_kind"], sorted(request["parameters"])])


def verified_support(root, plan):
    support, first, times = [], {}, []
    definitions = [(layout, "base", sql) for layout, sql in BASE_SQL.items()]
    definitions.append(("source", "changed", SOURCE_CHANGED_SQL))
    for layout, rule, sql in definitions:
        for seed in plan["support_seeds"]:
            task = build_case(root, layout, rule, seed)
            tools = session(task)
            obs = tools.inspect()
            status, report = verify_query(tools, obs, Query(sql, obs["request"]["parameters"]))
            elapsed = perf_counter() - tools.started
            check(status == "verified", f"support query failed: {layout}/{rule}/{seed}")
            times.append({"layout": layout, "rule": rule, "seed": seed, "elapsed_seconds": elapsed})
            support.append({"layout": layout, "rule": rule, "seed": seed, "db_sha256": digest(task.db_path),
                            "report_sha256": report, "public_key": context_key(obs)})
            first.setdefault((layout, rule), {"observation": obs, "sql": sql})
    base, changed = (first["source", rule] for rule in ("base", "changed"))
    patch = compile_patch(base["sql"], changed["sql"])
    check(patch is not None, "the single-insertion editor cannot represent the source edit")
    index = {identity(first[layout, "base"]["observation"]): first[layout, "base"] for layout in LAYOUTS}
    check(len(index) == len(LAYOUTS), "duplicate public layout signatures")
    return first, index, patch, support, times, (base, changed)


def receipt_path(row):
    return Path("fallback") / f'{row["block"]}-{row["position"]:02d}-{row["arm"]}'


def episode(tools, arm, cache, index, patch, common, estimate, key, archive, relative):
    obs = tools.inspect()
    peer = index[identity(obs)]
    base, changed = common
    source_contract = changed["observation"]["request"]
    check(obs["request"] == dict(source_contract, parameters=obs["request"]["parameters"]),
          "unregistered public report contract")
    route = "cache"
    query = cache.lookup(obs)
    hit = query is not None
    edit = "not_tried"
    prepares = None
    tried_sql = None
    proposal = None
    if not hit and arm != "direct":
        proposal = apply_patch(patch, peer["sql"])
        edit = "no_anchor" if proposal is None else "proposed"
        if proposal is not None and arm == "schema_gate":
            prepares = tools._measure("prepare_public_schema", lambda: prepare_on_public_schema(obs, proposal))
            if not prepares:
                edit = "schema_rejected"
            elif estimate <= 0:
                edit = "cost_rejected"
        if edit == "proposed":
            route = "edit"
            query = Query(proposal, obs["request"]["parameters"])
            tried_sql = proposal
    verified = False
    report = None
    if query is not None:
        status, report = verify_query(tools, obs, query)
        verified = status == "verified"
        if hit and not verified:
            cache.forget(obs)
        if route == "edit":
            edit = status
    attempts = []
    if not verified:
        route = "fallback"
        query, records = solve_fallback(tools, obs, [peer, changed, base], archive / relative,
                                        key=key, replay=key is None)
        attempts = [r["status"] for r in records]
        verified = query is not None
        if verified:
            result = tools._reports[-1]
            report = value_hash([result.columns, result.rows])
    if verified:
        cache.remember_verified(obs, query)
    elapsed = perf_counter() - tools.started
    return {"route": route, "cache_hit": hit, "edit_outcome": edit, "public_schema_prepares": prepares,
            "attempts": attempts, "tried_edit_sql": tried_sql, "proposal_sha256": value_hash(proposal) if proposal else None,
            "verified": verified,
            "sql": query.sql if verified else None, "report_sha256": report, "public_key": context_key(obs),
            "parameters": obs["request"]["parameters"]}, elapsed


def run_trial(output, frozen, *, reference=None):
    plan = read(PLAN)
    locked = read(frozen)
    check(locked == forecast(), "forecast, calibration, or source code changed")
    image = preflight_image()
    check(image == read(STAGE12 / "summary.json")["worker_image"], "worker differs from the earlier experiments")
    original = read(reference / "summary.json") if reference else None
    output.mkdir(parents=True, exist_ok=False)
    key = None if reference else parse_api_key((ROOT.parent / "skill-reuse/.env.local").read_text(encoding="utf-8-sig"))
    summary = {"status": "running", "mode": "replay" if reference else "live",
               "lock_sha256": digest(frozen), "worker": image, "model": CONFIG["model"], "rows": []}
    save(output / "summary.json", summary)
    try:
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            start = perf_counter()
            prefix, index, patch, support, times, common = verified_support(work / "support", plan)
            summary["support_wall_seconds"] = perf_counter() - start
            summary["support"] = support
            summary["support_episode_clocks"] = times
            if original:
                check(original["support"] == support and original["lock_sha256"] == digest(frozen),
                      "support or freeze record differs from reference")
            for block in plan["blocks"]:
                caches = {arm: fresh_cache(prefix.values()) for arm in plan["arms"]}
                for pos, (layout, seed, order) in enumerate(block["tasks"], 1):
                    task = build_case(work / "eval", layout, "changed", seed)
                    old_oracle = build_case(work / "control", layout, "base", seed)
                    database = digest(task.db_path)
                    check(old_oracle.expected_rows != task.expected_rows and digest(old_oracle.db_path) == database,
                          "old rule and changed rule are not distinguishable on the same data")
                    oracle = value_hash([task.expected_columns, task.expected_rows])
                    for arm in order:
                        row = {"block": block["id"], "position": pos, "layout": layout, "seed": seed, "arm": arm,
                               "db_sha256": database, "oracle_sha256": oracle}
                        tools = session(task)
                        sem, elapsed = episode(tools, arm, caches[arm], index, patch, common,
                                               locked["preflight"]["estimated_net_seconds_saved"],
                                               key, reference or output, receipt_path(row))
                        row["semantic"] = sem
                        check(not sem["verified"] or sem["report_sha256"] == oracle, "verified report differs from oracle")
                        if original:
                            old = original["rows"][len(summary["rows"])]
                            check(all(value == old[name] for name, value in row.items()), "live and replay outcomes differ")
                        row.update(elapsed_seconds=elapsed, capped_seconds=min(elapsed, BUDGET) if sem["verified"] else BUDGET,
                                   time_to_witness_seconds=tools.witness_time, events=tools.events)
                        summary["rows"].append(row)
                        save(output / "summary.json", summary)
                    check(digest(task.db_path) == database, "evaluation database changed")
                    print(f"Block {block['id']}, task {pos}/{len(block['tasks'])}: three policies recorded.", flush=True)
        check(locked["sources_sha256"] == snapshot_sources(), "source changed during execution")
        summary["status"] = "completed"
    except Exception as error:
        summary.update(status="interrupted", failure_type=type(error).__name__)
        raise
    finally:
        save(output / "summary.json", summary)
    return summary


def score(archive, frozen):
    summary = read(archive / "summary.json")
    locked = read(frozen)
    plan = read(PLAN)
    check(summary["status"] == "completed" and summary["mode"] == "live", "expected a complete live reference")
    check(summary["lock_sha256"] == digest(frozen), "wrong plan lock for reference")
    scheduled = [(b["id"], i, layout, seed, arm) for b in plan["blocks"]
                 for i, (layout, seed, order) in enumerate(b["tasks"], 1) for arm in order]
    actual = [tuple(r[k] for k in ("block", "position", "layout", "seed", "arm")) for r in summary["rows"]]
    check(actual == scheduled, "reference order differs")
    wait = locked["preflight"]["historical_wait_seconds"]
    history = {"model": locked["preflight"]["history_model"], "effort": locked["preflight"]["history_effort"],
               "last_finished_at_utc": locked["preflight"]["history_ended_utc"]}
    all_ids = set()
    seen_folders = set()
    by_arm = {}
    all_complete = all(r["semantic"]["verified"] and r["elapsed_seconds"] == r["capped_seconds"]
                       for r in summary["rows"])
    change_cost = fsum(x["elapsed_seconds"] for x in summary["support_episode_clocks"] if x["rule"] == "changed")
    initial_requests = {}
    for arm in plan["arms"]:
        entries = []
        for row in summary["rows"]:
            if row["arm"] != arm:
                continue
            sem = row["semantic"]
            if sem["route"] == "fallback":
                seen_folders.add(receipt_path(row))
                stamp = digest(archive / receipt_path(row) / "attempt-1.request.json")
                key = row["block"], row["position"]
                check(initial_requests.setdefault(key, stamp) == stamp, "first fallback request differs across arms")
            calls = records_for(archive, row, history) if all_complete else []
            for ident, *_ in calls:
                check(ident not in all_ids, "duplicate live model call")
                all_ids.add(ident)
            model_wait = fsum(c[1] for c in calls)
            check(model_wait <= row["elapsed_seconds"], "model wait exceeds episode wall clock")
            entries.append({"block": row["block"], "ok": sem["verified"], "edit": sem["edit_outcome"],
                            "fallback": sem["route"] == "fallback", "cache_hit": sem["cache_hit"],
                            "attempts": len(sem["attempts"]), "wall_seconds": row["capped_seconds"],
                            "api_wait": model_wait,
                            "prepare_seconds": fsum(e["elapsed_seconds"] for e in row["events"]
                                                     if e["operation"] == "prepare_public_schema"),
                            "sql_worker_calls": sum(e["operation"] == "execute" for e in row["events"])})
        def aggregate(rows):
            total = fsum(r["wall_seconds"] for r in rows)
            waiting = fsum(r["api_wait"] for r in rows)
            attempts = sum(r["attempts"] for r in rows)
            return {"verified": sum(r["ok"] for r in rows), "episodes": len(rows),
                    "edit_verified": sum(r["edit"] == "verified" for r in rows),
                    "edit_wrong_report": sum(r["edit"] == "wrong_report" for r in rows),
                    "edit_sql_failed": sum(r["edit"].startswith("sql_") for r in rows),
                    "edit_schema_rejected": sum(r["edit"] == "schema_rejected" for r in rows),
                    "cache_hits": sum(r["cache_hit"] for r in rows),
                    "fallback_entries": sum(r["fallback"] for r in rows), "model_attempts": attempts,
                    "prepare_seconds": fsum(r["prepare_seconds"] for r in rows),
                    "sql_worker_calls": sum(r["sql_worker_calls"] for r in rows),
                    "wall_seconds": total, "api_wait_seconds": waiting if all_complete else None,
                    "same_wait_seconds": total - waiting + attempts * wait if all_complete else None}
        total = aggregate(entries)
        total["wall_seconds_if_edit_arms_alone_reverify_source_changed"] = (
            total["wall_seconds"] + (0 if arm == "direct" else change_cost)
        )
        total["by_block"] = {b["id"]: aggregate([r for r in entries if r["block"] == b["id"]]) for b in plan["blocks"]}
        by_arm[arm] = total
    check({p.parent.relative_to(archive) for p in (archive / "fallback").glob("*/summary.json")} == seen_folders,
          "unused or missing fallback folders")
    return {"all_complete_and_uncapped": all_complete, "observed": by_arm, "same_wait_proxy_seconds": wait,
            "source_changed_support_seconds": change_cost, "live_calls_reconciled": len(all_ids) if all_complete else None,
            "first_fallback_requests_checked": len(initial_requests),
            "scope": "Use observed wall time alongside verified completion. Equal-wait repricing fixes routes and replies."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("freeze", "live", "replay", "score"))
    parser.add_argument("--frozen", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--reference", type=Path)
    args = parser.parse_args()
    try:
        if args.mode == "freeze":
            value = forecast()
            with args.frozen.open("x", encoding="utf-8") as fp:
                json.dump(value, fp, indent=2, allow_nan=False)
                fp.write("\n")
            print(value["preflight"])
        elif args.mode == "score":
            print(json.dumps(score(args.reference, args.frozen), indent=2, allow_nan=False))
        else:
            if not args.output or (args.mode == "replay") != bool(args.reference):
                parser.error("live and replay require a fresh output; replay also requires the live reference")
            run_trial(args.output, args.frozen, reference=args.reference)
    except Exception as exc:
        if args.mode == "live":
            print(f"Live trial stopped: {type(exc).__name__}. Check the saved run receipts.")
            return 1
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
