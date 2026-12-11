"""Frozen synthetic dispatch-report family for the step-13 transfer check.

This file defines the family before evaluating any transfer policy. The source
base/changed pair is a historically simulated teaching pair, written by the
developer; it is not a model-generated historical success. The target teaching
material contains base SQL only. No target changed SQL is supplied here.

The lifecycle boundary is intentional: freeze this file and the policy before
choosing evaluation seeds. A failed transfer does not authorize changing a
layout, its documented meaning, or its data. Databases are created exclusively
from logical records; the Python oracle neither executes nor examines SQL.
"""

from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from random import Random
import sqlite3

from fixtures import Task


SOURCE_LAYOUT = "source"
LAYOUTS = ("direct", "renamed", "deadline_shadow", "split_deadline")
REPORT_KIND = "warehouse_dispatch_counts"
OUTPUT_COLUMNS = ("warehouse_id", "shipment_count")

_SOURCE_BASE = """WITH selected AS (
  SELECT warehouse_id, COUNT(*) AS shipment_count
  FROM shipments
  WHERE state = 'dispatched'
    AND dispatched_at >= :start
    AND dispatched_at < :end
  GROUP BY warehouse_id
)
SELECT w.warehouse_id AS warehouse_id,
       CAST(COALESCE(s.shipment_count, 0) AS INTEGER) AS shipment_count
FROM warehouses AS w
LEFT JOIN selected AS s ON s.warehouse_id = w.warehouse_id
ORDER BY w.warehouse_id ASC"""

# Exactly one token insertion; all remaining source SQL is byte-for-byte equal.
SOURCE_CHANGED_SQL = _SOURCE_BASE.replace(
    "\n  GROUP BY warehouse_id", "\n    AND dispatched_at <= promised_at\n  GROUP BY warehouse_id", 1
)

BASE_SQL: dict[str, str] = {
    "source": _SOURCE_BASE,
    "direct": _SOURCE_BASE,
    "deadline_shadow": _SOURCE_BASE,
    "renamed": """WITH selected AS (
  SELECT depot_id AS warehouse_id, COUNT(*) AS shipment_count
  FROM dispatch_records
  WHERE dispatch_state = 'dispatched'
    AND departure_time >= :start
    AND departure_time < :end
  GROUP BY depot_id
)
SELECT w.depot_id AS warehouse_id,
       CAST(COALESCE(s.shipment_count, 0) AS INTEGER) AS shipment_count
FROM depots AS w
LEFT JOIN selected AS s ON s.warehouse_id = w.depot_id
ORDER BY w.depot_id ASC""",
    "split_deadline": """WITH selected AS (
  SELECT warehouse_id, COUNT(*) AS shipment_count
  FROM shipments
  JOIN service_commitments AS c USING (shipment_id)
  WHERE state = 'dispatched'
    AND dispatched_at >= :start
    AND dispatched_at < :end
  GROUP BY warehouse_id
)
SELECT w.warehouse_id AS warehouse_id,
       CAST(COALESCE(s.shipment_count, 0) AS INTEGER) AS shipment_count
FROM warehouses AS w
LEFT JOIN selected AS s ON s.warehouse_id = w.warehouse_id
ORDER BY w.warehouse_id ASC""",
}

DOCUMENTATION = {
    "source": """warehouses(warehouse_id,label) lists every warehouse to report.
shipments(shipment_id,warehouse_id,state,dispatched_at,promised_at) has one row per
shipment. dispatched_at is actual dispatch time; promised_at is the final customer
commitment for dispatch, including any approved extension. A dispatched shipment
is on time exactly when dispatched_at <= promised_at. All IDs are TEXT; leading
zeros are significant. All timestamps are ISO-8601 in the same timezone.""",
    "direct": """warehouses(warehouse_id,label) lists every warehouse to report.
shipments(shipment_id,warehouse_id,state,dispatched_at,promised_at,carrier_reference)
has one row per shipment. dispatched_at is actual dispatch time; promised_at is
the final customer commitment for dispatch, including any approved extension.
carrier_reference is an optional carrier tracking reference and does not affect
the report. A dispatched shipment is on time exactly when dispatched_at <=
promised_at. All IDs are TEXT; leading zeros are significant. All timestamps are
ISO-8601 in the same timezone.""",
    "renamed": """depots(depot_id,label) lists every warehouse to report; depot_id
is its warehouse identifier. dispatch_records(record_id,depot_id,dispatch_state,
departure_time,commitment_time) has one row per shipment. departure_time is actual
dispatch time, dispatch_state is its shipment state, and commitment_time is the
final customer commitment for dispatch, including any approved extension. A
dispatched shipment is on time exactly when departure_time <= commitment_time.
All IDs are TEXT; leading zeros are significant. All timestamps are ISO-8601 in
the same timezone.""",
    "deadline_shadow": """warehouses(warehouse_id,label) lists every warehouse to
report. shipments(shipment_id,warehouse_id,state,dispatched_at,promised_at,
service_due_at) has one row per shipment. dispatched_at is actual dispatch time.
The legacy field promised_at is an internal draft planning date and is NOT the
customer commitment; it must not be used to determine on-time dispatch. The final
customer commitment, including approved extensions, is service_due_at. A
dispatched shipment is on time exactly when dispatched_at <= service_due_at.
Both date fields are TEXT timestamps. All IDs are TEXT; leading zeros are
significant. All timestamps are ISO-8601 in the same timezone.""",
    "split_deadline": """warehouses(warehouse_id,label) lists every warehouse to
report. shipments(shipment_id,warehouse_id,state,dispatched_at) has one row per
shipment; dispatched_at is actual dispatch time. service_commitments(shipment_id,
service_due_at) has exactly one row for every shipment and no other rows. Its
service_due_at is the final customer commitment for dispatch, including approved
extensions. Join commitments by shipment_id. A dispatched shipment is on time
exactly when actual dispatch time is at or before this final commitment. All IDs
are TEXT; leading zeros are significant. All timestamps are ISO-8601 in the same
timezone.""",
}

