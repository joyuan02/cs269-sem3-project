"""Fixed-trace latency sensitivity for the completed Step 8 version comparison."""

from math import fsum, isclose, isfinite

from run_builder_pilot import read
from run_dynamic_pilot import ROOT, digest


def _receipt(record):
    transport = record["transport"]
    wait = transport["call_elapsed_seconds"]
    timeout = transport["requested_timeout_seconds"]
    if (transport["api_request_attempts"] != 1 or transport["http_status"] != 200
            or not isfinite(wait) or not 0 < wait < timeout or timeout != 80.0):
        raise ValueError("expected one successful model call within its 80-second request limit")
    return {"observed_wait_seconds": wait, "timeout_seconds": timeout}


def _scenario(fallback, synthesis, gap, slow_update):
    # The retained program makes all downstream calls. Updating makes one synthesis call.
    synthesis_calls_affected = int(slow_update)
    effective_calls = len(fallback) - synthesis_calls_affected
    extra = gap / effective_calls
    fallback_waits = [r["observed_wait_seconds"] + extra for r in fallback]
    synthesis_wait = synthesis["observed_wait_seconds"] + extra * synthesis_calls_affected
    request_headroom = min([r["timeout_seconds"] - wait for r, wait in zip(fallback, fallback_waits, strict=True)]
                           + [synthesis["timeout_seconds"] - synthesis_wait])
    task_headroom = min(r["task_budget_seconds"] - r["observed_episode_seconds"] - extra for r in fallback)
    if min(extra, request_headroom, task_headroom) <= 0:
        raise ValueError("break-even is outside the fixed-trace delay and deadline regime")
    return {
        "downstream_calls_delayed": len(fallback), "update_calls_delayed": synthesis_calls_affected,
        "extra_seconds_per_call_at_break_even": extra,
        "mean_fallback_wait_at_break_even_seconds": fsum(fallback_waits) / len(fallback_waits),
        "slowest_fallback_wait_at_break_even_seconds": max(fallback_waits),
        "synthesis_wait_at_break_even_seconds": synthesis_wait,
        "minimum_request_timeout_headroom_seconds": request_headroom,
        "minimum_affected_task_budget_headroom_seconds": task_headroom,
    }


def historical_sensitivity():
    """Read audited Step 8 receipts and reprice additive waiting on unchanged query paths."""
    trial = ROOT / "runs/version-trial-20261118"
    update_path = ROOT / "runs/update-dev-20261118/summary.json"
    sources = [trial / name for name in ("config.json", "summary.json", "audit.json")]
    sources.append(update_path)
    config, result, audit, update = map(read, sources)
    if (result["status"] != "completed" or audit["status"] != "verified" or audit["cases"] != 24
            or audit["receipt_model_calls"] != {"initial": 4, "updated": 0}
            or config["builder_sha256"] != update["promoted"]["sha256"]
            or config["update_seconds"] != update["update_seconds"]):
        raise ValueError("Step 8 provenance differs from the audited trial")
    totals = result["totals"]
    times = {}
    for arm, calls in audit["receipt_model_calls"].items():
        rows = [r for r in result["rows"] if r["arm"] == arm]
        if (len(rows) != 24 or not all(r["verified"] and r["measurement"]["budget_seconds"] == 180.0 for r in rows)
                or sum(r["api_calls"] for r in rows) != calls or totals[arm]["api_calls"] != calls):
            raise ValueError("version outcomes or model attempts changed")
        times[arm] = fsum(r["measurement"]["capped_solve_seconds"] + r["cache_maintenance_seconds"] for r in rows)
        if not isclose(times[arm], totals[arm]["evaluation_seconds"], rel_tol=0, abs_tol=1e-7):
            raise ValueError("episode clocks do not reproduce the solve ledger")
    fallback = []
    for row in result["rows"]:
        if row["route"] != "dynamic":
            continue
        case = row["case"]
        if row["arm"] != "initial" or row["api_calls"] != 1 or case != f"task_{row['index']:02d}":
            raise ValueError("unexpected model fallback in the archived trace")
        folder = trial / "initial/fallback" / (case + "__mapped_builder")
        path = folder / "attempt-1.result.json"
        if list(folder.glob("attempt-*.result.json")) != [path]:
            raise ValueError("expected a single attempt receipt per fallback")
        record = read(path)
        if record["attempt"] != 1 or record["status"] != "verified":
            raise ValueError("expected a verified first attempt")
        sources.append(path)
        fallback.append(dict(_receipt(record), case=case, source=path.relative_to(ROOT).as_posix(),
                             observed_episode_seconds=row["measurement"]["elapsed_seconds"],
                             task_budget_seconds=row["measurement"]["budget_seconds"]))
    if [r["case"] for r in fallback] != audit["additional_direct_coverage_cases"] or len(fallback) != 4:
        raise ValueError("receipt paths disagree with independently audited coverage")
    if len(update["synthesis"]) != 1 or update["synthesis"][0]["status"] != "completed":
        raise ValueError("expected one completed synthesis call")
    synthesis = dict(_receipt(update["synthesis"][0]), source=update_path.relative_to(ROOT).as_posix())
    savings = times["initial"] - times["updated"]
    gap = update["update_seconds"] - savings
    if not isclose(gap, result["cumulative"][-1]["updated_minus_initial_seconds"], rel_tol=0, abs_tol=1e-7):
        raise ValueError("paired cumulative ledger differs from the observed decision gap")
    return {
        "scope": "post-hoc additive delay on the Step 8 trace; fixed outcomes, routes and non-request timings",
        "observed": {"solve_seconds": times, "update_seconds": update["update_seconds"],
                     "solve_savings_seconds": savings, "update_minus_keep_seconds": gap,
                     "mean_fallback_wait_seconds": fsum(r["observed_wait_seconds"] for r in fallback) / len(fallback)},
        "scenarios": {"fallback_only": _scenario(fallback, synthesis, gap, False),
                      "all_model_calls": _scenario(fallback, synthesis, gap, True)},
        "receipts": {"fallback": fallback, "synthesis": synthesis},
        "source_sha256": {p.relative_to(ROOT).as_posix(): digest(p) for p in sources},
    }
