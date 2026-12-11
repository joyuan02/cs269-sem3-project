"""Offline calibration only. Never contacts a model or reads credentials."""
from __future__ import annotations

import argparse
import copy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import time

from engine import ExactCodeCache, Query, ToolSession, context_key
from fixtures import build_tasks, inventory_oracle, revenue_oracle
from reference_queries import build_reference


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def mutants(observation, reference):
    """Concrete wrong SQL, not forced failures in any experimental policy."""
    sql, params = reference.sql, reference.parameters
    report_kind = observation["request"]["report_kind"]
    if report_kind == "net_customer_revenue":
        yield "refunds_ignored", Query(sql.replace("COALESCE(r.refund_cents, 0)", "0"), params)
        yield "zero_customers_dropped", Query(sql.replace("LEFT JOIN net n", "JOIN net n"), params)
        yield "end_boundary_included", Query(sql.replace("ordered_at < :end", "ordered_at <= :end"), params)
        yield "pending_refunds_counted", Query(sql.replace("state = 'succeeded'", "state IN ('succeeded', 'pending')"), params)
        yield "raw_join_fanout", Query("""
          SELECT c.customer_id AS customer_id,
                 COALESCE(SUM(o.gross_cents - COALESCE(r.cents, 0)),0) AS net_cents
          FROM customers c LEFT JOIN orders o ON c.customer_id=o.customer_id
            AND o.state='paid' AND o.ordered_at>=:start AND o.ordered_at<:end
          LEFT JOIN refunds r ON o.order_id=r.order_id AND r.state='succeeded'
          GROUP BY c.customer_id ORDER BY c.customer_id
        """, params)
        changed = copy.deepcopy(observation)
        changed["request"]["rules"]["refund_time"] = "before_report_end"
        yield "wrong_refund_time_contract", build_reference(changed)
    else:
        yield "global_latest_instead_of_per_pair", Query(sql.replace("PARTITION BY sku, warehouse", "PARTITION BY 1"), params)
        yield "timestamp_tie_wrong_direction", Query(sql.replace("sequence DESC", "sequence ASC"), params)
        yield "cutoff_boundary_excluded", Query(sql.replace("observed_at <= :cutoff", "observed_at < :cutoff"), params)
        yield "leading_zeros_lost", Query(sql.replace("p.sku AS sku", "CAST(p.sku AS INTEGER) AS sku"), params)
        changed = copy.deepcopy(observation)
        changed["request"]["rules"]["metric"] = "available"
        available = build_reference(changed)
        # This one is scored on a changed-contract task by the caller below.
        yield "available_instead_of_on_hand", available


