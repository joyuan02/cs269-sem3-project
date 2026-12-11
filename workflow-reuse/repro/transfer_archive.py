"""Validate the file inventory and replay the deterministic parts of the edit-transfer trial."""

from hashlib import sha256
import json
import math
from pathlib import Path, PurePosixPath
import re


REFERENCE = "runs/edit-transfer-reference"
INDEX = "repro/transfer-evidence.json"


def checked_evidence(project, raw):
    """Return the index only if every reference file is present under its registered name."""
    def unique_keys(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate key in transfer evidence index")
        return result

    index = json.loads(raw, object_pairs_hook=unique_keys)
    if set(index) != {"mode", "files"} or index["mode"] not in ("live", "historical"):
        raise ValueError("unknown edit-transfer evidence format")
    files = index["files"]
    if not isinstance(files, dict) or REFERENCE + "/summary.json" not in files:
        raise ValueError("edit-transfer reference must contain its original summary")
    if len({key.casefold() for key in files}) != len(files):
        raise ValueError("ambiguous edit-transfer reference paths")
    for name, expected in files.items():
        path = PurePosixPath(name)
        if (path.parts[:2] != ("runs", "edit-transfer-reference") or path.as_posix() != name
                or path.suffix not in (".json", ".txt")
                or any(p.startswith(".") or p.endswith((".", " ")) or "\\" in p or ":" in p for p in path.parts)
                or not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected)):
            raise ValueError(f"invalid edit-transfer evidence entry: {name}")
        source = project / path
        if source.resolve(strict=True) != source or not source.is_file():
            raise ValueError(f"expected a regular reference file: {name}")
        if sha256(source.read_bytes()).hexdigest() != expected:
            raise ValueError(f"edit-transfer reference fingerprint differs: {name}")
    present = {p.relative_to(project).as_posix() for p in (project / REFERENCE).rglob("*") if p.is_file()}
    if set(files) != present:
        raise ValueError("reference directory contains evidence outside the transfer inventory")
    return index


def semantics(summary, order, budget):
    rows = summary["rows"]
    actual_order = [(r["position"], r["cell"], r["seed"], r["arm"]) for r in rows]
    if actual_order != order:
        raise ValueError("edit-transfer position or arm differs from the registered trial")
    result = []
    for r in rows:
        if not isinstance(r["semantic"], dict) or not r["semantic"]:
            raise ValueError("missing per-case semantic result")
        for field in ("elapsed_seconds", "capped_seconds"):
            value = r[field]
            if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
                raise ValueError(f"invalid reference clock: {field}")
        cap = min(r["elapsed_seconds"], budget) if r["semantic"]["verified"] else budget
        if cap != r["capped_seconds"]:
            raise ValueError("edit-transfer capped seconds disagree with episode time and verifier")
        result.append((r["position"], r["arm"], r["db_sha256"], r["oracle_sha256"], r["semantic"]))
    return json.dumps(result, sort_keys=True, allow_nan=False)


def replay_transfer(project, output):
    from repro.transfer_costs import analyze_live
    from repro.transfer_trial import BUDGET, run_trial, summarize

    index = checked_evidence(project, (project / INDEX).read_bytes())
    reference = project / REFERENCE
    original = json.loads((reference / "summary.json").read_bytes())
    plan = json.loads((project / "repro/transfer-plan.json").read_bytes())
    order = [(i, cell, seed, arm) for i, (cell, seed, arms) in enumerate(plan["stream"], 1) for arm in arms]
    if original["mode"] != index["mode"] or original["status"] != "completed":
        raise ValueError("expected a completed reference in the registered execution mode")
    expected = semantics(original, order, BUDGET)
    totals = summarize(original["rows"], original["setup"])
    if totals != original["totals"]:
        raise ValueError("archived transfer totals disagree with original episode clocks and setup")
    analysis = analyze_live(reference)
    clocks = {arm: {field: sum(r[field] for r in original["rows"] if r["arm"] == arm)
                    for field in ("elapsed_seconds", "capped_seconds")} for arm in plan["arms"]}
    replay_mode = "replay" if index["mode"] == "live" else "historical"
    fresh = run_trial(output, mode=replay_mode, reference=reference if replay_mode == "replay" else None)
    if (fresh["mode"] != replay_mode or fresh["status"] != "completed" or fresh["new_sql_api_calls"] != 0
            or semantics(fresh, order, BUDGET) != expected):
        raise ValueError("edit-transfer replay differs from the recorded per-position semantics")
    for field in ("worker_image", "plan_sha256", "sources_sha256"):
        if fresh[field] != original[field]:
            raise ValueError(f"edit-transfer replay uses a different {field}")
    for field in ("diagnoses_if_acquired_seconds", "edit_input_evidence"):
        if fresh["setup"][field] != original["setup"][field]:
            raise ValueError(f"edit-transfer setup evidence differs: {field}")
    for arm in ("initial", "updated"):
        if fresh["setup"]["arm_seconds"][arm] != original["setup"]["arm_seconds"][arm]:
            raise ValueError(f"existing deployment cost differs: {arm}")
    if fresh != json.loads((output / "summary.json").read_bytes()):
        raise ValueError("published transfer replay differs from its in-memory result")
    with (output / "reference-costs.json").open("x", encoding="utf-8", newline="\n") as target:
        json.dump(analysis, target, indent=2, allow_nan=False)
        target.write("\n")
    return {"reference_mode": index["mode"], "replay_mode": replay_mode, "reference_files_verified": len(index["files"]),
            "paired_policy_episodes_verified": len(order), "historical_totals": totals, "reference_episode_clocks": clocks,
            "reference_cost_analysis": "transfer/reference-costs.json", "replayed_trial_summary": "transfer/summary.json"}
