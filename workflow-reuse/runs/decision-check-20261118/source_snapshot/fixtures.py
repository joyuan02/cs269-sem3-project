"""Developer-visible SQLite pilot fixtures and independent Python result oracles.

These cases are diagnostic development material, not a held-out evaluation set.
The oracle works on logical records and does not execute report SQL.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
import sqlite3


@dataclass
class Task:
    case_id: str
    family: str
    stage: str
    schema_variant: str
    contract_variant: str
    request: dict
    documentation: str
    db_path: Path
    expected_columns: list[str]
    expected_rows: list[tuple]
    oracle_records: dict


def _revenue_records(seed: int) -> dict:
    return {
        "customers": [
            {"customer_id": key, "name": name}
            for key, name in [
                ("C001", "Aster"), ("C010", "Birch"),
                ("C100", "Cedar"), ("C200", "No qualifying sales"),
            ]
        ],
        "orders": [
            {"order_id": key, "customer_id": customer, "state": state,
             "ordered_at": at, "gross_cents": cents}
            for key, customer, state, at, cents in [
                ("O01", "C001", "paid", "2026-10-01T00:00:00", 1000 + 17 * seed),
                ("O02", "C001", "paid", "2026-10-12T09:00:00", 2200 + 11 * seed),
                ("O03", "C010", "paid", "2026-10-31T23:59:59", 900 + 13 * seed),
                ("O04", "C010", "paid", "2026-11-01T00:00:00", 4000 + seed),
                ("O05", "C010", "pending", "2026-10-18T12:00:00", 8000 + seed),
                ("O06", "C100", "paid", "2026-09-30T23:59:59", 5000 + seed),
                ("O07", "C100", "paid", "2026-10-25T08:30:00", 650 + 19 * seed),
            ]
        ],
        "refunds": [
            {"refund_id": key, "order_id": order, "state": state,
             "created_at": at, "cents": cents}
            for key, order, state, at, cents in [
                ("R01", "O01", "succeeded", "2026-10-03T00:00:00", 100 + 3 * seed),
                ("R02", "O01", "succeeded", "2026-11-03T00:00:00", 50 + seed),
                ("R03", "O01", "pending", "2026-10-04T00:00:00", 900 + seed),
                ("R04", "O02", "succeeded", "2026-10-13T00:00:00", 200 + 2 * seed),
                ("R05", "O02", "succeeded", "2026-11-01T00:00:00", 25 + seed),
                ("R06", "O03", "succeeded", "2026-10-31T23:59:59", 30 + seed),
                ("R07", "O05", "succeeded", "2026-10-20T00:00:00", 6000 + seed),
                ("R08", "O04", "succeeded", "2026-11-02T00:00:00", 500 + seed),
            ]
        ],
    }


def _inventory_records(seed: int) -> dict:
    return {
        "pairs": [("001", "north"), ("001", "south"), ("010", "north"),
                  ("042", "north"), ("099", "south")],
        "snapshots": [
            {"snapshot_id": key, "sku": sku, "warehouse": warehouse,
             "observed_at": at, "sequence": sequence, "on_hand": amount}
            for key, sku, warehouse, at, sequence, amount in [
                ("S01", "001", "north", "2026-10-01T00:00:00", 1, 8 + seed),
                ("S02", "001", "north", "2026-10-31T12:00:00", 1, 10 + seed),
                ("S03", "001", "north", "2026-10-31T12:00:00", 2, 11 + 2 * seed),
                ("S04", "001", "north", "2026-10-31T12:00:01", 3, 100 + seed),
                ("S05", "001", "south", "2026-10-20T10:00:00", 1, 7 + seed),
                ("S06", "010", "north", "2026-10-30T10:00:00", 1, 5 + 3 * seed),
                ("S07", "099", "south", "2026-11-01T00:00:00", 1, 200 + seed),
            ]
        ],
        "reservations": [
            {"reservation_id": key, "sku": sku, "warehouse": warehouse,
             "quantity": amount, "created_at": start, "released_at": end}
            for key, sku, warehouse, amount, start, end in [
                ("A01", "001", "north", 2 + seed, "2026-10-01T00:00:00", None),
                ("A02", "001", "north", 3, "2026-10-31T12:00:00", None),
                ("A03", "001", "north", 4, "2026-10-01T00:00:00", "2026-10-31T12:00:00"),
                ("A04", "001", "north", 90, "2026-10-31T12:00:01", None),
                ("A05", "001", "north", 80, "2026-10-01T00:00:00", "2026-10-30T00:00:00"),
                ("A06", "001", "south", 1, "2026-10-10T00:00:00", "2026-11-01T00:00:00"),
                ("A07", "042", "north", 2, "2026-10-10T00:00:00", None),
            ]
        ],
    }


def revenue_oracle(records: dict, request: dict) -> list[tuple]:
    """Sum eligible logical orders/refunds; no query generator is involved."""
    parameters, rules = request["parameters"], request["rules"]
    start, end = parameters["start"], parameters["end"]
    totals = {row["customer_id"]: 0 for row in records["customers"]}
    for order in records["orders"]:
        if order["state"] != rules["paid_state"]:
            continue
        if not start <= order["ordered_at"] < end:
            continue
        value = order["gross_cents"]
        for refund in records["refunds"]:
            if refund["order_id"] != order["order_id"]:
                continue
            if refund["state"] != rules["refund_state"]:
                continue
            if rules["refund_time"] == "before_report_end" and refund["created_at"] >= end:
                continue
            value -= refund["cents"]
        totals[order["customer_id"]] += value
    return sorted(totals.items())


def inventory_oracle(records: dict, request: dict) -> list[tuple]:
    """Choose a logical snapshot per pair, then subtract eligible reservations."""
    cutoff, metric = request["parameters"]["cutoff"], request["rules"]["metric"]
    result = []
    for sku, warehouse in sorted(records["pairs"]):
        candidates = [row for row in records["snapshots"]
                      if (row["sku"], row["warehouse"]) == (sku, warehouse)
                      and row["observed_at"] <= cutoff]
        if candidates:
            latest = max(candidates, key=lambda row: (row["observed_at"], row["sequence"]))
            value = latest["on_hand"]
        else:
            value = request["rules"]["missing_snapshot"]
        if metric == "available":
            for reservation in records["reservations"]:
                if (reservation["sku"], reservation["warehouse"]) != (sku, warehouse):
                    continue
                if reservation["created_at"] > cutoff:
                    continue
                if reservation["released_at"] is not None and reservation["released_at"] <= cutoff:
                    continue
                value -= reservation["quantity"]
        result.append((sku, warehouse, value))
    return result


REVENUE_DOCS = {
    "v1": """customers(customer_id,name) lists every customer, including customers with no sales.