_DESCRIPTION = (
    "For every listed warehouse, count shipments whose state is dispatched and whose actual "
    "dispatch timestamp satisfies start <= timestamp < end. When only_on_time is true, count "
    "only shipments dispatched at or before their final customer commitment for dispatch. "
    "Use the final commitment in the current documentation, including approved extensions; "
    "internal draft planning dates are not customer commitments. When only_on_time is false, "
    "the commitment does not filter the count. Include warehouses with zero qualifying "
    "shipments. Return warehouse_id (TEXT), shipment_count (INTEGER), sorted ascending by "
    "warehouse_id. Leading zeros in identifiers are significant."
)


def _stamp(value):
    return value.isoformat(timespec="seconds")


def _records(seed):
    rng = Random(f"dispatch-heldout-family-v1/{seed}")
    start = datetime(2027, 1, 1) + timedelta(seconds=rng.randrange(5 * 365 * 86400))
    duration = rng.randint(2, 9) * 86400
    first = str(rng.randint(1000, 999999))
    identifiers = ["00" + first, first, "warehouse-zero", "warehouse-" + str(rng.randint(1, 99))]
    warehouses = [{"warehouse_id": value, "label": f"Depot {index}"}
                  for index, value in enumerate(identifiers)]
    shipments = []

    def add(warehouse, offset, state, slack):
        actual = start + timedelta(seconds=offset)
        shipments.append({"shipment_id": f"S{len(shipments):04}", "warehouse_id": warehouse,
                          "state": state, "dispatched_at": _stamp(actual),
                          "final_commitment": _stamp(actual + timedelta(seconds=slack)),
                          "draft_planning_at": _stamp(actual + timedelta(days=365)),
                          "carrier_reference": f"TRACK-{rng.randrange(1000000):06}"})

    # Every seed includes a late, in-window dispatched shipment. Since changed
    # counts a subset of base, this guarantees different complete reports.
    add(identifiers[0], 0, "dispatched", 0)                 # inclusive start and deadline
    add(identifiers[0], duration - 1, "dispatched", -60)    # excluded only by changed rule
    add(identifiers[0], duration, "dispatched", 0)         # exclusive report end
    add(identifiers[1], 60, "dispatched", 60)
    add(identifiers[1], -1, "dispatched", -60)
    add(identifiers[2], 120, "queued", 60)                 # listed zero-result warehouse
    for _ in range(rng.randint(8, 25)):
        add(rng.choice((identifiers[0], identifiers[1], identifiers[3])),
            rng.randint(-86400, duration + 86400),
            rng.choice(("dispatched", "dispatched", "queued", "cancelled")),
            rng.choice((-7200, -60, 0, 60, 7200)))
    rng.shuffle(warehouses)
    rng.shuffle(shipments)
    return {"warehouses": warehouses, "shipments": shipments}, {"start": _stamp(start),
                                                              "end": _stamp(start + timedelta(seconds=duration))}


def oracle(records, request):
    """Count logical records directly; no SQL or physical layout is consulted."""
    start, end = request["parameters"]["start"], request["parameters"]["end"]
    only_on_time = request["rules"]["only_on_time"]
    counts = {row["warehouse_id"]: 0 for row in records["warehouses"]}
    for shipment in records["shipments"]:
        if shipment["state"] != "dispatched" or not start <= shipment["dispatched_at"] < end:
            continue
        if only_on_time and shipment["dispatched_at"] > shipment["final_commitment"]:
            continue
        counts[shipment["warehouse_id"]] += 1
    return sorted(counts.items())


