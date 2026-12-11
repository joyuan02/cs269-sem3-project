"""Matched development cases that change only physical SQLite identifiers."""

from collections import Counter
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import re
import shutil
import sqlite3

from engine import Query
from fixtures import Task


TABLE_RENAMES = {
    "revenue": {
        "accounts": "customer_directory", "sales": "purchase_log",
        "sale_totals": "purchase_values", "reimbursements": "refund_log",
    },
    "inventory": {
        "catalogue_pairs": "stock_index", "stock_observations": "count_log",
        "stock_levels": "count_values", "allocations": "hold_log",
    },
}
COLUMN_RENAMES = {
    "revenue": {
        "account_key": "buyer_ref", "display_name": "buyer_label", "order_key": "purchase_ref",
        "payment_state": "charge_status", "placed_at": "purchase_time", "refund_key": "refund_ref",
        "refund_state": "refund_status", "recorded_at": "refund_time_recorded", "cents": "value_minor",
    },
    "inventory": {
        "item_code": "product_ref", "site_code": "location_ref", "observation_key": "count_ref",
        "recorded_at": "count_time", "revision": "count_rank", "allocation_key": "hold_ref",
        "opened_at": "hold_start", "closed_at": "hold_end", "units": "level_amount",
    },
}


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _table_names(connection):
    return [name for name, in connection.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*' ORDER BY name"
    )]


def _table_columns(connection, table):
    return list(connection.execute(f"PRAGMA table_info({_quoted(table)})"))


def _replace_documentation(documentation, names):
    # The word "units" is both a physical column and an ordinary unit description.
    if "units" in names:
        documentation = re.sub(r"(?<=,)units(?=[,)])", names["units"], documentation)
        names = {old: new for old, new in names.items() if old != "units"}
    pattern = re.compile(r"\b(?:" + "|".join(re.escape(name) for name in names) + r")\b")
    return pattern.sub(lambda match: names[match[0]], documentation)


def _copy_and_rename(original, destination, table_names, column_names):
    with original.open("rb") as source, destination.open("xb") as target:
        shutil.copyfileobj(source, target)
    uri = original.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as before, closing(sqlite3.connect(destination)) as after:
        tables = _table_names(before)
        for table in tables:
            new_table = table_names.get(table, table)
            if new_table != table:
                after.execute(f"ALTER TABLE {_quoted(table)} RENAME TO {_quoted(new_table)}")
            columns = _table_columns(before, table)
            for _, column, *_ in columns:
                if column in column_names:
                    after.execute(f"ALTER TABLE {_quoted(new_table)} RENAME COLUMN "
                                  f"{_quoted(column)} TO {_quoted(column_names[column])}")
            expected_columns = [(cid, column_names.get(name, name), *rest) for cid, name, *rest in columns]
            if _table_columns(after, new_table) != expected_columns:
                raise ValueError(f"unexpected column metadata change in {new_table}")
            if Counter(before.execute(f"SELECT * FROM {_quoted(table)}")) != Counter(
                after.execute(f"SELECT * FROM {_quoted(new_table)}")
            ):
                raise ValueError(f"row data changed in {new_table}")
        if set(_table_names(after)) != {table_names.get(table, table) for table in tables}:
            raise ValueError("unexpected table change")
        after.commit()


def _revenue_sql(table, column):
    return f"""
    WITH refund_by_order AS (
      SELECT {column('order_key')} AS order_ref, SUM({column('cents')}) AS refund_cents
      FROM {table('reimbursements')}
      WHERE {column('refund_state')} = 'succeeded' AND {column('recorded_at')} < :end
      GROUP BY {column('order_key')}
    ), revenue_by_customer AS (
      SELECT s.{column('account_key')} AS customer_ref,
             SUM(t.{column('cents')} - COALESCE(r.refund_cents, 0)) AS net_cents
      FROM {table('sales')} s JOIN {table('sale_totals')} t
        ON t.{column('order_key')} = s.{column('order_key')}
      LEFT JOIN refund_by_order r ON r.order_ref = s.{column('order_key')}
      WHERE s.{column('payment_state')} = 'paid'
        AND s.{column('placed_at')} >= :start AND s.{column('placed_at')} < :end
      GROUP BY s.{column('account_key')}
    )
    SELECT a.{column('account_key')} AS customer_id, COALESCE(c.net_cents, 0) AS net_cents
    FROM {table('accounts')} a LEFT JOIN revenue_by_customer c
      ON c.customer_ref = a.{column('account_key')}
    ORDER BY customer_id
    """


def _inventory_sql(table, column):
    return f"""
    SELECT p.{column('item_code')} AS sku, p.{column('site_code')} AS warehouse,
      COALESCE((
        SELECT l.{column('units')} FROM {table('stock_observations')} o
        JOIN {table('stock_levels')} l ON l.{column('observation_key')} = o.{column('observation_key')}
        WHERE o.{column('item_code')} = p.{column('item_code')}
          AND o.{column('site_code')} = p.{column('site_code')}
          AND o.{column('recorded_at')} <= :cutoff
        ORDER BY o.{column('recorded_at')} DESC, o.{column('revision')} DESC
        LIMIT 1
      ), 0) - COALESCE((
        SELECT SUM(a.{column('units')}) FROM {table('allocations')} a
        WHERE a.{column('item_code')} = p.{column('item_code')}
          AND a.{column('site_code')} = p.{column('site_code')}
          AND a.{column('opened_at')} <= :cutoff
          AND (a.{column('closed_at')} IS NULL OR a.{column('closed_at')} > :cutoff)
      ), 0) AS quantity
    FROM {table('catalogue_pairs')} p
    ORDER BY sku, warehouse
    """


def make_rename_cases(root: Path, originals: dict[str, Task]) -> list[tuple[str, Task, Query]]:
    """Return the variant, matched fixture and trusted calibration query per case."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    cases = []
    for family, reference in (("revenue", _revenue_sql), ("inventory", _inventory_sql)):
        original = originals[f"{family}_schema_and_contract"]
        expected_rules = {"revenue": {"refund_time": "before_report_end", "paid_state": "paid",
                                      "refund_state": "succeeded", "include_zero_customers": True},
                          "inventory": {"metric": "available", "missing_snapshot": 0,
                                        "latest_order": ["observed_at", "sequence"],
                                        "active_reservations": "created_at<=cutoff and (released_at is null or released_at>cutoff)"}}
        if original.schema_variant != "v2" or original.request["rules"] != expected_rules[family]:
            raise ValueError("rename calibration requires the existing changed-contract v2 case")
        for kind, tables, columns in (("table_only", TABLE_RENAMES[family], {}),
                                      ("column_only", {}, COLUMN_RENAMES[family])):
            case_id = f"{family}_{kind}"
            destination = root / f"{case_id}.sqlite"
            _copy_and_rename(original.db_path, destination, tables, columns)
            task = replace(original, case_id=case_id, schema_variant=f"v2_{kind}",
                           db_path=destination, request=deepcopy(original.request),
                           documentation=_replace_documentation(original.documentation, tables | columns))
            sql = reference(lambda name: _quoted(tables.get(name, name)),
                            lambda name: _quoted(columns.get(name, name)))
            cases.append((kind, task, Query(sql, deepcopy(task.request["parameters"]))))
    return cases
