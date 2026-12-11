"""Separate observed SQL request waits from other costs on a completed transfer trial."""

import argparse
from datetime import datetime
from hashlib import sha256
from itertools import combinations
import json
from math import fsum, isclose, isfinite
from pathlib import Path
from statistics import median
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from audit_sql_latency_regime import audit
from repro.transfer_archive import semantics
from repro.transfer_trial import ARMS, BUDGET, PLAN, PLAN_HASH, summarize


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_bytes())


def historical_waits():
    path = ROOT / "runs/regime-audit-20261118/sql-latency.json"
    history = read(path)
    require(history == audit() and history["overall"]["count"] == 42, "historical SQL waits changed")
    ids = set()
    waits = []
    for call in history["calls"]:
        receipt = read(ROOT / call["source"])
        t = receipt["transport"]
        ids.add((t["request_id"], receipt["metadata"]["id"]))
        waits.append(t["call_elapsed_seconds"])
    require(len(ids) == len(waits) == 42 and median(waits) == history["overall"]["median_seconds"],
            "historical median or provider request identities differ")
    return history, ids, sha256(path.read_bytes()).hexdigest()


def fallback_waits(folder, row, history):
    summary = read(folder / "summary.json")
    cfg = read(folder / "config.json")
    attempts = summary["attempts"]
    statuses = row["semantic"]["attempts"]
    require(summary["fatal"] is None and summary["verified"] is True
            and 1 <= len(attempts) == len(statuses) <= cfg["max_attempts"]
            and statuses == [a["status"] for a in attempts] and statuses[-1] == "verified"
            and all(s in {"invalid_output", "sql_execution_failed", "verifier_rejected"} for s in statuses[:-1]),
            f"incomplete fallback at {folder.name}")
    require(cfg["model"] == history["model"] and cfg["effort"] == history["effort"]
            and cfg["automatic_transport_retries"] == 0, "different SQL configuration or hidden retries")
    expected = {f"attempt-{n}.result.json" for n in range(1, len(attempts) + 1)}
    require({p.name for p in folder.glob("attempt-*.result.json")} == expected
            and {p.name.replace(".request.", ".result.") for p in folder.glob("attempt-*.request.json")} == expected,
            f"fallback files differ from the attempt ledger: {folder.name}")
    calls = []
    for n, copy in enumerate(attempts, 1):
        path = folder / f"attempt-{n}.result.json"
        a = read(path)
        req = read(folder / f"attempt-{n}.request.json")
        t, metadata = a["transport"], a["metadata"]
        require(a == copy and a["attempt"] == n and a["call_count"] == t["api_request_attempts"] == 1
                and t["http_status"] == 200 and t["transport_status"] == "response_received"
                and a["invocation_status"] == metadata["status"] == "completed"
                and req["model"] == metadata["model"] == cfg["model"] and req["reasoning"]["effort"] == cfg["effort"],
                f"unreconciled SQL request: {folder.name}/{path.name}")
        require(datetime.fromisoformat(t["started_at_utc"]) > datetime.fromisoformat(history["last_finished_at_utc"]),
                "historical service sample did not predate this SQL request")
        wait, limit = t["call_elapsed_seconds"], t["requested_timeout_seconds"]
        require(isfinite(wait) and isfinite(limit) and 0 < wait < limit <= cfg["request_limit_seconds"],
                "observed wait outside its request budget")
        rid, sid = t["request_id"], metadata["id"]
        require(isinstance(rid, str) and rid.startswith("req_") and isinstance(sid, str) and sid.startswith("resp_"),
                "missing live provider identity")
        calls.append(((rid, sid), wait, limit, sha256(path.read_bytes()).hexdigest()))
    return calls


def crossing(name_a, name_b, arms, bounds, diagnosis):
    a, b = (arms[k] for k in (name_a, name_b))
    slope = a["sql_calls"] - b["sql_calls"]
    intercept = a["fixed_cost_for_repricing_seconds"] - b["fixed_cost_for_repricing_seconds"]
    if name_a == "edit":
        intercept += diagnosis
    if name_b == "edit":
        intercept -= diagnosis
    upper = min(bounds.get(name_a, float("inf")), bounds.get(name_b, float("inf")))
    value = {"arms": [name_a, name_b], "call_count_difference_first_minus_second": slope,
             "fixed_cost_difference_first_minus_second_seconds": intercept,
             "valid_common_wait_upper_exclusive_seconds": upper if isfinite(upper) else None}
    if slope == 0:
        value.update(equal_wait_seconds=None, valid_finite_crossing=False,
                     outcome="equal_at_every_wait" if intercept == 0 else "parallel_costs_no_crossing")
    else:
        limit = -intercept / slope
        value.update(equal_wait_seconds=limit, valid_finite_crossing=0 <= limit < upper,
                     lower_cost_above_crossing=name_b if slope > 0 else name_a)
    return value


