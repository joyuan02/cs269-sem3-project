"""Execute the frozen changed-rule coverage contrast, using verified SQL to replay fallbacks."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine import BudgetExceeded, ExactCodeCache, Query, context_key, validate_parameter_contract
from infer_schema_map import infer_mapping
from isolated_builder import IsolatedBuilderError, execute_builder
from isolated_sql import IsolatedSqlError, IsolatedToolSession, preflight_image
from mapped_schema import validate_mapping
from stream_cases import build_stream_task

PLAN = Path(__file__).with_name("coverage-plan.json")
PLAN_SHA256 = "4f3c7b40d842f92e722b0d9c5da8527dfe078629973ccba54ce01913a2de70c1"
STEP8 = ROOT / "runs/version-trial-20261118"
HISTORIES = ("runs/dynamic-dev-20261118/verified_history.json",
             "runs/update-dev-20261118/new_verified_history.json")
PROGRAMS = {"initial": "runs/builder-dev-20261118/candidate-1.py",
            "updated": "runs/update-dev-20261118/update-candidate-1.py"}
REGIMES = ("concentrated", "diverse")


def read(path):
    return json.loads(path.read_bytes())


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def value_hash(value):
    wire = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(wire.encode("utf-8")).hexdigest()


def load_inputs(plan):
    for name, expected in plan["input_sha256"].items():
        if file_hash(ROOT / name) != expected:
            raise ValueError(f"archived input fingerprint mismatch: {name}")
    prefix = [row for name in HISTORIES for row in read(ROOT / name)]
    if len(prefix) != 8 or len({context_key(row["observation"]) for row in prefix}) != 6:
        raise ValueError("expected eight prefix observations covering six cache entries")
    sources = {arm: (ROOT / source).read_text(encoding="utf-8") for arm, source in PROGRAMS.items()}
    config = read(STEP8 / "config.json")
    components = ("engine.py", "fixtures.py", "stream_cases.py", "isolated_sql.py", "sqlite_worker.py",
                  "isolated_builder.py", "builder_worker.py", "mapped_schema.py", "infer_schema_map.py")
    fingerprints = {name: file_hash(ROOT / name) for name in components}
    if any(config["sources_sha256"][k] != v for k, v in fingerprints.items()):
        raise ValueError("support code differs from the archived step-8 implementation")
    rows = read(STEP8 / "summary.json")["rows"]
    replays = {}
    receipts = {}
    for cell, case in plan["archived_first_fallback"].items():
        family, layout = plan["cells"][cell]
        first = next(r for r in rows if r["arm"] == "initial" and r["rule"] == plan["rule"]
                     and r["family"] == family and r["layout"] == layout)
        path = STEP8 / "initial/fallback" / f"{case}__mapped_builder" / "attempt-1.result.json"
        receipt = read(path)
        if (first["case"] != case or first["route"] != "dynamic" or not first["verified"]
                or first["hit"] or receipt["status"] != "verified" or receipt["attempt"] != 1
                or first["canonical_sql"] != receipt["query"]["sql"]
                or first["parameters"] != receipt["query"]["parameters"]):
            raise ValueError(f"first historical fallback witness differs: {case}")
        # The policy does not receive an experimental cell label to look up a query.
        key = first["policy_context_key"]
        replays[key] = (case, receipt["query"]["sql"])
        receipts[case] = {"path": path.relative_to(ROOT).as_posix(), "sha256": file_hash(path),
                          "public_contract_key": key}
    if len(replays) != 4:
        raise ValueError("expected four distinct public fallback contracts")
    return prefix, sources, replays, receipts, fingerprints, config["worker_image"]


def fresh_cache(prefix):
    cache = ExactCodeCache()
    for row in prefix:
        obs = row["observation"]
        cache.remember_verified(obs, Query(row["sql"], obs["request"]["parameters"]))
    return cache


def try_query(session, observation, adapter, query, route):
    attempt = {"route": route, "sql_sha256": sha256(query.sql.encode("utf-8")).hexdigest(),
               "verified": False}
    try:
        validate_parameter_contract(observation, query)
        projected = adapter.adapt(query)
        attempt["executed_sql_sha256"] = sha256(projected.sql.encode("utf-8")).hexdigest()
        report = session.execute(projected)
        attempt["report_sha256"] = value_hash([report.columns, report.rows])
        attempt["verified"] = session.verify(report)
        if not attempt["verified"]:
            attempt["error"] = "verification_failed"
    except IsolatedSqlError as exc:
        if exc.kind == "infrastructure":
            raise
        attempt["error"] = f"sql_{exc.kind}"
    except ValueError:
        attempt["error"] = "invalid_query_or_projection"
    except BudgetExceeded:
        attempt["error"] = "task_deadline"
    return attempt


def episode(task, prefix, cache, source, replays):
    session = IsolatedToolSession(task, budget_seconds=180)
    obs = session.inspect()
    # With names fixed, source layout is identified exactly from public information.
    peer = next(row["observation"] for row in prefix if row["observation"]["schema"] == obs["schema"]
                and row["observation"]["documentation"] == obs["documentation"])
    mapping = infer_mapping(peer, obs)
    if mapping is None:
        raise ValueError("identity counterpart could not be mapped from public inputs")
    adapter = validate_mapping(peer, obs, mapping)
    key = context_key(obs)
    query = cache.lookup(obs)
    hit = query is not None
    attempts = []
    builder = "not_called"
    if hit:
        route = "cache"
    else:
        route = "builder"
        try:
            result = execute_builder(source, obs)
            builder = result["kind"]
            if builder == "ok":
                query = Query(result["sql"], result["parameters"])
        except IsolatedBuilderError as exc:
            if exc.kind == "infrastructure":
                raise
            builder = exc.kind
    verified = False
    if query is not None:
        attempts.append(try_query(session, obs, adapter, query, route))
        verified = attempts[-1]["verified"]
        if hit and not verified:
            cache.forget(obs)
    if not verified:
        route = "fallback_replay"
        if key in replays:
            case, sql = replays[key]
            query = Query(sql, obs["request"]["parameters"])
            attempts.append(try_query(session, obs, adapter, query, route))
            attempts[-1]["archive_case"] = case
            verified = attempts[-1]["verified"]
        else:
            attempts.append({"route": route, "error": "no_archived_public_contract", "verified": False})
    if verified:
        cache.remember_verified(obs, query)
    return {"hit": hit, "route": route, "verified": verified, "builder": builder, "attempts": attempts,
            "public_contract_key": key}


def run_contrast(output_path):
    """Write deterministic JSON to a new file and return its JSON-serializable content."""
    output = Path(output_path)
    if output.exists():
        raise FileExistsError(f"choose a fresh output file: {output}")
    if file_hash(PLAN) != PLAN_SHA256:
        raise ValueError("the preregistered plan fingerprint differs")
    plan = read(PLAN)
    prefix, sources, replays, receipts, components, image = load_inputs(plan)
    if preflight_image() != image:
        raise ValueError("local worker image differs from step 8")
    rows = []
    comparisons = []
    with TemporaryDirectory(prefix="workflow-coverage-") as work:
        for block in plan["blocks"]:
            matched = {}
            tasks = {}
            for regime in REGIMES:
                caches = {arm: fresh_cache(prefix) for arm in PROGRAMS}
                by_arm = {arm: Counter({"cache": 0, "builder": 0, "fallback_replay": 0, "verified": 0})
                          for arm in PROGRAMS}
                for index, (cell, seed) in enumerate(zip(block[regime], block["seeds"], strict=True), 1):
                    family, layout = plan["cells"][cell]
                    if (cell, seed) not in tasks:
                        tasks[cell, seed] = build_stream_task(work, family, layout, plan["rule"], seed)
                    task = tasks[cell, seed]
                    db_hash = file_hash(task.db_path)
                    logical_hash = value_hash(task.oracle_records)
                    oracle_hash = value_hash([task.expected_columns, task.expected_rows])
                    evidence = (family, seed, logical_hash, oracle_hash, task.request["parameters"])
                    if index in matched and evidence != matched[index]:
                        raise ValueError("regimes are not paired on logical input, parameters and oracle")
                    matched[index] = evidence
                    arms = {}
                    for arm, source in sources.items():
                        result = episode(task, prefix, caches[arm], source, replays)
                        arms[arm] = result
                        by_arm[arm][result["route"]] += 1
                        by_arm[arm]["verified"] += int(result["verified"])
                    if file_hash(task.db_path) != db_hash:
                        raise ValueError("database snapshot mutated during the contrast")
                    rows.append({"block": block["id"], "regime": regime, "position": index,
                                 "cell": cell, "family": family, "layout": layout, "seed": seed,
                                 "parameters": task.request["parameters"], "db_sha256": db_hash,
                                 "logical_records_sha256": logical_hash, "oracle_report_sha256": oracle_hash,
                                 "arms": arms})
                actual = {arm: dict(counts) for arm, counts in by_arm.items()}
                predicted = plan["predicted_per_stream"][regime]
                comparisons.append({"block": block["id"], "regime": regime, "observed": actual,
                                    "predicted": predicted, "matched": actual == predicted})
    content = {"design": plan["design"], "plan_sha256": PLAN_SHA256, "worker_image": image,
               "inputs_sha256": plan["input_sha256"], "support_code_sha256": components,
               "fallback_receipts": receipts, "new_model_calls": 0, "comparisons": comparisons,
               "all_predictions_matched": all(r["matched"] for r in comparisons), "episodes": rows}
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8", newline="\n") as target:
        json.dump(content, target, ensure_ascii=False, allow_nan=False, indent=2)
        target.write("\n")
    return content


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    run_contrast(parser.parse_args().output)
