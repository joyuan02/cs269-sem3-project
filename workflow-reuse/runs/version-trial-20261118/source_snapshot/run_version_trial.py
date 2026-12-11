"""Replay the same registered stream with the incumbent and promoted query builders."""

import argparse
from pathlib import Path

from dynamic_sql import TRANSPORT_PATH, parse_api_key
from isolated_sql import preflight_image
from run_builder_pilot import frozen_sources, read, require_same_sources
from run_dynamic_pilot import ROOT, digest, save
from run_mapped_pilot import PRIOR, episode
from run_rename_pilot import frozen_builder
from run_transfer_stream import BUCKETS, load_task, prior_inputs, task_stats
from run_update_pilot import INITIAL_RUN, make_cache


STREAM = ROOT / "runs/transfer-stream-20261118"
ARMS = ("initial", "updated")
VERSION = {"mapped_cache": "initial", "mapped_builder": "updated"}


def frozen_versions():
    initial = read(INITIAL_RUN / "summary.json")
    updated = read(PRIOR / "summary.json")
    incumbent = initial["frozen_candidate_sha256"]
    if incumbent != read(PRIOR / "config.json")["incumbent_sha256"]:
        raise ValueError("the update was not made against this incumbent")
    promoted = updated["promoted"]
    return {
        "initial": frozen_builder(INITIAL_RUN, initial["frozen_candidate"], incumbent),
        "updated": frozen_builder(PRIOR, promoted["path"], promoted["sha256"]),
    }, {"initial_builder_sha256": incumbent, "builder_sha256": promoted["sha256"],
        "initial_program_seconds": initial["construction_elapsed_seconds"], "update_seconds": updated["update_seconds"]}


def stream_manifest():
    original = read(STREAM / "manifest.json")
    return [dict(item, arm_order=[VERSION[a] for a in item["arm_order"]]) for item in original]


def check_inputs(manifest):
    original_config = read(STREAM / "config.json")
    if (read(STREAM / "audit.json")["status"] != "verified" or manifest != stream_manifest()
            or digest(STREAM / "manifest.json") != original_config["manifest_sha256"]
            or digest(STREAM / "controls.json") != original_config["controls_sha256"]
            or digest(ROOT / "runs/dynamic-dev-20261118/verified_history.json") != original_config["seed_history_sha256"]
            or digest(PRIOR / "new_verified_history.json") != original_config["enrollment_sha256"]):
        raise ValueError("archived stream or starting history changed")
    controls = read(STREAM / "controls.json")
    return [load_task(STREAM, item, control) for item, control in zip(manifest, controls, strict=True)]


def freeze(output):
    output.mkdir(parents=True, exist_ok=False)
    files, hashes = frozen_sources(output)
    original_config = read(STREAM / "config.json")
    if any(hashes.get(name) != h for name, h in original_config["sources_sha256"].items()):
        raise ValueError("source changed since the parent stream was run")
    manifest = stream_manifest()
    check_inputs(manifest)
    save(output / "manifest.json", manifest)
    _, provenance = frozen_versions()
    for field in ("builder_sha256", "initial_program_seconds", "update_seconds"):
        if provenance[field] != original_config[field]:
            raise ValueError("construction record differs from parent")
    config = {field: original_config[field] for field in (
        "controls_sha256", "seed_history_sha256", "enrollment_sha256", "worker_image", "model", "effort",
        "task_budget_seconds", "source_catalog")}
    config.update(provenance, scope="paired version attribution on previously evaluated tasks",
                  stream_config_sha256=digest(STREAM / "config.json"),
                  stream_manifest_sha256=original_config["manifest_sha256"],
                  manifest_sha256=digest(output / "manifest.json"), sources_sha256=hashes,
                  order="previous mapped_builder slot runs updated; previous mapped_cache slot runs initial",
                  estimand="paired first verified time plus cache maintenance; incremental cost only for updating",
                  coverage="both verified cache misses, incumbent fell back and promoted builder solved directly",
                  review="inspect both versions and directions on each first miss; count episode gains and network attempts separately",
                  replay="both arms run live from separate copies of eight prefix examples; no results reused")
    save(output / "config.json", config)
    require_same_sources(files, hashes)
    print({"frozen_pairs": len(manifest), "config_sha256": digest(output / "config.json")}, flush=True)


