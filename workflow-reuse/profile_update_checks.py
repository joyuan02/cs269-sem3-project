"""Measure serial and four-worker validation of both archived programs on the full update bank."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from fixtures import build_tasks
from isolated_sql import preflight_image
from run_builder_pilot import checked_history, evaluate, read
from run_dynamic_pilot import ROOT, TASKS, digest, save
from run_update_pilot import ENROLL, INITIAL_RUN, PROTECTED, make_cache


UPDATE = ROOT / "runs/update-dev-20261118"
BANK = TASKS + ENROLL + PROTECTED
BLOCKS = ((1, 4), (4, 1))


def stable_bytes(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")


def check_projection(row):
    if row["status"] not in {"declined", "verified"}:
        raise ValueError(f"validation failed on {row['task']}: {row['status']}")
    builder = row["builder"]
    witnessed = row["measurement"]["witness_found"]
    if witnessed != (row["status"] == "verified") or witnessed != (builder["kind"] == "ok"):
        raise ValueError("inconsistent program and oracle result")
    return {"case": row["task"], "snapshot_sha256": row["snapshot_sha256"], "cache_hit": row["cache_hit"],
            "status": row["status"], "kind": builder["kind"], "sql": builder.get("sql"),
            "parameters": builder.get("parameters"), "report": row.get("report"), "witness": witnessed}


def time_bank(tasks, program, cache, expected, workers):
    def run_one(case):
        started = perf_counter()
        row = evaluate(tasks[case], program, cache)
        return perf_counter() - started, row

    start = perf_counter()
    if workers == 1:
        results = [run_one(case) for case in BANK]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(run_one, BANK))
    duration = perf_counter() - start
    receipts = []
    for case, (individual, row) in zip(BANK, results, strict=True):
        actual = stable_bytes(check_projection(row))
        if actual != stable_bytes(check_projection(expected[case])):
            raise ValueError(f"status, query, bindings, report or snapshot differs for {case}")
        receipts.append({"case": case, "elapsed_seconds": individual, "status": row["status"],
                         "verified_output_and_snapshot_sha256": sha256(actual).hexdigest(),
                         "snapshot_sha256": row["snapshot_sha256"]})
    return {"wall_seconds": duration, "sum_individual_check_seconds": sum(r["elapsed_seconds"] for r in receipts),
            "status_counts": Counter(r["status"] for r in receipts), "checked_against_archive": receipts}


def model(old, new, synth):
    return {"modeled_serial_stages_seconds": old + synth + new,
            "modeled_overlap_of_incumbent_and_synthesis_seconds": max(old, synth) + new}


def profile(output):
    first = read(INITIAL_RUN / "summary.json")
    old_cfg = read(UPDATE / "config.json")
    original = read(UPDATE / "summary.json")
    worker = preflight_image()
    if worker != old_cfg["worker_image"]:
        raise ValueError("validation worker differs from original")
    local = {ROOT / name: value for name, value in old_cfg["sources_sha256"].items() if name in {
        "builder_worker.py", "sqlite_worker.py", "isolated_sql.py", "isolated_builder.py", "fixtures.py",
        "run_update_pilot.py", "run_builder_pilot.py", "engine.py", "run_dynamic_pilot.py"}}
    old = INITIAL_RUN / first["frozen_candidate"]
    new = UPDATE / original["promoted"]["path"]
    if old_cfg["incumbent_sha256"] != first["frozen_candidate_sha256"]:
        raise ValueError("original update used another incumbent")
    local.update({old: old_cfg["incumbent_sha256"], UPDATE / "incumbent.py": old_cfg["incumbent_sha256"],
                  new: original["promoted"]["sha256"]})
    sources = {"initial": old.read_bytes().decode("utf-8"), "updated": new.read_bytes().decode("utf-8")}
    expected = {"initial": read(UPDATE / "incumbent_regression.json"),
                "updated": read(UPDATE / "update-regression-1.json")}
    if (any(tuple(tasks) != BANK for tasks in expected.values()) or
            sorted(original["promoted"]["expanded_contexts"]) != sorted(n for n in ENROLL if
                expected["initial"][n]["status"] == "declined" and expected["updated"][n]["status"] == "verified")):
        raise ValueError("the archived update bank or promotion decision changed")
    for program in expected.values():
        for row in program.values():
            check_projection(row)
    first_calls, revision_calls = first["calls"], original["synthesis"]
    if (len(first_calls) != 1 or len(revision_calls) != 1 or
            any(call["status"] != "completed" or call["transport"]["api_request_attempts"] != 1
                for call in [first_calls[0], revision_calls[0]])):
        raise ValueError("expected exactly one successful recorded synthesis for each version")
    forecast = first_calls[0]["transport"]["call_elapsed_seconds"]
    observed = revision_calls[0]["transport"]["call_elapsed_seconds"]
    evidence = [UPDATE / n for n in ("config.json", "summary.json", "incumbent_regression.json",
                                      "update-regression-1.json", "new_verified_history.json")]
    evidence.extend([INITIAL_RUN / "summary.json", ROOT / "runs/dynamic-dev-20261118/verified_history.json",
                     Path(__file__).resolve()])
    local.update({p: digest(p) for p in evidence})
    with TemporaryDirectory() as tmp:
        tasks = {t.case_id: t for t in build_tasks(Path(tmp))}
        cache = make_cache(checked_history(tasks) + read(UPDATE / "new_verified_history.json"))
        snapshots = {tasks[n].db_path: expected["initial"][n]["snapshot_sha256"] for n in BANK}
        if any(expected["updated"][n]["snapshot_sha256"] != snapshots[tasks[n].db_path] for n in BANK):
            raise ValueError("programs did not receive the same bank of snapshots")

        def check_files():
            if any(digest(path) != value for path, value in (local | snapshots).items()):
                raise ValueError("source, candidate, evidence or snapshot changed")

        blocks = []
        check_files()
        for number, order in enumerate(BLOCKS, 1):
            for workers in order:
                start = perf_counter()
                banks = {arm: time_bank(tasks, source, cache, expected[arm], workers)
                         for arm, source in sources.items()}
                including_audit = perf_counter() - start
                incumbent, candidate = (banks[a]["wall_seconds"] for a in ("initial", "updated"))
                blocks.append({"block": number, "workers": workers, "banks": banks,
                               "validation_seconds": incumbent + candidate,
                               "validation_including_receipt_comparison_seconds": including_audit,
                               "using_preupdate_synthesis_proxy": model(incumbent, candidate, forecast),
                               "using_archived_update_call_seconds": model(incumbent, candidate, observed)})
                check_files()
                print({"block": number, "workers": workers, "incumbent_seconds": incumbent,
                       "candidate_seconds": candidate, "checks_reconciled": len(BANK) * 2}, flush=True)
    result = {"status": "verified", "api_calls": 0, "checks_replayed": len(BANK) * 2 * len(blocks),
              "bank": BANK, "worker_image": worker, "worker_orders": BLOCKS,
              "historical_first_synthesis_seconds": forecast, "historical_update_synthesis_seconds": observed,
              "historical_full_update_seconds": original["update_seconds"],
              "preexisting_evidence_and_source_sha256": {p.relative_to(ROOT).as_posix(): h for p, h in local.items()},
              "blocks": blocks,
              "scope": "Bank timings include evaluate, container lifecycle and pool join; fixture creation and receipt comparisons outside the bank clock. Both bank report outputs checked against the historical oracle witnesses.",
              "model_scope": "The combined prices plug archived model latency into newly measured bank times. Ideal overlap assumes independent synthesis and incumbent validation with no interference. Prompt preparation, persistence, promotion overhead and a live synthesis run are excluded."}
    save(output, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT / "runs") or output.exists() or output.suffix != ".json":
        parser.error("provide a fresh JSON output under runs")
    output.parent.mkdir(parents=True, exist_ok=True)
    profile(output)


if __name__ == "__main__":
    main()