def analyze_live(directory: Path):
    directory = Path(directory).resolve()
    summary = read(directory / "summary.json")
    require(summary["status"] == "completed", "costs require a completed trial")
    if summary["mode"] in {"historical", "replay"}:
        return {"mode": summary["mode"], "status": "live_query_waits_unavailable",
                "reason": "Replaying saved SQL or model replies does not measure provider waiting. "
                          "Live time rankings and common-wait break-even values are unavailable from this run."}
    require(summary["mode"] == "live", "unsupported trial mode")
    plan = read(PLAN)
    require(sha256(PLAN.read_bytes()).hexdigest() == summary["plan_sha256"] == PLAN_HASH, "unexpected trial plan")
    order = [(i, c, s, a) for i, (c, s, arms) in enumerate(plan["stream"], 1) for a in arms]
    semantics(summary, order, BUDGET)
    rows, setup, totals = summary["rows"], summary["setup"], summary["totals"]
    require(totals == summarize(rows, setup), "cost or count differs from the trial ledger")
    update = read(ROOT / "runs/update-dev-20261118/summary.json")
    diagnosis = setup["diagnoses_if_acquired_seconds"]
    require(setup["arm_seconds"]["initial"] == 0 and setup["arm_seconds"]["updated"] == update["update_seconds"]
            and all(isfinite(v) and v >= 0 for v in setup["arm_seconds"].values())
            and 0 < diagnosis == fsum(setup["edit_input_evidence"]["diagnostic_witness_seconds_by_family"].values()),
            "invalid initial, edit, update, or diagnostic charge")
    history, previous_ids, history_hash = historical_waits()
    old_requests, old_replies = ({p[i] for p in previous_ids} for i in (0, 1))
    requests, replies, used_dirs = set(), set(), set()
    arm_waits = {a: [] for a in ARMS}
    bounds, receipts = {}, {}
    for row in rows:
        s, arm = row["semantic"], row["arm"]
        elapsed = row["elapsed_seconds"]
        require(s["verified"] is True and s["report_sha256"] == row["oracle_sha256"]
                and s["historical_fallback_receipt"] is None and 0 < elapsed == row["capped_seconds"] < BUDGET,
                "live reports must be verified under the uncapped deadline")
        if s["route"] != "fallback":
            require(not s["attempts"], "unexpected attempt outside fallback")
            continue
        folder = directory / "fallback" / f"{row['position']:02d}-{arm}"
        used_dirs.add(folder.name)
        calls = fallback_waits(folder, row, history)
        for n, ((rid, sid), wait, limit, fingerprint) in enumerate(calls, 1):
            require(rid not in requests and rid not in old_requests and sid not in replies and sid not in old_replies,
                    "a live provider request/reply is charged twice or overlaps the historical sample")
            requests.add(rid)
            replies.add(sid)
            receipts[f"fallback/{folder.name}/attempt-{n}.result.json"] = fingerprint
            arm_waits[arm].append(wait)
        other = elapsed - fsum(c[1] for c in calls)
        require(other >= 0, "SQL waits exceed the episode clock")
        upper = min(min(c[2] for c in calls), (BUDGET - other) / len(calls))
        bounds[arm] = min(bounds.get(arm, float("inf")), upper)
    require({p.name for p in (directory / "fallback").glob("*") if p.is_dir()} == used_dirs,
            "missing or extra live fallback directories")
    require(len(requests) == summary["new_sql_api_calls"], "unique provider calls differ from the experiment ledger")
    reference = history["overall"]["median_seconds"]
    arms = {}
    for arm in ARMS:
        t, waits = totals[arm], arm_waits[arm]
        require(len(waits) == t["fallback_attempts"], "SQL receipt count differs from arm ledger")
        w = fsum(waits)
        other = t["task_seconds"] - w
        fixed = other + t["setup_seconds"]
        require(isclose(fixed + w, t["decision_seconds"], abs_tol=1e-8), "arm time decomposition failed")
        upper = bounds.get(arm, float("inf"))
        feasible = reference < upper
        arms[arm] = {"verified_reports": t["reports_verified"], "sql_calls": len(waits),
                     "observed_decision_seconds": t["decision_seconds"], "observed_sql_wait_seconds": w,
                     "episode_seconds_excluding_sql_wait": other, "setup_seconds_charged": t["setup_seconds"],
                     "fixed_cost_for_repricing_seconds": fixed, "historical_median_within_deadlines": feasible,
                     "at_historical_median_seconds": fixed + len(waits) * reference if feasible else None}
    edit = arms["edit"]

    def pairs(extra):
        return [crossing(a, b, arms, bounds, extra) for a, b in combinations(ARMS, 2)]

    return {"mode": "live", "status": "verified", "all_reports_verified_and_uncapped": True,
            "trial_summary_sha256": sha256((directory / "summary.json").read_bytes()).hexdigest(),
            "registered_plan_sha256": PLAN_HASH,
            "historical_sql_waits": {"count": 42, "median_seconds": reference, "artifact_sha256": history_hash,
                                     "distinct_from_live_provider_requests": True},
            "arms": arms, "common_wait_crossings": pairs(0),
            "edit_if_diagnoses_charged": {"additional_seconds": diagnosis,
                 "observed_decision_seconds": edit["observed_decision_seconds"] + diagnosis,
                 "at_historical_median_seconds": (edit["at_historical_median_seconds"] + diagnosis
                                                  if edit["historical_median_within_deadlines"] else None),
                 "common_wait_crossings": pairs(diagnosis)},
            "live_result_sha256": receipts,
            "scope": "Fixed realized routes, successful reports, attempts and non-wait clocks. Reprice each live "
                     "downstream SQL request at a common wait. Keep the earlier update's synthesis and validation "
                     "charge fixed. Eligible waits stay below each original request timeout and episode deadline. "
                     "Historical waits precede this trial and need not be statistically independent."}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    path = args.output.resolve()
    if path.exists() or path.suffix != ".json" or path.is_relative_to(args.run_dir.resolve()):
        parser.error("choose a fresh JSON output outside the original trial")
    result = analyze_live(args.run_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as fp:
        json.dump(result, fp, indent=2, allow_nan=False)
        fp.write("\n")
