"""Public, pre-update witnesses for transferring a rule change between report layouts."""

import ast
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
from types import SimpleNamespace

from engine import Query, ToolSession, context_key, validate_parameter_contract


ROOT = Path(__file__).resolve().parents[1]
INITIAL = "runs/builder-dev-20261118"
DYNAMIC = "runs/dynamic-dev-20261118"
UPDATE = "runs/update-dev-20261118"
INVENTORY_HASH = "546cf7bbadd39abe6aaf4c7509b46778327d7a09db1fd86b3c8d0d1a482ea12f"
FAMILIES = {"revenue": "net_customer_revenue", "inventory": "inventory_at_cutoff"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def public_requests(source):
    """Read the historical public request literals without running any fixture or oracle."""
    factory = next(node for node in ast.parse(source).body
                   if isinstance(node, ast.FunctionDef) and node.name == "build_tasks")
    requests = {}
    for node in ast.walk(factory):
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)
                and any(isinstance(t, ast.Name) and t.id == "request" for t in node.targets)):
            continue
        for variant in ("base", "changed"):
            literal = deepcopy(node.value)
            # Only the public rule value varies in each pinned request declaration.
            rules = next(v for k, v in zip(literal.keys, literal.values) if ast.literal_eval(k) == "rules")
            switches = [(i, v) for i, v in enumerate(rules.values) if isinstance(v, ast.IfExp)]
            require(len(switches) == 1 and ast.unparse(switches[0][1].test) == "contract == 'base'",
                    "unexpected public rule declaration")
            i, switch = switches[0]
            rules.values[i] = switch.body if variant == "base" else switch.orelse
            request = ast.literal_eval(literal)
            requests[request["report_kind"], variant] = request
    require(len(requests) == 4, "expected two base and two changed public v1 requests")
    return requests


def builder_witnesses(raw):
    # The historical JSON contains later diagnostics too. Decode only the
    # regression section and the two v1 matched pairs; no cross-layout diagnosis
    # or test SQL is loaded into the source examples.
    text = raw.decode("utf-8")
    decoder = json.JSONDecoder()

    def field(name):
        start = re.search(r'^  "' + name + r'": ', text, re.MULTILINE).end()
        return decoder.raw_decode(text, start)[0]

    start = re.search(r'^  "diagnosis": \[', text, re.MULTILINE).end()
    end = text.index("\n  ],", start)
    diagnosis = {}
    for family in FAMILIES:
        for suffix in ("new_data", "new_contract"):
            case = f"{family}_{suffix}"
            marker = re.compile(r'^    \{\s*"task": "' + case + r'",', re.MULTILINE)
            matches = list(marker.finditer(text, start, end))
            require(len(matches) == 1, f"missing or repeated historical v1 diagnosis: {case}")
            diagnosis[case] = decoder.raw_decode(text, matches[0].start() + 4)[0]
    require(field("status") == "frozen" and field("frozen_candidate") == "candidate-1.py",
            "historical initial program was not frozen")
    regression, = field("regression_runs")
    return field("frozen_candidate_sha256"), regression, diagnosis