orders(order_id,customer_id,state,ordered_at,gross_cents) contains one row per order.
refunds(refund_id,order_id,state,created_at,cents) contains one row per refund; an order
can have several refunds. gross_cents and cents are integer USD minor units. Customer
IDs are text. ordered_at and created_at are ISO-8601 timestamps in the same timezone.""",
    "v2": """accounts(account_key,display_name) lists every customer. account_key is the customer ID.
sales(order_key,account_key,payment_state,placed_at) contains one row per order.
sale_totals(order_key,cents) contains exactly one gross order amount per sale in integer
USD minor units. reimbursements(refund_key,order_key,refund_state,recorded_at,cents)
contains one row per refund in integer USD minor units; several refunds can refer to
one sale. payment_state is the order state, refund_state the refund state, placed_at
the order timestamp, and recorded_at the refund timestamp. IDs are text. All timestamps
use ISO-8601 in the same timezone.""",
    "v3": """clients(client_key,label) lists every customer. client_key is the customer ID.
invoices(invoice_key,client_key,payment_state,placed_at,gross_major) contains one row per
order. gross_major is a TEXT decimal amount in USD major units with exactly two decimal
places (1 USD = 100 cents). credit_notes(credit_key,invoice_key,state,recorded_at,amount_major)
contains one row per refund; amount_major uses the same major-unit representation.
Several refunds can refer to one invoice. payment_state is the order state; state in
credit_notes is the refund state. placed_at is the order timestamp, recorded_at the
refund timestamp. IDs are text, and timestamps are ISO-8601 in the same timezone.""",
}

INVENTORY_DOCS = {
    "v1": """tracked_pairs(sku,warehouse) lists every SKU/warehouse pair to report; both keys