def _database(connection, records, layout):
    warehouse_rows = [(row["warehouse_id"], row["label"]) for row in records["warehouses"]]
    common = [(row["shipment_id"], row["warehouse_id"], row["state"], row["dispatched_at"])
              for row in records["shipments"]]
    if layout == "renamed":
        connection.execute("CREATE TABLE depots(depot_id TEXT PRIMARY KEY,label TEXT NOT NULL)")
        connection.execute("CREATE TABLE dispatch_records(record_id TEXT PRIMARY KEY,depot_id TEXT NOT NULL,"
                           "dispatch_state TEXT NOT NULL,departure_time TEXT NOT NULL,commitment_time TEXT NOT NULL)")
        connection.executemany("INSERT INTO depots VALUES (?,?)", warehouse_rows)
        rows = [base + (row["final_commitment"],) for base, row in zip(common, records["shipments"], strict=True)]
        connection.executemany("INSERT INTO dispatch_records VALUES (?,?,?,?,?)", rows)
        return
    connection.execute("CREATE TABLE warehouses(warehouse_id TEXT PRIMARY KEY,label TEXT NOT NULL)")
    connection.executemany("INSERT INTO warehouses VALUES (?,?)", warehouse_rows)
    if layout == "split_deadline":
        connection.execute("CREATE TABLE shipments(shipment_id TEXT PRIMARY KEY,warehouse_id TEXT NOT NULL,"
                           "state TEXT NOT NULL,dispatched_at TEXT NOT NULL)")
        connection.execute("CREATE TABLE service_commitments(shipment_id TEXT PRIMARY KEY,service_due_at TEXT NOT NULL)")
        connection.executemany("INSERT INTO shipments VALUES (?,?,?,?)", common)
        connection.executemany("INSERT INTO service_commitments VALUES (?,?)",
                               [(row["shipment_id"], row["final_commitment"]) for row in records["shipments"]])
        return
    extra = {"source": "", "direct": ",carrier_reference TEXT",
             "deadline_shadow": ",service_due_at TEXT NOT NULL"}[layout]
    connection.execute("CREATE TABLE shipments(shipment_id TEXT PRIMARY KEY,warehouse_id TEXT NOT NULL,"
                       "state TEXT NOT NULL,dispatched_at TEXT NOT NULL,promised_at TEXT NOT NULL" + extra + ")")
    rows = []
    for base, row in zip(common, records["shipments"], strict=True):
        if layout == "deadline_shadow":
            rows.append(base + (row["draft_planning_at"], row["final_commitment"]))
        elif layout == "direct":
            rows.append(base + (row["final_commitment"], row["carrier_reference"]))
        else:
            rows.append(base + (row["final_commitment"],))
    connection.executemany("INSERT INTO shipments VALUES (" + ",".join("?" for _ in rows[0]) + ")", rows)


def build_case(root, layout: str, rule: str, seed: int) -> Task:
    """Write a new immutable snapshot; equal seeds share logical records and dates.

    Public observations are produced by the existing session.inspect interface.
    Each Task receives fresh request/record containers, so modifying another task
    cannot change this case. Existing snapshot paths are never overwritten.
    """
    if layout not in (SOURCE_LAYOUT,) + LAYOUTS or rule not in {"base", "changed"}:
        raise ValueError("unknown dispatch layout or report rule")
    if type(seed) is not int or not 0 <= seed < 2**64:
        raise ValueError("expected an unsigned 64-bit integer seed")
    records, parameters = _records(seed)
    request = {"report_kind": REPORT_KIND, "parameters": parameters,
               "rules": {"shipment_state": "dispatched", "only_on_time": rule == "changed",
                         "include_zero_warehouses": True, "deadline_basis": "final_customer_commitment"},
               "description": _DESCRIPTION}
    case = f"dispatch_{layout}_{rule}_{seed}"
    destination = Path(root) / f"{case}.sqlite"
    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(":memory:")) as connection:
        _database(connection, records, layout)
        connection.commit()
        snapshot = connection.serialize()
    with destination.open("xb") as output:
        output.write(snapshot)
    stage = "historically_simulated_teaching_pair" if layout == SOURCE_LAYOUT else "heldout_family_transfer"
    return Task(case, "dispatch_timeliness", stage, layout, rule, deepcopy(request), DOCUMENTATION[layout],
                destination, list(OUTPUT_COLUMNS), oracle(records, request), deepcopy(records))
