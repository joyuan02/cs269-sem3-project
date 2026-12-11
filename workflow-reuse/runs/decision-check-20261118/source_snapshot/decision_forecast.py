"""Estimate the value of updating from telemetry available before the first update.

The modeled deployment samples with replacement from the twelve documented
contexts. Candidate success on all four eligible contexts is an assumption.
The projections are time proxies, not observed costs on the upcoming stream.
"""

from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
from statistics import mean


ROOT = Path(__file__).resolve().parent
FAMILIES = {"revenue": "net_customer_revenue", "inventory": "inventory_at_cutoff"}
LAYOUTS = {"v2": "new_schema", "v3": "new_representation"}


def _seconds(value):
    if not isinstance(value, (int, float)) or not isfinite(value) or value <= 0:
        raise ValueError("historical duration is missing or invalid")
    return value


def make_forecast(horizon=12):
    if type(horizon) is not int or horizon < 0:
        raise ValueError("the number of future requests must be a nonnegative integer")
    fingerprints = {}

    def read_evidence(relative):
        raw = (ROOT / relative).read_bytes()
        fingerprints[relative] = sha256(raw).hexdigest()
        return json.loads(raw)

    initial = read_evidence("runs/builder-dev-20261118/summary.json")
    calls, regressions = initial["calls"], initial["regression_runs"]
    if (initial["status"] != "frozen" or len(regressions) != 1 or len(calls) != 1
            or calls[0]["status"] != "completed" or calls[0]["transport"]["api_request_attempts"] != 1
            or regressions[0]["candidate_sha256"] != initial["frozen_candidate_sha256"]):
        raise ValueError("expected the witnessed single-call initial build")
    synth_cost = _seconds(calls[0]["transport"]["call_elapsed_seconds"])
    diagnoses = {r["task"]: r for r in initial["diagnosis"]}
    successful_checks = list(regressions[0]["cases"])
    if {r["task"] for r in successful_checks} != {
            f"{family}_dev_{suffix}" for family in FAMILIES for suffix in ("seed", "fresh")
    } or len(successful_checks) != 4:
        raise ValueError("initial regression bank differs")
    successful_checks.extend(diagnoses[f"{family}_new_contract"] for family in FAMILIES)
    if any(r["status"] != "verified" or not r["measurement"]["witness_found"] for r in successful_checks):
        raise ValueError("expected six prior incumbent witnesses")
    successful_durations = [_seconds(r["measurement"]["elapsed_seconds"]) for r in successful_checks]
    decline_durations = []
    cells = []
    for layout, suffix in LAYOUTS.items():
        for family, report_kind in FAMILIES.items():
            name = f"{family}_{suffix}"
            old = diagnoses[name]
            acquired = read_evidence(f"runs/update-dev-20261118/enrollment/{name}/summary.json")
            if (old["status"] != "declined" or old["measurement"]["witness_found"]
                    or acquired["task_id"] != name or acquired["report_kind"] != report_kind
                    or acquired["snapshot_sha256"] != old["snapshot_sha256"] or not acquired["witness_found"]
                    or acquired["fatal_infrastructure_or_api"] or len(acquired["attempts"]) != 1
                    or acquired["attempts"][0]["status"] != "verified"
                    or acquired["attempts"][0]["transport"]["api_request_attempts"] != 1):
                raise ValueError(f"expected prior refusal and independently acquired witness for {name}")
            decline = _seconds(old["measurement"]["elapsed_seconds"])
            dynamic = _seconds(acquired["time_to_witness_seconds"])
            direct = _seconds(diagnoses[f"{family}_new_contract"]["measurement"]["time_to_witness_seconds"])
            decline_durations.append(decline)
            cells.append({"family": family, "layout": layout, "rule": "changed",
                          "base_rule_decline_seconds": decline, "base_rule_dynamic_witness_seconds": dynamic,
                          "original_layout_changed_rule_direct_seconds": direct,
                          "seconds_saved_if_success": decline + dynamic - direct})

    # Predict the one-candidate update specified by the protocol. The incumbent
    # runs six previously passing checks and four previously declined checks.
    # A successful candidate is assumed to pass all ten; price each pass at
    # the previous program's mean successful regression/diagnostic duration.
    incumbent_cost = sum(successful_durations) + sum(decline_durations)
    candidate_cost = 10 * mean(successful_durations)
    update_cost = synth_cost + incumbent_cost + candidate_cost
    gains = [c["seconds_saved_if_success"] for c in cells]
    all_four = sum(gains)
    # A context can save one call on its first appearance. Successful queries
    # remain cached independently thereafter. Linearity of expectation suffices.
    probability = 1 - (11 / 12) ** horizon
    expected = probability * all_four
    return {"horizon": horizon, "context_count": 12, "candidate_success_assumption": "all_four",
            "workload": "independent uniform draws with replacement over 12 known contexts",
            "cells": cells, "all_four_seconds": all_four, "appearance_probability": probability,
            "max_projected_saving_at_horizon_seconds": sum(sorted(
                (g for g in gains if g > 0), reverse=True)[:min(horizon, 4)]),
            "expected_distinct_eligible_contexts": 4 * probability, "expected_seconds_saved": expected,
            "synthesis_proxy_seconds": synth_cost, "incumbent_validation_proxy_seconds": incumbent_cost,
            "candidate_validation_proxy_seconds": candidate_cost, "update_cost_proxy_seconds": update_cost,
            "choice": "updated" if expected > update_cost else "initial", "evidence_sha256": fingerprints}