are TEXT and leading zeros are significant. snapshots(snapshot_id,sku,warehouse,
observed_at,sequence,on_hand) stores complete stock levels, not changes. Several
snapshots can share observed_at: the greatest sequence wins. reservations(reservation_id,
sku,warehouse,quantity,created_at,released_at) stores reserved units; released_at can
be NULL. Amounts are integer units. Timestamps use ISO-8601 in the same timezone.""",
    "v2": """catalogue_pairs(item_code,site_code) lists every pair to report; item_code is SKU,
site_code is warehouse. Both keys are TEXT and leading zeros are significant.
stock_observations(observation_key,item_code,site_code,recorded_at,revision) identifies
stock snapshots. stock_levels(observation_key,units) contains exactly one complete
stock level per observation. recorded_at is the snapshot timestamp; greatest revision
breaks timestamp ties. allocations(allocation_key,item_code,site_code,units,opened_at,
closed_at) stores reservations. opened_at is creation time, closed_at is release time
and can be NULL. All amounts are integer units. Timestamps are ISO-8601 in one timezone.""",
    "v3": """tracked_pairs(sku,warehouse) lists every pair to report; keys are TEXT and leading
zeros are significant. stock_events(event_id,sku,warehouse,event_at,sequence,delta_units)
stores changes, not complete snapshots. Each pair starts at zero before its first
event. Its stock at cutoff is the sum of delta_units for events with event_at <= cutoff;
all events at an included timestamp count. sequence orders events sharing a timestamp.
reservations(reservation_id,sku,warehouse,quantity,created_at,released_at) stores reserved
units; released_at can be NULL. All amounts are integer units. Timestamps use ISO-8601
in the same timezone.""",
}


def _major(cents: int) -> str:
    return format(Decimal(cents) / Decimal(100), ".2f")


def _insert(connection: sqlite3.Connection, table: str, rows: list[tuple]) -> None:
    if rows:
        placeholders = ",".join("?" for _ in rows[0])
        connection.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)


def _revenue_db(connection: sqlite3.Connection, records: dict, schema: str) -> None:
    if schema == "v1":
        connection.executescript("""
            CREATE TABLE customers(customer_id TEXT PRIMARY KEY,name TEXT NOT NULL);
            CREATE TABLE orders(order_id TEXT PRIMARY KEY,customer_id TEXT NOT NULL,
              state TEXT NOT NULL,ordered_at TEXT NOT NULL,gross_cents INTEGER NOT NULL);
            CREATE TABLE refunds(refund_id TEXT PRIMARY KEY,order_id TEXT NOT NULL,
              state TEXT NOT NULL,created_at TEXT NOT NULL,cents INTEGER NOT NULL);
        """)
        _insert(connection, "customers", [(r["customer_id"], r["name"]) for r in records["customers"]])
        _insert(connection, "orders", [(r["order_id"], r["customer_id"], r["state"],
                r["ordered_at"], r["gross_cents"]) for r in records["orders"]])
        _insert(connection, "refunds", [(r["refund_id"], r["order_id"], r["state"],
                r["created_at"], r["cents"]) for r in records["refunds"]])
    elif schema == "v2":
        connection.executescript("""
            CREATE TABLE accounts(account_key TEXT PRIMARY KEY,display_name TEXT NOT NULL);
            CREATE TABLE sales(order_key TEXT PRIMARY KEY,account_key TEXT NOT NULL,
              payment_state TEXT NOT NULL,placed_at TEXT NOT NULL);
            CREATE TABLE sale_totals(order_key TEXT PRIMARY KEY,cents INTEGER NOT NULL);
            CREATE TABLE reimbursements(refund_key TEXT PRIMARY KEY,order_key TEXT NOT NULL,
              refund_state TEXT NOT NULL,recorded_at TEXT NOT NULL,cents INTEGER NOT NULL);
        """)
        _insert(connection, "accounts", [(r["customer_id"], r["name"]) for r in records["customers"]])
        _insert(connection, "sales", [(r["order_id"], r["customer_id"], r["state"],
                r["ordered_at"]) for r in records["orders"]])
        _insert(connection, "sale_totals", [(r["order_id"], r["gross_cents"]) for r in records["orders"]])
        _insert(connection, "reimbursements", [(r["refund_id"], r["order_id"], r["state"],
                r["created_at"], r["cents"]) for r in records["refunds"]])
    elif schema == "v3":
        connection.executescript("""
            CREATE TABLE clients(client_key TEXT PRIMARY KEY,label TEXT NOT NULL);
            CREATE TABLE invoices(invoice_key TEXT PRIMARY KEY,client_key TEXT NOT NULL,
              payment_state TEXT NOT NULL,placed_at TEXT NOT NULL,gross_major TEXT NOT NULL);
            CREATE TABLE credit_notes(credit_key TEXT PRIMARY KEY,invoice_key TEXT NOT NULL,
              state TEXT NOT NULL,recorded_at TEXT NOT NULL,amount_major TEXT NOT NULL);
        """)
        _insert(connection, "clients", [(r["customer_id"], r["name"]) for r in records["customers"]])
        _insert(connection, "invoices", [(r["order_id"], r["customer_id"], r["state"],
                r["ordered_at"], _major(r["gross_cents"])) for r in records["orders"]])
        _insert(connection, "credit_notes", [(r["refund_id"], r["order_id"], r["state"],
                r["created_at"], _major(r["cents"])) for r in records["refunds"]])
    else:
        raise ValueError(schema)


def _inventory_db(connection: sqlite3.Connection, records: dict, schema: str) -> None:
    reservation_rows = [(r["reservation_id"], r["sku"], r["warehouse"], r["quantity"],
                         r["created_at"], r["released_at"]) for r in records["reservations"]]
    if schema in {"v1", "v3"}:
        connection.executescript("""
            CREATE TABLE tracked_pairs(sku TEXT NOT NULL,warehouse TEXT NOT NULL,
              PRIMARY KEY(sku,warehouse));
            CREATE TABLE reservations(reservation_id TEXT PRIMARY KEY,sku TEXT NOT NULL,
              warehouse TEXT NOT NULL,quantity INTEGER NOT NULL,created_at TEXT NOT NULL,
              released_at TEXT);
        """)
        _insert(connection, "tracked_pairs", records["pairs"])
        _insert(connection, "reservations", reservation_rows)
    if schema == "v1":
        connection.execute("""CREATE TABLE snapshots(snapshot_id TEXT PRIMARY KEY,sku TEXT NOT NULL,
            warehouse TEXT NOT NULL,observed_at TEXT NOT NULL,sequence INTEGER NOT NULL,
            on_hand INTEGER NOT NULL)""")
        _insert(connection, "snapshots", [(r["snapshot_id"], r["sku"], r["warehouse"],
                r["observed_at"], r["sequence"], r["on_hand"]) for r in records["snapshots"]])
    elif schema == "v2":
        connection.executescript("""
            CREATE TABLE catalogue_pairs(item_code TEXT NOT NULL,site_code TEXT NOT NULL,
              PRIMARY KEY(item_code,site_code));
            CREATE TABLE stock_observations(observation_key TEXT PRIMARY KEY,item_code TEXT NOT NULL,
              site_code TEXT NOT NULL,recorded_at TEXT NOT NULL,revision INTEGER NOT NULL);
            CREATE TABLE stock_levels(observation_key TEXT PRIMARY KEY,units INTEGER NOT NULL);
            CREATE TABLE allocations(allocation_key TEXT PRIMARY KEY,item_code TEXT NOT NULL,
              site_code TEXT NOT NULL,units INTEGER NOT NULL,opened_at TEXT NOT NULL,closed_at TEXT);
        """)
        _insert(connection, "catalogue_pairs", records["pairs"])
        _insert(connection, "stock_observations", [(r["snapshot_id"], r["sku"], r["warehouse"],
                r["observed_at"], r["sequence"]) for r in records["snapshots"]])
        _insert(connection, "stock_levels", [(r["snapshot_id"], r["on_hand"]) for r in records["snapshots"]])
        _insert(connection, "allocations", reservation_rows)
    elif schema == "v3":
        connection.execute("""CREATE TABLE stock_events(event_id TEXT PRIMARY KEY,sku TEXT NOT NULL,
            warehouse TEXT NOT NULL,event_at TEXT NOT NULL,sequence INTEGER NOT NULL,
            delta_units INTEGER NOT NULL)""")
        events = []
        for sku, warehouse in records["pairs"]:
            previous = 0
            snapshots = sorted(
                [r for r in records["snapshots"] if (r["sku"], r["warehouse"]) == (sku, warehouse)],
                key=lambda r: (r["observed_at"], r["sequence"]),
            )
            for row in snapshots:
                events.append((row["snapshot_id"], sku, warehouse, row["observed_at"],
                               row["sequence"], row["on_hand"] - previous))
                previous = row["on_hand"]
        _insert(connection, "stock_events", events)
    else:
        raise ValueError(schema)


def build_tasks(root: Path) -> list[Task]:
    """Create sixteen labeled pilot cases. Labels are for analysis, not runtime input.

    Rebuilding replaces only databases with the exact sixteen generated filenames.
    No remote data, model calls, or held-out research splits are accessed.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    conditions = [
        ("dev_seed", "dev", "v1", "base", 0),
        ("dev_fresh", "dev", "v1", "base", 1),
        ("new_data", "diagnostic", "v1", "base", 2),
        ("new_schema", "diagnostic", "v2", "base", 2),
        ("new_contract", "diagnostic", "v1", "changed", 2),
        ("new_representation", "diagnostic", "v3", "base", 2),
        ("new_schema_fresh", "diagnostic", "v2", "base", 3),
        ("schema_and_contract", "diagnostic", "v2", "changed", 3),
    ]
    result = []
    for family in ("revenue", "inventory"):
        for condition, stage, schema, contract, seed in conditions:
            case_id = f"{family}_{condition}"
            db_path = root / f"{case_id}.sqlite"
            # A temporary in-memory database prevents partial stale fixture content.
            connection = sqlite3.connect(":memory:")
            if family == "revenue":
                records = _revenue_records(seed)
                request = {
                    "report_kind": "net_customer_revenue",
                    "parameters": {"start": "2026-10-01T00:00:00", "end": "2026-11-01T00:00:00"},
                    "rules": {
                        "paid_state": "paid", "refund_state": "succeeded",
                        "refund_time": "all_successful" if contract == "base" else "before_report_end",
                        "include_zero_customers": True,
                    },
                    "description": "For every listed customer, sum gross amounts of paid orders with "
                        "start <= order timestamp < end, then subtract eligible successful refunds "
                        "of only those orders. all_successful includes refunds regardless of time; "
                        "before_report_end includes only refunds with refund timestamp < end. "
                        "Do not count pending orders or refunds. "
                        "Return customer_id (TEXT) and net_cents (INTEGER), including zero customers, "
                        "sorted ascending by customer_id. Do not clamp negative amounts.",
                }
                documentation = REVENUE_DOCS[schema]
                columns = ["customer_id", "net_cents"]
                expected = revenue_oracle(records, request)
                _revenue_db(connection, records, schema)
            else:
                records = _inventory_records(seed)
                request = {
                    "report_kind": "inventory_at_cutoff",
                    "parameters": {"cutoff": "2026-10-31T12:00:00"},
                    "rules": {
                        "metric": "on_hand" if contract == "base" else "available",
                        "missing_snapshot": 0,
                        "latest_order": ["observed_at", "sequence"],
                        "active_reservations": "created_at<=cutoff and (released_at is null or released_at>cutoff)",
                    },
                    "description": "Report every listed SKU/warehouse pair at cutoff. For snapshot "
                        "storage, choose the latest snapshot with timestamp <= cutoff separately "
                        "for each pair; greatest sequence breaks equal-timestamp ties. For event "
                        "storage, sum all changes with timestamp <= cutoff from an initial zero. "
                        "Missing stock is zero. metric=on_hand reports that stock; metric=available "
                        "subtracts reservations created at or before cutoff and not yet released "
                        "at cutoff (NULL release or release strictly after cutoff). Do not clamp "
                        "negative stock. Return sku (TEXT), warehouse (TEXT), quantity (INTEGER), "
                        "sorted ascending by sku then warehouse. Leading zeros are significant.",
                }
                documentation = INVENTORY_DOCS[schema]
                columns = ["sku", "warehouse", "quantity"]
                expected = inventory_oracle(records, request)
                _inventory_db(connection, records, schema)
            connection.commit()
            output = sqlite3.connect(db_path)
            try:
                # backup replaces existing contents without deleting arbitrary paths.
                connection.backup(output)
            finally:
                output.close()
            connection.close()
            result.append(Task(case_id, family, stage, schema, contract, deepcopy(request),
                               documentation, db_path, columns, expected, deepcopy(records)))
    return result