def run(output: Path):
    output.mkdir(parents=True, exist_ok=False)
    tasks = build_tasks(output / "databases")
    index = {task.case_id: task for task in tasks}
    references, controls, public_seeds = [], [], []
    for task in tasks:
        session = ToolSession(task)
        observation = session.inspect()
        query = build_reference(observation)
        verdict = session.verify(session.execute(query))
        if not verdict:
            raise AssertionError("SQL/Python oracle disagreement: " + task.case_id)
        references.append({"case_id": task.case_id, "family": task.family,
                           "stage": task.stage, "schema": task.schema_variant,
                           "contract": task.contract_variant, **session.summary()})
        if task.stage == "dev":
            public_seeds.append(observation)

    # Test behaviorally meaningful mutants on the base schema.
    for family in ("revenue", "inventory"):
        task = index[family + "_new_data"]
        observation = ToolSession(task).inspect()
        for name, wrong in mutants(observation, build_reference(observation)):
            session = ToolSession(task)
            rejected = not session.verify(session.execute(wrong))
            if not rejected:
                raise AssertionError("fixture failed to expose mutant: " + name)
            controls.append({"family": family, "mutant": name,
                             "rejected": rejected, "reason": "wrong_report"})

    # Use the original contract's query on the *same database* under a new one.
    # Compare causal scope errors without confounding schema or data changes.
    for family in ("revenue", "inventory"):
        changed = index[family + "_new_contract"]
        base_observation = ToolSession(index[family + "_new_data"]).inspect()
        session = ToolSession(changed)
        rejected = not session.verify(session.execute(build_reference(base_observation)))
        if not rejected:
            raise AssertionError("contract change is not observable: " + family)
        controls.append({"family": family, "mutant": "stale_contract_query",
                         "rejected": True, "reason": "wrong_report"})

    # A changed-quantity task exposes released/late reservations and clamping.
    changed = index["inventory_new_contract"]
    obs = ToolSession(changed).inspect()
    correct = build_reference(obs)
    for name, bad_sql in [
        ("released_at_cutoff_counted", correct.sql.replace("released_at > :cutoff", "released_at >= :cutoff")),
        ("future_reservations_counted", correct.sql.replace("created_at <= :cutoff", "1 = 1")),
        ("negative_availability_clamped", correct.sql.replace(
            "COALESCE(s.on_hand, 0) - COALESCE(r.reserved, 0) AS quantity",
            "MAX(0, COALESCE(s.on_hand, 0) - COALESCE(r.reserved, 0)) AS quantity")),
    ]:
        if bad_sql == correct.sql:
            raise AssertionError("mutation did not change SQL: " + name)
        session = ToolSession(changed)
        rejected = not session.verify(session.execute(Query(bad_sql, correct.parameters)))
        if not rejected:
            raise AssertionError("fixture failed to expose mutant: " + name)
        controls.append({"family": "inventory", "mutant": name,
                         "rejected": True, "reason": "wrong_report"})

    cache_results = []
    for family in ("revenue", "inventory"):
        cache = ExactCodeCache()
        seed = index[family + "_dev_seed"]
        session = ToolSession(seed)
        observation = session.inspect()
        query = build_reference(observation)
        assert session.verify(session.execute(query))
        cache.remember_verified(observation, query)
        for condition in ("dev_fresh", "new_data", "new_schema", "new_contract", "new_representation"):
            task = index[family + "_" + condition]
            session = ToolSession(task)
            observation = session.inspect()
            hit = cache.lookup(observation)
            verified = session.verify(session.execute(hit)) if hit is not None else None
            expected_hit = condition in {"dev_fresh", "new_data"}
            if (hit is not None) != expected_hit or (expected_hit and not verified):
                raise AssertionError("cache scope or fresh-data execution failed")
            cache_results.append({"case_id": task.case_id, "hit": hit is not None,
                                  "verified": verified})

        # Dates are bindable inputs, not cache identity. Check actual execution
        # under a different period/cutoff, rather than key equality alone.
        new_request = copy.deepcopy(seed.request)
        if family == "revenue":
            new_request["parameters"]["end"] = "2026-10-15T00:00:00"
            expected = revenue_oracle(seed.oracle_records, new_request)
        else:
            new_request["parameters"]["cutoff"] = "2026-10-20T12:00:00"
            expected = inventory_oracle(seed.oracle_records, new_request)
        rebound_task = replace(seed, request=new_request, expected_rows=expected)
        session = ToolSession(rebound_task)
        observation = session.inspect()
        hit = cache.lookup(observation)
        if hit is None or not session.verify(session.execute(hit)):
            raise AssertionError("parameterized cache failed current values")
        cache_results.append({"case_id": family + "_rebound_parameters", "hit": True,
                              "verified": True})

    sources = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
               for path in sorted(Path(__file__).parent.glob("*.py"))}
    result = {
        "kind": "offline_development_calibration",
        "model_calls": 0,
        "learned_adapters": 0,
        "reference_passed": len(references),
        "reference_total": len(tasks),
        "mutants_rejected": len(controls),
        "references": references,
        "wrong_query_controls": controls,
        "exact_code_cache_controls": cache_results,
        "source_sha256": sources,
        "limitations": [
            "All cases and reference programs are developer-visible.",
            "No generated query, learned adapter, synthesis cost, or model latency has been measured.",
            "Offline SQLite timings are calibration records, not evidence of agent speedup.",
            "Only build_query is designated for compilation; boundary discovery is not tested.",
        ],
    }
    write_json(output / "result.json", result)
    (output / "public_seed_observations.jsonl").write_text(
        "".join(json.dumps(obs, ensure_ascii=False) + "\n" for obs in public_seeds), encoding="utf-8"
    )
    print(json.dumps({"reference_passed": len(references), "reference_total": len(tasks),
                      "mutants_rejected": len(controls), "cache_checks": len(cache_results),
                      "model_calls": 0, "output": str(output)}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    run(parser.parse_args().output)
