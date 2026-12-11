"""Audit the held-out dispatch trial or replay it without new model requests.

The live trial is deliberately not exposed by this entry point. Historical
service clocks are recomputed from archived receipts; replay clocks belong to
the current machine and must not be presented as another live-model experiment.
"""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import platform
import re
import sqlite3
import sys
from time import perf_counter


ROOT = Path(__file__).resolve().parent
BASE = ROOT.parent
FROZEN = ROOT / "repro/heldout-lock.json"
REFERENCE = ROOT / "runs/heldout-dispatch-reference"
EVIDENCE = ROOT / "repro/heldout-evidence.json"
INPUT_MANIFEST = ROOT / "repro/input-manifest.json"
INPUT_MANIFEST_SHA256 = "546cf7bbadd39abe6aaf4c7509b46778327d7a09db1fd86b3c8d0d1a482ea12f"
HASH = re.compile(r"[0-9a-f]{64}\Z")
SOURCE_NAMES = {
    "repro/heldout-plan.json", "repro/heldout_trial.py", "repro/heldout_fixtures.py",
    "repro/schema_gate.py", "repro/sql_edit_transfer.py", "repro/transfer_fallback.py",
    "repro/transfer_inputs.py", "repro/transfer_trial.py", "repro/transfer_costs.py",
    "repro/coverage_contrast.py", "engine.py", "isolated_sql.py", "sqlite_worker.py",
    "fixtures.py", "dynamic_sql.py", "run_dynamic_pilot.py",
    "../skill-reuse/scripts/run_solver_once.py",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as source:
        return sha256(source.read()).hexdigest()


def regular_file(path):
    require(path.is_file() and path.resolve(strict=True) == path,
            f"Expected an ordinary file at its registered path: {path.name}")
    return path


def read_json(path):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), f"Duplicate JSON key in {path.name}")
        return result

    def reject_constant(value):
        raise ValueError(f"Non-finite JSON number in {path.name}")

    regular_file(path)
    return json.loads(path.read_bytes(), object_pairs_hook=unique, parse_constant=reject_constant)


