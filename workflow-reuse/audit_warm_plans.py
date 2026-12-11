"""Compare full SQLite EXPLAIN instruction rows for the two versions' witnessed physical SQL."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from isolated_sql import execute_isolated, preflight_image
from run_builder_pilot import read
from run_dynamic_pilot import ROOT, digest, save


RUNS = ROOT / "runs"
ARCHIVES = (
    ("step8", RUNS / "version-trial-20261118", RUNS / "transfer-stream-20261118", 24),
    ("step9", RUNS / "decision-check-20261118", RUNS / "decision-check-20261118", 12),
)
EXPLAIN_COLUMNS = ["addr", "opcode", "p1", "p2", "p3", "p4", "p5", "comment"]


def encoded(columns, rows):
    # Preserve field order, types, text, and NULL in a deterministic representation.
    return json.dumps([columns, rows], ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")


def read_plan(db, sql, parameters):
    report = execute_isolated(db, "EXPLAIN " + sql, parameters, timeout_seconds=20)
    if report["columns"] != EXPLAIN_COLUMNS or not report["rows"]:
        raise ValueError("worker did not return complete SQLite instruction records")
    return report["rows"], encoded(report["columns"], report["rows"])


def compare(db, left, right, parameters):
    a, left_bytes = read_plan(db, left, parameters)
    b, right_bytes = read_plan(db, right, parameters)
    same = left_bytes == right_bytes
    mismatch = None
    if not same:
        n = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
        mismatch = {"row": n, "initial": a[n] if n < len(a) else None, "updated": b[n] if n < len(b) else None}
    return {"text_equal": left.encode("utf-8") == right.encode("utf-8"), "instruction_listing_equal": same,
            "initial_instructions": len(a), "updated_instructions": len(b),
            "initial_listing_sha256": sha256(left_bytes).hexdigest(),
            "updated_listing_sha256": sha256(right_bytes).hexdigest(), "first_difference": mismatch}


def sensitivity_control(db, sql, parameters, expected):
    # An unlimited LIMIT preserves the existing top-level ordering and cardinality.
    with_limit = sql.rstrip().removesuffix(";") + "\nLIMIT -1"
    target = encoded(expected["output_columns"], expected["expected_rows"])
    for statement in (sql, with_limit):
        actual = execute_isolated(db, statement, parameters, timeout_seconds=20)
        if encoded(actual["columns"], actual["rows"]) != target:
            raise ValueError("the deliberately changed query did not preserve the ordered witnessed report")
    result = compare(db, sql, with_limit, parameters)
    if result["instruction_listing_equal"]:
        raise ValueError("positive sensitivity control did not alter SQLite instructions")
    return {"alteration": "append LIMIT -1 to the original ordered report",
            "both_reports_equal_to_oracle": True, "comparison": result}


def tally(pairs):
    return {"pairs": len(pairs),
            "identical_text": sum(p["text_equal"] for p in pairs),
            "identical_instruction_listing": sum(p["instruction_listing_equal"] for p in pairs),
            "different_text_same_listing": sum(not p["text_equal"] and p["instruction_listing_equal"] for p in pairs)}


def audit(output):
    image = preflight_image()
    receipts, counts, provenance = [], {}, {}
    control = None
    for name, trial, fixtures, expected_n in ARCHIVES:
        cfg = read(trial / "config.json")
        audit_file, results_file = trial / "audit.json", trial / "summary.json"
        manifest_file, controls_file = fixtures / "manifest.json", fixtures / "controls.json"
        if image != cfg["worker_image"] or read(audit_file)["status"] != "verified":
            raise ValueError("prior outcomes or image provenance differ")
        for filename in ("engine.py", "isolated_sql.py", "sqlite_worker.py"):
            if digest(ROOT / filename) != cfg["sources_sha256"][filename]:
                raise ValueError("SQL worker source differs from original execution")
        manifest, controls, summary = read(manifest_file), read(controls_file), read(results_file)
        if summary["status"] != "completed" or len(manifest) != expected_n:
            raise ValueError("expected one complete registered stream")
        rows = summary["rows"]
        keys = Counter((r["case"], r["arm"]) for r in rows)
        wanted = Counter((s["case"], a) for s in manifest for a in ("initial", "updated"))
        if keys != wanted:
            raise ValueError("pairing changed")
        cases = []
        for spec, c in zip(manifest, controls, strict=True):
            case = spec["case"]
            db = fixtures / "databases" / (case + ".sqlite")
            vf = fixtures / "verifier_inputs" / (case + ".json")
            if c["case"] != case or digest(db) != c["snapshot_sha256"] or digest(vf) != c["verifier_input_sha256"]:
                raise ValueError("database or frozen verifier inputs changed")
            task = read(vf)
            bindings = task["request"]["parameters"]
            pair = {r["arm"]: r for r in rows if r["case"] == case}
            if any(not r["verified"] or r["parameters"] != bindings
                   or r["snapshot_sha256"] != c["snapshot_sha256"] for r in pair.values()):
                raise ValueError("plan comparison requires paired witnessed reports from the same snapshot and bindings")
            sql = [pair[a]["physical_sql"] for a in ("initial", "updated")]
            result = compare(db, *sql, bindings)
            if control is None:
                control = dict(sensitivity_control(db, sql[0], bindings, task), archive=name, case=case)
            result.update(archive=name, case=case, family=spec["family"], layout=spec["layout"], rule=spec["rule"],
                          both_cache_hits=all(r["route"] == "cache" and r["hit"] for r in pair.values()),
                          snapshot_sha256=c["snapshot_sha256"])
            cases.append(result)
        receipts.extend(cases)
        counts[name] = {"all": tally(cases), "both_cache_hits": tally([r for r in cases if r["both_cache_hits"]])}
        provenance[name] = {str(p.relative_to(ROOT).as_posix()): digest(p)
                            for p in (trial / "config.json", audit_file, results_file, manifest_file, controls_file)}
        print(name, counts[name], flush=True)
    result = {"status": "completed", "image": image, "input_sha256": provenance, "counts": counts,
              "all": tally(receipts), "both_cache_hits": tally([r for r in receipts if r["both_cache_hits"]]),
              "explain_columns": EXPLAIN_COLUMNS,
              "comparison": "full ordered EXPLAIN listings serialized identically, including arguments and comment",
              "scope": "observed SQLite build, snapshots, SQL and named bindings; excludes SQL preparation and transport timing",
              "positive_control": control, "pairs": receipts}
    save(output, result)
    print(result["all"], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(RUNS) or output.suffix != ".json" or output.exists():
        parser.error("provide a fresh JSON output under runs")
    output.parent.mkdir(parents=True, exist_ok=True)
    audit(output)


if __name__ == "__main__":
    main()
