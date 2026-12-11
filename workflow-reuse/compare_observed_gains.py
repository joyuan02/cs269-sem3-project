"""Reconcile once-per-context savings from the two paired deployment trials."""

import argparse
from math import isclose
from pathlib import Path

from run_builder_pilot import read
from run_dynamic_pilot import ROOT, digest, save


def compare():
    cells = {(f, layout): [] for f in ("revenue", "inventory") for layout in ("v2", "v3")}
    inputs, by_trial = {}, {}
    for trial in ("version-trial-20261118", "decision-check-20261118"):
        path = ROOT / "runs" / trial
        summary, audit = read(path / "summary.json"), read(path / "audit.json")
        if summary["status"] != "completed" or audit["status"] != "verified":
            raise ValueError("only fully audited paired runs may enter this comparison")
        expected = set(audit.get("additional_direct_coverage_cases", audit.get("additional_coverage_cases", [])))
        pairs = [p for p in summary["pairs"] if p["additional_direct_coverage"]]
        if {p["case"] for p in pairs} != expected:
            raise ValueError("coverage differs from the independent replay")
        seen = set()
        for p in pairs:
            cell = p["family"], p["layout"]
            if (cell in seen or p["rule"] != "changed" or p["bucket"] != "uncovered_first"
                    or not p["initial_verified"] or not p["updated_verified"] or p["calls_saved"] != 1):
                raise ValueError("expected a single first-appearance fallback per additional context")
            cells[cell].append({"trial": trial, "case": p["case"], "seconds_saved": p["seconds_saved"]})
            seen.add(cell)
        budget = summary["totals"]["updated"]["incremental_update_seconds"]
        time_saved = sum(p["seconds_saved"] for p in summary["pairs"])
        if not isclose(budget - time_saved, summary["cumulative"][-1]["updated_minus_initial_seconds"]):
            raise ValueError("per-task savings do not match the decision ledger")
        by_trial[trial] = {"pairs": len(summary["pairs"]), "additional_contexts": len(pairs),
                           "observed_runtime_savings_seconds": time_saved, "update_seconds": budget}
        inputs.update({f"{trial}/{name}": digest(path / name) for name in ("audit.json", "summary.json")})
    if not all(cells.values()):
        raise ValueError("missing an eligible context")
    maxima = [max(r["seconds_saved"] for r in rows) for rows in cells.values()]
    return {"trials": by_trial, "input_sha256": inputs,
            "distinct_contexts": [{"family": family, "layout": layout, "observations": rows}
                                  for (family, layout), rows in cells.items()],
            "sum_of_per_context_observed_maxima_seconds": sum(maxima),
            "interpretation": "Retrospective sum across the two trials, counting each eligible context once. "
                              "It is neither a realized task stream nor a bound on future latencies; it omits other pairs."}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    dest = parser.parse_args().output.resolve()
    if dest.exists() or not dest.is_relative_to(ROOT / "runs") or dest.suffix != ".json":
        parser.error("use a fresh JSON path under runs")
    result = compare()
    save(dest, result)
    print(result["sum_of_per_context_observed_maxima_seconds"])
