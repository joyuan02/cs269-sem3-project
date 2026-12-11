"""Independently replay a completed mapping pilot using its saved databases and responses."""

import argparse
from collections import Counter
from dataclasses import replace
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory

from dynamic_sql import build_request, parse_query
from engine import Query, ToolSession, context_key, validate_parameter_contract
from fixtures import build_tasks
from isolated_sql import IsolatedToolSession
from mapped_schema import validate_mapping
from rename_fixtures import COLUMN_RENAMES, TABLE_RENAMES, _replace_documentation
from run_builder_pilot import checked_history, read
from run_dynamic_pilot import EFFORT, MAX_TOKENS, MODEL, ROOT, digest, save
from run_update_pilot import ENROLL, select_history


ARMS = ("native_cache", "mapped_cache", "mapped_builder")
PAIR_ORDER = (("revenue", "table_only"), ("inventory", "column_only"),
              ("revenue", "column_only"), ("inventory", "table_only"))
UPDATE = ROOT / "runs" / "update-dev-20261118"


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def oracle_mapping(schema, family, condition):
    table_names = TABLE_RENAMES[family] if condition == "table_only" else {}
    column_names = COLUMN_RENAMES[family] if condition == "column_only" else {}
    return {
        "tables": {t["name"]: table_names.get(t["name"], t["name"]) for t in schema},
        "columns": {
            t["name"]: {c["name"]: column_names.get(c["name"], c["name"]) for c in t["columns"]}
            for t in schema
        },
    }


def checked_inputs(directory, templates):
    config = read(directory / "config.json")
    archived = directory / "source_snapshot"
    expected = config["sources_sha256"]
    require({p.name: digest(p) for p in archived.glob("*.py")} == expected, "source archive changed")
    promoted = read(UPDATE / "summary.json")["promoted"]
    require(digest(UPDATE / promoted["path"]) == promoted["sha256"] == config["builder_sha256"],
            "promoted program fingerprint mismatch")
    require(config["seed_history_sha256"] == digest(ROOT / "runs/dynamic-dev-20261118/verified_history.json")
            and config["enrollment_sha256"] == digest(UPDATE / "new_verified_history.json"),
            "prefix fingerprints differ")
    history = checked_history(templates)
    enrolled = read(UPDATE / "new_verified_history.json")
    require(len(enrolled) == len(ENROLL), "incomplete enrollment prefix")
    for name, record in zip(ENROLL, enrolled, strict=True):
        original = templates[name]
        session = IsolatedToolSession(original)
        observation = session.inspect()
        require(record["observation"] == observation and
                session.verify(session.execute(Query(record["sql"], observation["request"]["parameters"]))),
                f"prefix witness failed for {name}")
    return history + enrolled


def make_case(directory, templates, family, kind, rule):
    suffix = "new_schema_fresh" if rule == "base" else "schema_and_contract"
    original = templates[f"{family}_{suffix}"]
    saved_original = directory / "fixtures" / original.db_path.name
    require(digest(original.db_path) == digest(saved_original), "canonical database differs")
    canonical = ToolSession(replace(original, db_path=saved_original)).inspect()
    renames = TABLE_RENAMES[family] if kind == "table_only" else COLUMN_RENAMES[family]
    task = replace(original, case_id=f"{family}_{kind}_{rule}",
                   db_path=directory / "renamed" / f"{family}_{kind}.sqlite",
                   documentation=_replace_documentation(original.documentation, renames))
    return task, canonical, ToolSession(task).inspect()


def audit_fallback(directory, row, observation, history, task):
    folder = directory / "fallback" / f"{row['case']}__{row['arm']}"
    if not folder.is_dir():
        require(row["api_calls"] == 0, f"missing fallback records {folder.name}")
        return 0, 0
    details = sorted(folder.glob("attempt-*.result.json"))
    require(1 <= len(details) <= 2, f"unexpected number of fallback records {folder.name}")
    calls = tokens = 0
    feedback = attempted = None
    for index, file in enumerate(details, 1):
        stem = folder / f"attempt-{index}"
        result = read(file)
        wanted = build_request(observation, history=select_history(task, history),
                               model=MODEL, effort=EFFORT, max_tokens=MAX_TOKENS,
                               repair_reason=feedback, previous_sql=attempted)
        require(read(stem.with_suffix(".request.json")) == wanted,
                f"prompt differs from reconstruction: {folder.name}/{index}")
        calls += result.get("transport", {}).get("api_request_attempts", 0)
        tokens += (result.get("usage") or {}).get("total_tokens", 0)
        status = result["status"]
        if status == "invalid_output":
            feedback, attempted = "invalid_output", None
        elif status in {"verified", "verifier_rejected", "sql_execution_failed"}:
            reply = stem.with_suffix(".response.txt").read_text(encoding="utf-8")
            attempted = parse_query(observation, reply).sql
            require(attempted == result["query"]["sql"], f"logged SQL differs from response {folder.name}")
            if status == "verified":
                require(row["verified"] and row["canonical_sql"] == attempted and index == len(details),
                        f"verified fallback does not match saved policy query {folder.name}")
            feedback = "sql_error" if status == "sql_execution_failed" else "verifier_rejected"
    require(calls == row["api_calls"], f"API count mismatch: {folder.name}")
    return calls, tokens


