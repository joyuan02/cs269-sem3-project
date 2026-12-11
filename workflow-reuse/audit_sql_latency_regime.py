"""Audit measured model waiting times for SQL generation in seven archived runs."""

import argparse
from math import isfinite
from pathlib import Path
import json
from statistics import mean, median

from decision_sensitivity import historical_sensitivity
from run_dynamic_pilot import ROOT, digest


RUNS = ("dynamic-dev-20261118", "update-dev-20261118", "rename-dev-20261118",
        "mapped-dev-20261118", "transfer-stream-20261118",
        "version-trial-20261118", "decision-check-20261118")
MODEL = "gpt-6.1-sol"
EFFORT = "low"


def demand(condition, message):
    if not condition:
        raise ValueError(message)


def stats(values):
    return {"count": len(values), "minimum_seconds": min(values), "maximum_seconds": max(values),
            "mean_seconds": mean(values), "median_seconds": median(values)}


def logged_count(run, summary):
    if run in ("dynamic-dev-20261118", "rename-dev-20261118"):
        return summary["api_calls"]
    count = sum(row["api_calls"] for row in summary["totals"].values())
    if run == "update-dev-20261118":
        count += sum(a["transport"]["api_request_attempts"] for row in summary["enrollment"] for a in row["attempts"])
    return count


def audit():
    hashes = {}

    def read(path):
        hashes[path.relative_to(ROOT).as_posix()] = digest(path)
        return json.loads(path.read_bytes())

    all_calls = {}
    request_ids, response_ids = {}, {}
    groups = {}
    aliases = []
    for name in RUNS:
        directory = ROOT / "runs" / name
        config, summary = (read(directory / f"{f}.json") for f in ("config", "summary"))
        demand(config["model"] == MODEL and config["effort"] == EFFORT, f"unexpected run configuration in {name}")
        if name == "dynamic-dev-20261118":
            demand(summary["tasks_finished"] == summary["tasks_planned"] == summary["verified"]
                   and not summary["stopped_on_infrastructure_or_api_failure"], "incomplete dynamic run")
        else:
            demand(summary["status"] == "completed", f"incomplete run {name}")
        received = sorted(directory.rglob("attempt-*.result.json"))
        sent = {f.with_name(f.name.replace(".request.", ".result.")) for f in directory.rglob("attempt-*.request.json")}
        demand(set(received) == sent, f"unmatched request/response files in {name}")
        local = {}
        for file in received:
            reqfile = file.with_name(file.name.replace(".result.", ".request."))
            req, result = read(reqfile), read(file)
            transport, metadata = result["transport"], result["metadata"]
            demand(file.name == "attempt-1.result.json" and result["attempt"] == 1 and result["status"] == "verified"
                   and transport["api_request_attempts"] == 1 and transport["http_status"] == 200
                   and transport["transport_status"] == "response_received" and metadata["status"] == "completed",
                   f"unverified, failed, or retried request in {file}")
            demand(req["model"] == metadata["model"] == MODEL and req["reasoning"]["effort"] == EFFORT
                   and req["instructions"].startswith("Write exactly one read-only SQLite SELECT query")
                   and bool(result["query"]["sql"]), f"unexpected generation task in {reqfile}")
            rid, sid = transport["request_id"], metadata["id"]
            demand(isinstance(rid, str) and rid.startswith("req_") and isinstance(sid, str) and sid.startswith("resp_"),
                   f"missing provider identifiers in {file}")
            pair = (rid, sid)
            demand(request_ids.setdefault(rid, pair) == response_ids.setdefault(sid, pair) == pair,
                   f"provider request/response identifiers conflict in {file}")
            wait = transport["call_elapsed_seconds"]
            demand(isfinite(wait) and 0 < wait <= transport["requested_timeout_seconds"], f"invalid wait in {file}")
            path = file.relative_to(ROOT).as_posix()
            record = {"run": name, "source": path, "wait_seconds": wait,
                      "started_at_utc": transport["started_at_utc"], "finished_at_utc": transport["finished_at_utc"]}
            if pair in all_calls:
                original = all_calls[pair]
                original_req = original["source"].replace(".result.", ".request.")
                demand(hashes[path] == hashes[original["source"]] and
                       digest(reqfile) == hashes[original_req], f"duplicate ID pair with differing content in {file}")
                aliases.append({"source": path, "same_as": original["source"]})
            else:
                all_calls[pair] = record
            local[pair] = record
        demand(len(local) == logged_count(name, summary), f"receipt count differs from task ledger in {name}")
        groups[name] = dict(stats([r["wait_seconds"] for r in local.values()]), receipt_files=len(received))
    calls = list(all_calls.values())
    sensitivity = historical_sensitivity()
    thresholds = {}
    for scenario, data in sensitivity["scenarios"].items():
        limit = data["mean_fallback_wait_at_break_even_seconds"]
        thresholds[scenario] = {"historical_comparison": "version-trial-20261118", "threshold_mean_seconds": limit,
                                "extra_seconds_per_call": data["extra_seconds_per_call_at_break_even"],
                                "sample_calls_at_or_above_that_wait": sum(r["wait_seconds"] >= limit for r in calls),
                                "sample_group_means_at_or_above_threshold": sum(g["mean_seconds"] >= limit
                                                                               for g in groups.values())}
    return {"scope": "archived SQL-generation model calls; excludes program synthesis, local worker time and verification",
            "interpretation": "Step 8 thresholds are counterfactual mean waits holding its outcomes and other timings fixed. "
                              "Archived calls overlap in tasks and configuration and do not estimate independent service regimes.",
            "model": MODEL, "effort": EFFORT, "all_first_attempt_verified": True,
            "first_started_at_utc": min(r["started_at_utc"] for r in calls),
            "last_finished_at_utc": max(r["finished_at_utc"] for r in calls),
            "overall": stats([r["wait_seconds"] for r in calls]), "by_run": groups, "calls": calls,
            "duplicate_receipt_aliases": aliases, "thresholds": thresholds,
            "source_sha256": hashes | sensitivity["source_sha256"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    path = parser.parse_args().output.resolve()
    if any(path.is_relative_to(ROOT / "runs" / name) for name in RUNS):
        parser.error("choose a fresh output outside the seven archived runs")
    report = audit()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")
    print(report["overall"])


if __name__ == "__main__":
    main()