def write_json(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as target:
        json.dump(value, target, indent=2, ensure_ascii=False, allow_nan=False)
        target.write("\n")


def checked_name(name):
    require(isinstance(name, str) and bool(name), "Empty or non-string inventory path")
    relative = PurePosixPath(name)
    require(not relative.is_absolute() and relative.as_posix() == name
            and all(part not in {"", ".", ".."} and not part.startswith(".")
                    and not part.endswith((".", " ")) and "\\" not in part and ":" not in part
                    for part in relative.parts), f"Invalid inventory path: {name}")
    return relative


def check_files(base, files, *, reference_only=False):
    require(isinstance(files, dict) and bool(files), "Empty or invalid file inventory")
    require(len({name.casefold() for name in files if isinstance(name, str)}) == len(files),
            "Ambiguous inventory paths")
    for name, expected in files.items():
        relative = checked_name(name)
        require(isinstance(expected, str) and HASH.fullmatch(expected), f"Invalid SHA-256: {name}")
        if reference_only:
            require(relative.parts[:2] == ("runs", "heldout-dispatch-reference")
                    and relative.suffix in {".json", ".txt"},
                    f"Unrecognized dispatch evidence path: {name}")
        else:
            require(relative.parts[0] in {"workflow-reuse", "skill-reuse"},
                    f"Input outside the research bundle: {name}")
        source = base / relative
        regular_file(source)
        require(digest(source) == expected, f"File fingerprint differs: {name}")
    return len(files)


def check_legacy_inputs():
    regular_file(INPUT_MANIFEST)
    require(digest(INPUT_MANIFEST) == INPUT_MANIFEST_SHA256, "Frozen historical input manifest changed")
    index = read_json(INPUT_MANIFEST)
    require(index.get("schema_version") == 1 and index.get("algorithm") == "sha256",
            "Unsupported historical input inventory")
    old_count = check_files(BASE, index.get("files"))

    # The preflight uses step 12's live clocks as well as the older study inputs.
    transfer = read_json(ROOT / "repro/transfer-evidence.json")
    require(set(transfer) == {"mode", "files"} and transfer["mode"] == "live",
            "Expected the original live step-12 evidence inventory")
    files = transfer["files"]
    require(isinstance(files, dict) and bool(files), "Empty step-12 evidence inventory")
    for name, expected in files.items():
        relative = checked_name(name)
        require(relative.parts[:2] == ("runs", "edit-transfer-reference")
                and relative.suffix in {".json", ".txt"}
                and isinstance(expected, str) and HASH.fullmatch(expected),
                "Invalid step-12 evidence entry")
        require(digest(regular_file(ROOT / relative)) == expected,
                f"Step-12 evidence fingerprint differs: {name}")
    present = {p.relative_to(ROOT).as_posix()
               for p in (ROOT / "runs/edit-transfer-reference").rglob("*") if p.is_file()}
    require(set(files) == present, "Step-12 reference file set differs from its inventory")
    return {"historical_input_files_verified": old_count, "step12_evidence_files_verified": len(files)}


def check_dispatch_inputs():
    index = read_json(EVIDENCE)
    require(set(index) == {"files", "lock_sha256"}
            and isinstance(index["lock_sha256"], str) and HASH.fullmatch(index["lock_sha256"]),
            "Unsupported dispatch evidence inventory")
    require(digest(regular_file(FROZEN)) == index["lock_sha256"], "Dispatch forecast lock changed")
    count = check_files(ROOT, index["files"], reference_only=True)
    require("runs/heldout-dispatch-reference/summary.json" in index["files"],
            "Dispatch inventory lacks the original summary")
    present = {p.relative_to(ROOT).as_posix() for p in REFERENCE.rglob("*") if p.is_file()}
    require(set(index["files"]) == present, "Unregistered or missing dispatch evidence files")
    frozen = read_json(FROZEN)
    sources = frozen.get("sources_sha256")
    require(isinstance(sources, dict) and set(sources) == SOURCE_NAMES,
            "Frozen dispatch source inventory differs from the supported experiment")
    for name, expected in sources.items():
        source = (BASE / "skill-reuse/scripts/run_solver_once.py"
                  if name == "../skill-reuse/scripts/run_solver_once.py" else ROOT / name)
        require(isinstance(expected, str) and HASH.fullmatch(expected)
                and digest(regular_file(source)) == expected, f"Frozen source changed: {name}")
    return frozen, {"dispatch_evidence_files_verified": count, "frozen_source_files_verified": len(sources),
                    "lock_sha256": index["lock_sha256"], "evidence_sha256": digest(EVIDENCE)}


def check_optional_bundle():
    path = ROOT / "repro/bundle-manifest.json"
    if not path.exists():
        return None
    index = read_json(path)
    require(index.get("schema_version") == 1 and index.get("algorithm") == "sha256",
            "Unsupported portable-bundle inventory")
    return check_files(BASE, index.get("files"))


def run(mode, output):
    started = perf_counter()
    checks = check_legacy_inputs()
    frozen, dispatch = check_dispatch_inputs()
    checks.update(dispatch)
    checks["bundle_files_verified"] = check_optional_bundle()

    # Import only after file integrity checks. Both exposed modes pass the
    # fixed reference directory; this entry never calls the module's live path.
    from repro.heldout_trial import forecast, run_trial, score

    require(forecast() == frozen, "Recomputed pre-trial forecast differs from its complete frozen record")
    original = read_json(REFERENCE / "summary.json")
    require(original.get("mode") == "live" and original.get("status") == "completed",
            "Dispatch reference is not a completed live run")
    historical = score(REFERENCE, FROZEN)
    write_json(output / "score.json", historical)
    summary = {
        "mode": mode, "status": "completed", "new_model_api_requests": 0,
        "python": platform.python_version(), "host_sqlite": sqlite3.sqlite_version,
        "platform": platform.system(), "checks": checks,
        "historical_live_score": "score.json",
        "historical_time_scope": "Original live episode clocks and archived model receipts; not newly measured service time.",
        "historical_live_calls_reconciled": historical["live_calls_reconciled"],
    }
    if mode == "replay":
        fresh = run_trial(output / "replay", FROZEN, reference=REFERENCE)
        require(fresh.get("mode") == "replay" and fresh.get("status") == "completed"
                and fresh.get("lock_sha256") == checks["lock_sha256"],
                "Offline dispatch replay did not finish under the original lock")
        summary["offline_replay"] = {
            "summary": "replay/summary.json", "policy_episodes_verified": len(fresh["rows"]),
            "new_model_api_requests": 0,
            "time_scope": "Current-machine receipt replay and support revalidation; excludes a new live model response.",
        }
    # Detect evidence/source changes during auditing as well as before it.
    _, after = check_dispatch_inputs()
    require(dispatch == after and forecast() == frozen, "Frozen inputs changed while reproducing")
    summary["local_reproduction_wall_seconds"] = perf_counter() - started
    write_json(output / "summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("ledger", "replay"), default="ledger")
    parser.add_argument("--output", type=Path, help="a new or empty result directory")
    args = parser.parse_args()
    if sys.version_info < (3, 12):
        parser.error("Use Python 3.12+; the public-schema preflight uses SQLite's Python 3.12 configuration API.")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    output = (args.output or ROOT / "reproductions" / ("step13-" + stamp)).resolve()
    if output.is_relative_to(ROOT / "runs") or output.is_relative_to(ROOT / "repro"):
        parser.error("Choose output outside archived runs and reproduction source files.")
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        parser.error(f"Output directory is not empty: {output}")
    write_json(output / "run-settings.json", {"started_utc": stamp, "mode": args.mode,
                                               "new_model_api_requests": 0})
    try:
        run(args.mode, output)
    except Exception as error:
        write_json(output / "failure.json", {"type": type(error).__name__, "message": str(error),
                                             "new_model_api_requests": 0})
        raise
    print(f"Completed {args.mode} with zero new model requests. Results in {output}", flush=True)


if __name__ == "__main__":
    main()
