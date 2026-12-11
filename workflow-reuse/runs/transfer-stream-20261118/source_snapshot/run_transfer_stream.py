"""Freeze new database instances and compare two unchanged query-reuse policies."""

import argparse
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from itertools import product
from pathlib import Path
import random
import shutil
import sys
from tempfile import TemporaryDirectory

from dynamic_sql import parse_api_key
from engine import ToolSession, context_key
from fixtures import Task, build_tasks
from isolated_sql import preflight_image
from mapped_schema import validate_mapping
from reference_queries import build_reference
from rename_fixtures import _copy_and_rename, _replace_documentation
from run_builder_pilot import frozen_sources, read, require_same_sources
from run_dynamic_pilot import EFFORT, MODEL, ROOT, TASK_BUDGET, digest, save
from run_mapped_pilot import PRIOR, episode, get_prefix, normalize
from run_rename_pilot import frozen_builder
from run_update_pilot import INITIAL_RUN, make_cache
from stream_cases import build_stream_task


ARMS = ("mapped_cache", "mapped_builder")
BUCKETS = ("prefix_first", "uncovered_first", "repeat")
FAMILIES = ("revenue", "inventory")
LAYOUTS = ("v1", "v2", "v3")
RULES = ("base", "changed")
PREVIOUS = ROOT / "runs/mapped-dev-20261118"
SCHEDULE_SEED = 2690711


