"""Package the frozen research inputs and the files used to reproduce the study."""

import argparse
from collections import Counter
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
from shutil import copyfileobj
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

if __package__:
    from .transfer_archive import INDEX, REFERENCE, checked_evidence
else:
    from transfer_archive import INDEX, REFERENCE, checked_evidence


PROJECT = Path(__file__).resolve().parents[1]
BASE = PROJECT.parent
INPUT_MANIFEST = "workflow-reuse/repro/input-manifest.json"
BUNDLE_MANIFEST = "workflow-reuse/repro/bundle-manifest.json"
TRANSPORT = "skill-reuse/scripts/run_solver_once.py"
INPUT_MANIFEST_SHA256 = "546cf7bbadd39abe6aaf4c7509b46778327d7a09db1fd86b3c8d0d1a482ea12f"

# The eight experiment configurations in these runs identify the model,
# protocol and data. No environment file or service configuration is an input.
RUN_FILE_COUNTS = {
    "builder-dev-20261118": 36,
    "decision-check-20261118": 79,
    "dynamic-dev-20261118": 79,
    "mapped-dev-20261118": 108,
    "regime-audit-20261118": 5,
    "rename-dev-20261118": 69,
    "transfer-stream-20261118": 117,
    "update-dev-20261118": 131,
    "version-trial-20261118": 58,
}

STUDY_FILES = (
    "audit_decision_check.py", "audit_mapped_pilot.py", "audit_sql_latency_regime.py",
    "audit_transfer_stream.py", "audit_version_trial.py", "audit_warm_plans.py",
    "builder_worker.py", "calibrate.py", "compare_observed_gains.py", "decision_forecast.py",
    "decision_sensitivity.py", "dynamic_sql.py", "engine.py", "fixtures.py",
    "infer_schema_map.py", "isolated_builder.py", "isolated_sql.py", "mapped_schema.py",
    "profile_update_checks.py", "reference_queries.py", "rename_fixtures.py", "reproduce.py",
    "run_builder_pilot.py", "run_decision_check.py", "run_dynamic_pilot.py", "run_mapped_pilot.py",
    "run_rename_pilot.py", "run_transfer_stream.py", "run_update_pilot.py", "run_version_trial.py",
    "sqlite_worker.py", "stream_cases.py", "synthesize_builder.py", "synthesize_update.py",
    "test_engine.py", "test_infer_schema_map.py", "test_mapped_schema.py", "test_stream_cases.py",
    "README.md", "REPRODUCE.md", "PROTOCOL.md", "DETAILED_PLAN.md",
    *(f"STEP_{stage}_STATUS.md" for stage in range(1, 13)),
    "repro/make_bundle.py", "repro/replay_trials.py", "repro/coverage_contrast.py",
    "repro/coverage-plan.json", "repro/sql_edit_transfer.py", "repro/test_sql_edit_transfer.py",
    "repro/transfer_inputs.py", "repro/transfer_fallback.py", "repro/transfer_trial.py",
    "repro/transfer_archive.py", "repro/transfer_costs.py", "repro/transfer-plan.json",
)


def read_member(name):
    path = BASE / name
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError(f"expected a regular file at its original location: {name}")
    return path.read_bytes()


def frozen_files(raw):
    if sha256(raw).hexdigest() != INPUT_MANIFEST_SHA256:
        raise ValueError("the frozen input manifest changed")
    manifest = json.loads(raw)
    files = manifest["files"]
    if (manifest["schema_version"] != 1 or manifest["algorithm"] != "sha256"
            or manifest["run_directories"] != sorted(RUN_FILE_COUNTS) or TRANSPORT not in files):
        raise ValueError("unrecognized input inventory")
    counts = Counter()
    for name in files:
        if name == TRANSPORT:
            continue
        path = PurePosixPath(name)
        parts = path.parts
        if (len(parts) < 4 or parts[:2] != ("workflow-reuse", "runs")
                or parts[2] not in RUN_FILE_COUNTS or path.suffix not in {".json", ".py", ".sqlite", ".txt"}
                or path.as_posix() != name or any(part.startswith(".") or "\\" in part or ":" in part for part in parts)):
            raise ValueError(f"unexpected archived input: {name}")
        counts[parts[2]] += 1
    if counts != RUN_FILE_COUNTS:
        raise ValueError("incomplete frozen study archives")
    return files


def add_bytes(archive, name, content):
    # Fix zip metadata so the same file bytes can be packaged in a different directory.
    info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    archive.writestr(info, content, compress_type=ZIP_DEFLATED, compresslevel=6)


def build(output):
    if output.suffix.lower() != ".zip" or output.exists():
        raise ValueError("choose a fresh .zip output path")
    if any(output.is_relative_to(PROJECT / "runs" / name) for name in RUN_FILE_COUNTS) or output.is_relative_to(PROJECT / REFERENCE):
        raise ValueError("choose an output outside the frozen runs")
    raw_manifest = read_member(INPUT_MANIFEST)
    frozen = frozen_files(raw_manifest)
    transfer_index_name = "workflow-reuse/" + INDEX
    raw_index = read_member(transfer_index_name)
    transfer = checked_evidence(PROJECT, raw_index)
    transfer_hashes = {"workflow-reuse/" + name: h for name, h in transfer["files"].items()}
    checksums = {**frozen, **transfer_hashes, transfer_index_name: sha256(raw_index).hexdigest()}
    names = set(checksums) | {INPUT_MANIFEST} | {"workflow-reuse/" + path for path in STUDY_FILES}

    # Verify the very bytes written into each archive entry. The destination is
    # opened exclusively only after all source reads and checks have completed.
    with BytesIO() as buffer:
        with ZipFile(buffer, "w") as archive:
            hashes = {}
            for name in sorted(names):
                content = raw_manifest if name == INPUT_MANIFEST else read_member(name)
                checksum = sha256(content).hexdigest()
                if name in checksums and checksum != checksums[name]:
                    raise ValueError(f"frozen input changed: {name}")
                add_bytes(archive, name, content)
                hashes[name] = checksum
            index = {"schema_version": 1, "algorithm": "sha256", "files": hashes}
            add_bytes(archive, BUNDLE_MANIFEST, (json.dumps(index, indent=2) + "\n").encode("utf-8"))
        buffer.seek(0)
        with ZipFile(buffer) as finished:
            if (finished.namelist() != [*sorted(names), BUNDLE_MANIFEST]
                    or finished.testzip() is not None):
                raise ValueError("completed archive failed its integrity check")
        size = buffer.seek(0, 2)
        bundle_hash = sha256(buffer.getbuffer()).hexdigest()
        buffer.seek(0)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("xb") as target:
            try:
                copyfileobj(buffer, target)
                target.flush()
            except OSError:
                target.close()
                output.unlink()
                raise
    return {"members": len(names) + 1, "frozen_inputs": len(frozen), "transfer_inputs": len(transfer_hashes),
            "bytes": size, "sha256": bundle_hash}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        stats = build(args.output.resolve())
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(stats))


if __name__ == "__main__":
    main()