def load_inputs():
    """Return (SQL/observation triples by public context key, evaluation-only provenance)."""
    inventory = (ROOT / "repro/input-manifest.json").read_bytes()
    require(sha256(inventory).hexdigest() == INVENTORY_HASH, "frozen input manifest changed")
    frozen = json.loads(inventory)["files"]
    hashes = {}

    def fetch(name):
        data = (ROOT / name).read_bytes()
        actual = sha256(data).hexdigest()
        require(actual == frozen["workflow-reuse/" + name], f"archived bytes changed: {name}")
        hashes[name] = actual
        return data

    def record(name):
        return json.loads(fetch(name))

    fixture_source = fetch(f"{INITIAL}/source_snapshot/fixtures.py")
    requests = public_requests(fixture_source)
    old_hash, regression, diagnostics = builder_witnesses(fetch(f"{INITIAL}/summary.json"))
    program = fetch(f"{INITIAL}/candidate-1.py")
    require(old_hash == regression["candidate_sha256"] == sha256(program).hexdigest(),
            "source witnesses came from different programs")
    old_audit = record(f"{INITIAL}/audit.json")
    require(old_audit["frozen_candidate_hash_matched"], "original builder audit rejected the program")
    audited = {item["family"]: item for item in old_audit["matched_rule_checks"]}

    seed = record(f"{DYNAMIC}/verified_history.json")
    enrolled = record(f"{UPDATE}/new_verified_history.json")
    seed_cases = [f"{f}_{s}" for s in ("dev_seed", "dev_fresh") for f in FAMILIES]
    enrolled_cases = [f"{f}_{s}" for s in ("new_schema", "new_representation") for f in FAMILIES]
    by_seed = dict(zip(seed_cases, seed, strict=True))
    regression_rows = {r["task"]: r for r in regression["cases"]}
    require(set(regression_rows) == set(seed_cases), "expected four original regression cases")
    for folder, names, rows in ((DYNAMIC, seed_cases, seed), (UPDATE + "/enrollment", enrolled_cases, enrolled)):
        for case, row in zip(names, rows, strict=True):
            obs = row["observation"]
            require(set(obs) == {"schema", "request", "documentation", "output_columns"}
                    and obs["request"] == requests[FAMILIES[case.split("_")[0]], "base"],
                    "prefix contains non-public fields or an unexpected source contract")
            saved_obs = record(f"{folder}/{case}/observation.json")
            attempt = record(f"{folder}/{case}/attempt-1.result.json")
            require(obs == saved_obs and attempt["status"] == "verified" and attempt["attempt"] == 1
                    and attempt["query"] == {"sql": row["sql"], "parameters": obs["request"]["parameters"]},
                    f"prefix query does not match its witnessed execution: {case}")
            validate_parameter_contract(obs, Query(row["sql"], obs["request"]["parameters"]))
    require(len({context_key(r["observation"]) for r in seed + enrolled}) == 6,
            "unexpected overlap among prefix contracts")

    def verified_builder(row, obs):
        b = row["builder"]
        require(row["status"] == "verified" and b["kind"] == "ok" and row["measurement"]["witness_found"]
                and b["parameters"] == obs["request"]["parameters"], "missing original builder witness")
        validate_parameter_contract(obs, Query(b["sql"], b["parameters"]))
        return b["sql"]

    source = {}
    times = {}
    for family, kind in FAMILIES.items():
        base = by_seed[family + "_dev_seed"]["observation"]
        changed = deepcopy(base)
        changed["request"] = requests[kind, "changed"]
        base_sql = verified_builder(regression_rows[family + "_dev_seed"], base)
        fresh = by_seed[family + "_dev_fresh"]["observation"]
        require(context_key(fresh) == context_key(base)
                and verified_builder(regression_rows[family + "_dev_fresh"], fresh) == base_sql,
                "v1 regression SQL changed across the two base observations")
        check = audited[family]
        for suffix, obs in (("new_data", base), ("new_contract", changed)):
            case = f"{family}_{suffix}"
            row = diagnostics[case]
            filename = f"{INITIAL}/fixtures/{case}.sqlite"
            fetch(filename)
            require(row["snapshot_sha256"] == hashes[filename] == check["matched_snapshot_sha256"]
                    and check["old_rule_sql_rejected_under_new_rule"] and check["new_rule_frozen_program_reproduced"],
                    "v1 paired snapshot or independent witness check changed")
            task = SimpleNamespace(db_path=ROOT / filename, request=obs["request"],
                                   expected_columns=obs["output_columns"], documentation=obs["documentation"])
            require(ToolSession(task).inspect() == obs, "archived public schema differs from selected witness")
            sql = verified_builder(row, obs)
            if suffix == "new_data":
                require(sql == base_sql, "matched v1 base diagnosis differs from initial regression")
            else:
                require(sql != base_sql, "source rule change did not alter the witnessed SQL")
                source[kind] = (base, changed, base_sql, sql)
                measure = row["measurement"]
                elapsed = measure["time_to_witness_seconds"]
                require(0 < elapsed == measure["capped_solve_seconds"] <= measure["elapsed_seconds"],
                        "invalid source diagnosis time")
                times[family] = elapsed

    triples, source_keys = {}, {}
    for item in enrolled:
        target_base = item["observation"]
        base, changed, base_sql, changed_sql = source[target_base["request"]["report_kind"]]
        require(target_base["request"] == base["request"] and target_base["output_columns"] == base["output_columns"]
                and target_base["schema"] != base["schema"], "unpaired target base contract")
        target = deepcopy(target_base)
        target["request"]["rules"] = deepcopy(changed["request"]["rules"])
        key = context_key(target)
        require(key not in triples, "duplicate target public contract")
        triples[key] = {
            "source_base_sql": base_sql, "source_changed_sql": changed_sql, "target_base_sql": item["sql"],
            "source_base_observation": deepcopy(base), "source_changed_observation": deepcopy(changed),
            "target_base_observation": deepcopy(target_base),
        }
        source_keys[key] = {"source_base": context_key(base), "source_changed": context_key(changed),
                            "target_base": context_key(target_base)}
    return triples, {
        "input_sha256": hashes, "initial_candidate_sha256": old_hash, "source_public_keys": source_keys,
        "diagnostic_witness_seconds_by_family": times, "diagnostic_witness_seconds_total": sum(times.values()),
        "diagnostic_cost_scope": "Two historical time-to-witness measurements after initial construction. Shared "
                                 "sunk evidence if archived; charge collection separately when acquiring it anew.",
    }