def audit(directory, templates):
    summary = read(directory / "summary.json")
    config = read(directory / "config.json")
    require(summary["status"] == "completed", "run is incomplete")
    prefix = checked_inputs(directory, templates)
    rows = summary["rows"]
    histories = {arm: list(prefix) for arm in ARMS}
    caches = {arm: {context_key(r["observation"]): r["sql"] for r in prefix} for arm in ARMS}
    ordered = [f"{fam}_{kind}_{rule}" for fam, kind in PAIR_ORDER for rule in ("base", "changed")]
    require(list(dict.fromkeys(row["case"] for row in rows)) == ordered, "unexpected episode ordering")
    require([(r["case"], r["arm"]) for r in rows] ==
            [(case, arm) for case in ordered for arm in config["order"][case]], "arm order changed")
    require(Counter((r["case"], r["arm"]) for r in rows) ==
            Counter((case, arm) for case in ordered for arm in ARMS), "missing or duplicate policy episode")
    cases = {}
    stale = {}
    verified_counts, hit_counts, api_counts = Counter(), Counter(), Counter()
    tokens_by_arm = Counter()
    seen_maps = {arm: set() for arm in ARMS}
    tokens = 0
    for row in rows:
        case, family, kind, rule, arm = (row[k] for k in ("case", "family", "rename_kind", "rule", "arm"))
        if case not in cases:
            cases[case] = make_case(directory, templates, family, kind, rule)
        task, canonical, physical = cases[case]
        require(case == task.case_id and digest(task.db_path) == row["snapshot_sha256"],
                f"snapshot mismatch: {case}")
        mapped = arm != "native_cache"
        if mapped:
            expected = oracle_mapping(canonical["schema"], family, kind)
            require(row["mapping"] == expected, f"map differs from author key: {case}/{arm}")
            adapter = validate_mapping(canonical, physical, expected)
            require(row["map_hit"] == ((family, kind) in seen_maps[arm]), f"map lookup mismatch: {case}/{arm}")
            seen_maps[arm].add((family, kind))
        else:
            require(row.get("mapping") is None, f"unexpected map: {case}/{arm}")
        obs = canonical if mapped else physical
        cache = caches[arm]
        key = context_key(obs)
        require(row["policy_context_key"] == key, f"saved policy key differs: {case}/{arm}")
        cached = cache.get(key)
        require(row["hit"] == (cached is not None), f"cache hit mismatch: {case}/{arm}")
        hit_counts[arm] += bool(row["hit"])
        calls, usage = audit_fallback(directory, row, obs, histories[arm], task)
        api_counts[arm] += calls
        tokens += usage
        tokens_by_arm[arm] += usage
        require(usage == row["total_tokens"], f"token count mismatch: {case}/{arm}")
        require(bool(row["measurement"]["witness_found"]) == row["verified"],
                f"episode witness mismatch: {case}/{arm}")
        if not row["verified"]:
            if cached is not None:
                del cache[key]
            continue
        query = Query(row["canonical_sql"], row["parameters"])
        validate_parameter_contract(obs, query)
        if cached is not None and calls == 0:
            require(query.sql == cached, f"cache hit SQL differs from preceding witness: {case}/{arm}")
        replay = adapter.adapt(query) if mapped else query
        require(replay == Query(row["physical_sql"], row["parameters"]), f"wrapped SQL mismatch: {case}/{arm}")
        session = IsolatedToolSession(task)
        require(session.verify(session.execute(replay)), f"independent SQL replay failed: {case}/{arm}")
        verified_counts[arm] += 1
        cache[key] = query.sql
        histories[arm].append({"observation": obs, "sql": query.sql})
        if arm == "mapped_cache" and rule == "base":
            stale[(family, kind)] = replay

    rejected = []
    for (family, kind), query in stale.items():
        case = f"{family}_{kind}_changed"
        changed, _, _ = cases[case]
        base = cases[f"{family}_{kind}_base"][0]
        require(base.db_path == changed.db_path and base.expected_rows != changed.expected_rows,
                f"rule contrast is not identifiable: {case}")
        session = IsolatedToolSession(changed)
        require(not session.verify(session.execute(query)), f"stale query passed changed rule: {case}")
        rejected.append(case)
    require(len(rejected) == 4, "incomplete four-pair stale-query control")
    prior_initial = read(ROOT / "runs/builder-dev-20261118/summary.json")["construction_elapsed_seconds"]
    prior_update = read(UPDATE / "summary.json")["update_seconds"]
    for arm in ARMS:
        selected = [r for r in rows if r["arm"] == arm]
        totals = summary["totals"][arm]
        seconds = sum(r["measurement"]["capped_solve_seconds"] + r["cache_maintenance_seconds"]
                      for r in selected)
        construction = prior_initial + prior_update if arm == "mapped_builder" else 0
        require(totals["verified"] == verified_counts[arm] and totals["tasks"] == len(selected) and
                totals["total_tokens"] == tokens_by_arm[arm] and totals["api_calls"] == api_counts[arm] and
                isclose(totals["evaluation_seconds"], seconds) and
                isclose(totals["program_construction_seconds"], construction) and
                isclose(totals["total_seconds"], construction + seconds), f"ledger mismatch: {arm}")
    return {"status": "verified", "episode_count": len(rows), "verified_sql_replays": dict(verified_counts),
            "cache_hits_reconstructed": dict(hit_counts), "api_calls_from_attempt_logs": dict(api_counts),
            "tokens_from_attempt_logs": tokens, "stale_rules_rejected": rejected, "prefix_records": len(prefix),
            "maps_compared_to_fixture_key": len({(r["family"], r["rename_kind"]) for r in rows}),
            "archived_source_hashes_match": True, "fallback_requests_reconstructed_from_public_history": True,
            "per_policy_ledger_reconciled": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    directory = parser.parse_args().run_dir.resolve()
    with TemporaryDirectory() as working:
        templates = {t.case_id: t for t in build_tasks(Path(working))}
        result = audit(directory, templates)
    save(directory / "audit.json", result)
    print(result)


if __name__ == "__main__":
    main()
