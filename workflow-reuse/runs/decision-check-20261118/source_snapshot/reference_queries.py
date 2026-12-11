"""Developer-authored SQL calibration references, not learned workflows.

The fixture/oracle author wrote Python over logical records. This file was
written separately against the documented physical schemas. Both are visible
development code. Passing these diagnostics is not evidence of generalization.
"""
from __future__ import annotations

import copy
from engine import Query


def build_reference(observation) -> Query:
    request = observation["request"]
    tables = {table["name"] for table in observation["schema"]}
    if request["report_kind"] == "net_customer_revenue":
        sql = _revenue(tables, request["rules"])
    elif request["report_kind"] == "inventory_at_cutoff":
        sql = _inventory(tables, request["rules"])
    else:
        raise ValueError("unsupported public report contract")
    return Query(sql, copy.deepcopy(request["parameters"]))


def _revenue(tables, rules):
    if rules["paid_state"] != "paid" or rules["refund_state"] != "succeeded":
        raise ValueError("unsupported state contract")
    if rules["refund_time"] not in {"all_successful", "before_report_end"}:
        raise ValueError("unsupported refund-time rule")
    if not rules["include_zero_customers"]:
        raise ValueError("this calibration reference includes zero customers")
    if {"customers", "orders", "refunds"} <= tables:
        normalize = """
        customers_normal AS (SELECT customer_id FROM customers),
        orders_normal AS (
          SELECT order_id, customer_id, state, ordered_at, gross_cents FROM orders
        ),
        refunds_normal AS (
          SELECT order_id, state, created_at, cents FROM refunds
        )"""
    elif {"accounts", "sales", "sale_totals", "reimbursements"} <= tables:
        normalize = """
        customers_normal AS (SELECT account_key AS customer_id FROM accounts),
        orders_normal AS (
          SELECT s.order_key AS order_id, s.account_key AS customer_id,
                 s.payment_state AS state, s.placed_at AS ordered_at,
                 t.cents AS gross_cents
          FROM sales s JOIN sale_totals t ON s.order_key = t.order_key
        ),
        refunds_normal AS (
          SELECT order_key AS order_id, refund_state AS state,
                 recorded_at AS created_at, cents FROM reimbursements
        )"""
    elif {"clients", "invoices", "credit_notes"} <= tables:
        # Public documentation guarantees canonical two-decimal USD strings.
        # Removing the dot is exact on this format, including negative values.
        normalize = """
        customers_normal AS (SELECT client_key AS customer_id FROM clients),
        orders_normal AS (
          SELECT invoice_key AS order_id, client_key AS customer_id,
                 payment_state AS state, placed_at AS ordered_at,
                 CAST(REPLACE(gross_major, '.', '') AS INTEGER) AS gross_cents
          FROM invoices
        ),
        refunds_normal AS (
          SELECT invoice_key AS order_id, state, recorded_at AS created_at,
                 CAST(REPLACE(amount_major, '.', '') AS INTEGER) AS cents
          FROM credit_notes
        )"""
    else:
        raise ValueError("unsupported revenue schema")
    refund_time = " AND created_at < :end" if rules["refund_time"] == "before_report_end" else ""
    return "WITH " + normalize + """,
    paid AS (
      SELECT * FROM orders_normal
      WHERE state = 'paid' AND ordered_at >= :start AND ordered_at < :end
    ),
    refund_totals AS (
      SELECT order_id, SUM(cents) AS refund_cents FROM refunds_normal
      WHERE state = 'succeeded'""" + refund_time + """
      GROUP BY order_id
    ),
    net AS (
      SELECT p.customer_id,
             SUM(p.gross_cents - COALESCE(r.refund_cents, 0)) AS net_cents
      FROM paid p LEFT JOIN refund_totals r ON p.order_id = r.order_id
      GROUP BY p.customer_id
    )
    SELECT c.customer_id AS customer_id, COALESCE(n.net_cents, 0) AS net_cents
    FROM customers_normal c LEFT JOIN net n ON c.customer_id = n.customer_id
    ORDER BY c.customer_id
    """


def _inventory(tables, rules):
    if rules["metric"] not in {"on_hand", "available"} or rules["missing_snapshot"] != 0:
        raise ValueError("unsupported quantity contract")
    if rules["latest_order"] != ["observed_at", "sequence"]:
        raise ValueError("unsupported latest-record ordering")
    if {"tracked_pairs", "stock_events", "reservations"} <= tables:
        normalize = """
        pairs_normal AS (SELECT sku, warehouse FROM tracked_pairs),
        stocks AS (
          SELECT sku, warehouse, SUM(delta_units) AS on_hand FROM stock_events
          WHERE event_at <= :cutoff GROUP BY sku, warehouse
        ),
        reservations_normal AS (
          SELECT sku, warehouse, quantity, created_at, released_at FROM reservations
        )"""
    else:
        if {"tracked_pairs", "snapshots", "reservations"} <= tables:
            source = """
            pairs_normal AS (SELECT sku, warehouse FROM tracked_pairs),
            observations AS (
              SELECT sku, warehouse, observed_at, sequence, on_hand FROM snapshots
            ),
            reservations_normal AS (
              SELECT sku, warehouse, quantity, created_at, released_at FROM reservations
            )"""
        elif {"catalogue_pairs", "stock_observations", "stock_levels", "allocations"} <= tables:
            source = """
            pairs_normal AS (
              SELECT item_code AS sku, site_code AS warehouse FROM catalogue_pairs
            ),
            observations AS (
              SELECT o.item_code AS sku, o.site_code AS warehouse,
                     o.recorded_at AS observed_at, o.revision AS sequence,
                     l.units AS on_hand
              FROM stock_observations o JOIN stock_levels l
                ON o.observation_key = l.observation_key
            ),
            reservations_normal AS (
              SELECT item_code AS sku, site_code AS warehouse, units AS quantity,
                     opened_at AS created_at, closed_at AS released_at FROM allocations
            )"""
        else:
            raise ValueError("unsupported inventory schema")
        normalize = source + """,
        ranked AS (
          SELECT sku, warehouse, on_hand,
                 ROW_NUMBER() OVER (
                   PARTITION BY sku, warehouse
                   ORDER BY observed_at DESC, sequence DESC
                 ) AS ordinal
          FROM observations WHERE observed_at <= :cutoff
        ),
        stocks AS (SELECT sku, warehouse, on_hand FROM ranked WHERE ordinal = 1)
        """
    adjustment = " - COALESCE(r.reserved, 0)" if rules["metric"] == "available" else ""
    return "WITH " + normalize + """,
    reserved AS (
      SELECT sku, warehouse, SUM(quantity) AS reserved
      FROM reservations_normal
      WHERE created_at <= :cutoff AND (released_at IS NULL OR released_at > :cutoff)
      GROUP BY sku, warehouse
    )
    SELECT p.sku AS sku, p.warehouse AS warehouse,
           COALESCE(s.on_hand, 0)""" + adjustment + """ AS quantity
    FROM pairs_normal p LEFT JOIN stocks s
      ON p.sku = s.sku AND p.warehouse = s.warehouse
    LEFT JOIN reserved r ON p.sku = r.sku AND p.warehouse = r.warehouse
    ORDER BY p.sku, p.warehouse
    """