def conclude(rows, config, manifest):
    totals = {}
    for arm in ARMS:
        group = [r for r in rows if r["arm"] == arm]
        stats = task_stats(group)
        update = config["update_seconds"] if arm == "updated" else 0
        decision = stats["evaluation_seconds"] + update
        totals[arm] = dict(stats, incremental_update_seconds=update, decision_seconds=decision,
                           total_seconds=decision + config["initial_program_seconds"],
                           total_tokens=sum(r["total_tokens"] for r in group))
    by_bucket = {b: {a: task_stats([r for r in rows if r["arm"] == a and r["bucket"] == b])
                     for a in ARMS} for b in BUCKETS}
    clock = {a: totals[a]["incremental_update_seconds"] for a in ARMS}
    pairs, cumulative = [], []
    for item in manifest:
        group = {r["arm"]: r for r in rows if r["case"] == item["case"]}
        initial, updated = (group[a] for a in ARMS)
        p = {k: item[k] for k in ("index", "case", "family", "layout", "rule", "bucket")}
        elapsed = {}
        for arm, row in group.items():
            for key in ("route", "api_calls", "verified"):
                p[f"{arm}_{key}"] = row[key]
            elapsed[arm] = row["measurement"]["capped_solve_seconds"] + row["cache_maintenance_seconds"]
            clock[arm] += elapsed[arm]
        p.update(calls_saved=initial["api_calls"] - updated["api_calls"],
                 seconds_saved=elapsed["initial"] - elapsed["updated"],
                 additional_direct_coverage=not initial["hit"] and not updated["hit"]
                 and initial["verified"] and updated["verified"]
                 and initial["route"] == "dynamic" and updated["route"] == "builder")
        pairs.append(p)
        cumulative.append(dict(clock, index=item["index"], case=item["case"],
                               updated_minus_initial_seconds=clock["updated"] - clock["initial"]))
    return {"totals": totals, "by_bucket": by_bucket, "pairs": pairs, "cumulative": cumulative}


def execute(output, expected_hash):
    if digest(output / "config.json") != expected_hash:
        raise ValueError("trial definition changed")
    cfg = read(output / "config.json")
    if (digest(output / "manifest.json") != cfg["manifest_sha256"]
            or digest(STREAM / "config.json") != cfg["stream_config_sha256"]
            or preflight_image() != cfg["worker_image"]):
        raise ValueError("trial manifest, input provenance, or worker changed")
    manifest = read(output / "manifest.json")
    tasks = check_inputs(manifest)
    sources, provenance = frozen_versions()
    if any(cfg[k] != v for k, v in provenance.items()):
        raise ValueError("builder provenance changed")
    files = [TRANSPORT_PATH if n == TRANSPORT_PATH.name else ROOT / n for n in cfg["sources_sha256"]]
    require_same_sources(files, cfg["sources_sha256"])
    prefix, catalog = prior_inputs()
    state = {a: {"cache": make_cache(prefix), "mappings": {}, "history": list(prefix)} for a in ARMS}
    key = parse_api_key((ROOT.parent / "skill-reuse/.env.local").read_text(encoding="utf-8-sig"))
    for arm in ARMS:
        (output / arm / "fallback").mkdir(parents=True, exist_ok=False)
    summary = {"status": "running", "rows": []}
    save(output / "summary.json", summary)
    for item, task in zip(manifest, tasks, strict=True):
        for arm in item["arm_order"]:
            require_same_sources(files, cfg["sources_sha256"])
            row = episode(task, "mapped_builder", state[arm], catalog[(task.family, item["layout"])],
                          sources[arm], key, output / arm)
            row.update({k: item[k] for k in ("index", "layout", "rename", "bucket", "occurrence")}, arm=arm)
            summary["rows"].append(row)
            save(output / "summary.json", summary)
            if row["fatal"]:
                raise RuntimeError("provider or worker unavailable; partial rows were saved")
        print({"paired": item["index"]}, flush=True)
    require_same_sources(files, cfg["sources_sha256"])
    summary.update(conclude(summary["rows"], cfg, manifest), status="completed")
    save(output / "summary.json", summary)
    print(summary["totals"], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--execute-config", help="SHA-256 of the frozen trial definition")
    args = parser.parse_args()
    output = args.run_dir.resolve()
    if not output.is_relative_to(ROOT / "runs"):
        parser.error("use a fresh directory under runs")
    if args.execute_config:
        execute(output, args.execute_config)
    else:
        freeze(output)


if __name__ == "__main__":
    main()