def schedule():
    rng = random.Random(SCHEDULE_SEED)
    cells = list(product(FAMILIES, LAYOUTS, RULES)) * 2
    first_arms = [ARMS[0], ARMS[1]] * (len(cells) // 2)
    rng.shuffle(cells)
    rng.shuffle(first_arms)
    seeds = rng.sample(range(1_000_000, 9_999_999), len(cells))
    seen = Counter()
    result = []
    for index, ((family, layout, rule), seed, first) in enumerate(zip(cells, seeds, first_arms, strict=True), 1):
        cell = family, layout, rule
        seen[cell] += 1
        occurrence = seen[cell]
        rename = "identity"
        if layout == "v2":
            rename = "table_only" if occurrence == 1 else "column_only"
        bucket = "repeat" if occurrence == 2 else ("prefix_first" if rule == "base" else "uncovered_first")
        result.append({"index": index, "case": f"task_{index:02}", "family": family, "layout": layout,
                       "rule": rule, "occurrence": occurrence, "seed": seed, "rename": rename,
                       "bucket": bucket, "arm_order": [first, next(arm for arm in ARMS if arm != first)]})
    return result


def rename_names(observation, family, kind):
    if kind == "identity":
        return {}, {}
    def alias(name):
        stamp = sha256(f"cs269-stream7/{family}/{kind}/{name}".encode("ascii")).hexdigest()[:10]
        return ("rel_" if kind == "table_only" else "field_") + stamp
    if kind == "table_only":
        return {t["name"]: alias(t["name"]) for t in observation["schema"]}, {}
    if kind == "column_only":
        return {}, {c["name"]: alias(c["name"]) for t in observation["schema"] for c in t["columns"]}
    raise ValueError("unknown rename")


def prior_inputs():
    with TemporaryDirectory() as tmp:
        originals = {t.case_id: t for t in build_tasks(Path(tmp))}
        prefix, _ = get_prefix(originals)
        catalog = {}
        for family in FAMILIES:
            for layout, suffix in zip(LAYOUTS, ("dev_seed", "new_schema", "new_representation"), strict=True):
                old = ToolSession(originals[f"{family}_{suffix}"]).inspect()
                catalog[(family, layout)] = next(row["observation"] for row in prefix if row["observation"] == old)
    if len(prefix) != 8 or len({context_key(r["observation"]) for r in prefix}) != 6:
        raise ValueError("unexpected starting history")
    return prefix, catalog


def freeze_task(output, temp, spec, canonical, prefix_keys):
    family, layout, rule = (spec[k] for k in ("family", "layout", "rule"))
    generated = build_stream_task(temp, family, layout, rule, spec["seed"])
    old = ToolSession(generated).inspect()
    if (old["schema"], old["documentation"]) != (canonical["schema"], canonical["documentation"]):
        raise ValueError("generator differs from declared historical layout")
    if (context_key(old) in prefix_keys) != (rule == "base"):
        raise ValueError("manifest and actual starting cache disagree")
    tables, columns = rename_names(old, family, spec["rename"])
    name = spec["case"]
    dest = output / "databases" / f"{name}.sqlite"
    documentation = generated.documentation
    if tables or columns:
        _copy_and_rename(generated.db_path, dest, tables, columns)
        documentation = _replace_documentation(documentation, tables | columns)
    else:
        shutil.copyfile(generated.db_path, dest)
    physical = replace(generated, case_id=name, db_path=dest, documentation=documentation)
    session = ToolSession(physical)
    obs = session.inspect()
    # Only the offline calibration reference uses the experimenter's known transformation.
    truth = {"tables": {t["name"]: tables.get(t["name"], t["name"]) for t in old["schema"]},
             "columns": {t["name"]: {c["name"]: columns.get(c["name"], c["name"]) for c in t["columns"]}
                         for t in old["schema"]}}
    adapter = validate_mapping(old, obs, truth)
    if not session.verify(session.execute(adapter.adapt(build_reference(old)))):
        raise ValueError(f"reference/oracle mismatch at {name}")
    other = deepcopy(old)
    rules = other["request"]["rules"]
    if family == "revenue":
        rules["refund_time"] = "all_successful" if rule == "changed" else "before_report_end"
    else:
        rules["metric"] = "on_hand" if rule == "changed" else "available"
    wrong_rejected = not session.verify(session.execute(adapter.adapt(build_reference(other))))
    # Only this host-side object sees expected results. Policy workers receive the standard public projection.
    frozen = {"request": obs["request"], "documentation": documentation, "output_columns": obs["output_columns"],
              "expected_rows": physical.expected_rows}
    save(output / "verifier_inputs" / f"{name}.json", frozen)
    return {"case": name, "snapshot_sha256": digest(dest),
            "verifier_input_sha256": digest(output / "verifier_inputs" / f"{name}.json"),
            "reference_verified": True, "opposite_rule_rejected": wrong_rejected,
            "logical_key": context_key(normalize(canonical, obs)), "row_count": len(physical.expected_rows),
            "parameters": obs["request"]["parameters"]}


def freeze(output):
    output.mkdir(parents=True, exist_ok=False)
    (output / "databases").mkdir()
    (output / "verifier_inputs").mkdir()
    manifest = schedule()
    save(output / "manifest.json", manifest)
    files, hashes = frozen_sources(output)
    prior_hashes = read(PREVIOUS / "config.json")["sources_sha256"]
    if any(hashes.get(name) != value for name, value in prior_hashes.items()):
        raise ValueError("step 6 policy or an archived dependency changed")
    prefix, catalog = prior_inputs()
    prefix_keys = {context_key(r["observation"]) for r in prefix}
    with TemporaryDirectory() as tmp:
        controls = [freeze_task(output, Path(tmp), spec, catalog[(spec["family"], spec["layout"])], prefix_keys)
                    for spec in manifest]
    if len({r["snapshot_sha256"] for r in controls}) != len(manifest):
        raise ValueError("two episodes use the same database snapshot")
    save(output / "controls.json", controls)
    updated = read(PRIOR / "summary.json")
    config = {"scope": "one prospective instance stream in known contract space", "schedule_seed": SCHEDULE_SEED,
              "manifest_sha256": digest(output / "manifest.json"), "controls_sha256": digest(output / "controls.json"),
              "seed_history_sha256": digest(ROOT / "runs/dynamic-dev-20261118/verified_history.json"),
              "enrollment_sha256": digest(PRIOR / "new_verified_history.json"),
              "model": MODEL, "effort": EFFORT, "task_budget_seconds": TASK_BUDGET,
              "source_catalog": "historical counterpart supplied per task; no discovery charge",
              "builder_sha256": updated["promoted"]["sha256"], "initial_program_seconds":
                  read(INITIAL_RUN / "summary.json")["construction_elapsed_seconds"],
              "update_seconds": updated["update_seconds"], "sources_sha256": hashes,
              "worker_image": read(PREVIOUS / "config.json")["worker_image"],
              "analysis": "whole stream plus prefix-first, uncovered-first and within-stream repeats; cumulative time after each pair",
              "controls": "all registered cases retained; opposite rule checked before policy evaluation"}
    save(output / "config.json", config)
    require_same_sources(files, hashes)
    print({"frozen": len(manifest), "unique_snapshots": len(controls), "reference_ok": len(controls),
           "opposite_rule_rejected": sum(c["opposite_rule_rejected"] for c in controls),
           "manifest_sha256": config["manifest_sha256"]}, flush=True)


def load_task(output, spec, control):
    name = spec["case"]
    db = output / "databases" / f"{name}.sqlite"
    path = output / "verifier_inputs" / f"{name}.json"
    if (control["case"] != name or digest(db) != control["snapshot_sha256"]
            or digest(path) != control["verifier_input_sha256"]):
        raise ValueError("frozen episode inputs changed")
    private = read(path)
    return Task(name, spec["family"], "prospective_instance", spec["layout"], spec["rule"], private["request"],
                private["documentation"], db, private["output_columns"], private["expected_rows"], {})


def task_stats(rows):
    return {"tasks": len(rows), "verified": sum(row["verified"] for row in rows),
            "api_calls": sum(row["api_calls"] for row in rows),
            "evaluation_seconds": sum(row["measurement"]["capped_solve_seconds"] + row["cache_maintenance_seconds"]
                                      for row in rows)}


def finalize(summary, config, manifest):
    rows = summary["rows"]
    for arm in ARMS:
        group = [r for r in rows if r["arm"] == arm]
        cost = config["initial_program_seconds"] + config["update_seconds"] if arm == "mapped_builder" else 0
        entry = task_stats(group)
        summary["totals"][arm] = dict(entry, program_construction_seconds=cost,
                                      total_seconds=entry["evaluation_seconds"] + cost,
                                      total_tokens=sum(r["total_tokens"] for r in group))
    summary["by_bucket"] = {b: {a: task_stats([r for r in rows if r["arm"] == a and r["bucket"] == b])
                                 for a in ARMS} for b in BUCKETS}
    cumulative = {a: summary["totals"][a]["program_construction_seconds"] for a in ARMS}
    summary["cumulative"] = []
    for spec in manifest:
        for arm in ARMS:
            group = [r for r in rows if r["case"] == spec["case"] and r["arm"] == arm]
            if len(group) != 1:
                raise ValueError("incomplete pair")
            cumulative[arm] += task_stats(group)["evaluation_seconds"]
        summary["cumulative"].append(dict(cumulative, index=spec["index"], case=spec["case"],
                                          builder_minus_cache_seconds=cumulative["mapped_builder"] - cumulative["mapped_cache"]))
    summary["status"] = "completed"


def execute(output, expected_manifest):
    config = read(output / "config.json")
    if digest(output / "manifest.json") != config["manifest_sha256"] or expected_manifest != config["manifest_sha256"]:
        raise ValueError("manifest does not match the frozen digest")
    if digest(output / "controls.json") != config["controls_sha256"]:
        raise ValueError("controls changed")
    if (digest(ROOT / "runs/dynamic-dev-20261118/verified_history.json") != config["seed_history_sha256"]
            or digest(PRIOR / "new_verified_history.json") != config["enrollment_sha256"]):
        raise ValueError("starting prefix changed")
    if preflight_image() != config["worker_image"]:
        raise ValueError("worker changed")
    files = [ROOT / name for name in config["sources_sha256"] if name != "run_solver_once.py"]
    from dynamic_sql import TRANSPORT_PATH
    files.append(TRANSPORT_PATH)
    require_same_sources(files, config["sources_sha256"])
    manifest, controls = read(output / "manifest.json"), read(output / "controls.json")
    tasks = [load_task(output, s, c) for s, c in zip(manifest, controls, strict=True)]
    prefix, catalog = prior_inputs()
    builder = frozen_builder(PRIOR, read(PRIOR / "summary.json")["promoted"]["path"], config["builder_sha256"])
    key = parse_api_key((ROOT.parent / "skill-reuse/.env.local").read_text(encoding="utf-8-sig"))
    (output / "fallback").mkdir(exist_ok=False)
    state = {a: {"cache": make_cache(prefix), "mappings": {}, "history": list(prefix)} for a in ARMS}
    summary = {"status": "running", "rows": [], "totals": {}}
    save(output / "summary.json", summary)
    for spec, task in zip(manifest, tasks, strict=True):
        for arm in spec["arm_order"]:
            require_same_sources(files, config["sources_sha256"])
            row = episode(task, arm, state[arm], catalog[(spec["family"], spec["layout"])], builder, key, output)
            row.update({field: spec[field] for field in ("index", "layout", "rename", "bucket", "occurrence")})
            summary["rows"].append(row)
            save(output / "summary.json", summary)
            if row["fatal"]:
                raise RuntimeError("provider or worker unavailable; partial results saved")
        print({"paired": spec["index"], "bucket": spec["bucket"]}, flush=True)
    require_same_sources(files, config["sources_sha256"])
    finalize(summary, config, manifest)
    save(output / "summary.json", summary)
    print(summary["totals"], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--execute-manifest", help="execute the previously frozen manifest with this SHA-256")
    args = parser.parse_args()
    output = args.run_dir.resolve()
    if not output.is_relative_to(ROOT / "runs"):
        parser.error("choose a path under runs")
    if args.execute_manifest is None:
        freeze(output)
    else:
        execute(output, args.execute_manifest)


if __name__ == "__main__":
    sys.exit(main())
