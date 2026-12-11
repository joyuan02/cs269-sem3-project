"""Generate new synthetic report instances under the frozen pilot contracts."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from functools import cache
from pathlib import Path
from random import Random
import sqlite3
from tempfile import TemporaryDirectory

from fixtures import (INVENTORY_DOCS, REVENUE_DOCS, Task, _inventory_db,
                      _revenue_db, build_tasks, inventory_oracle, revenue_oracle)


@cache
def _public_templates():
    # The existing fixtures expose requests through build_tasks. Copy only the
    # contract fields and output-column names; never read a previous model run.
    with TemporaryDirectory() as folder:
        return {(t.family, t.contract_variant): (t.request, t.expected_columns)
                for t in build_tasks(Path(folder)) if t.schema_variant == "v1"}


def _stamp(origin, seconds):
    return (origin + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _revenue(rng, start):
    end_offset = rng.randint(3, 35) * 86400
    parameters = {"start": _stamp(start, 0), "end": _stamp(start, end_offset)}
    # Two separate text identifiers deliberately have equal numeric values.
    first, *other = rng.sample(range(1000, 990000), rng.randint(7, 18))
    ids = [str(first), f"00{first}"] + [f"0{i}" for i in other]
    customers = [{"customer_id": ident, "name": f"Account {index}"} for index, ident in enumerate(ids)]
    orders, refunds = [], []

    def add_order(customer, offset, state):
        order = {"order_id": f"O{len(orders):04}", "customer_id": customer, "state": state,
                 "ordered_at": _stamp(start, offset), "gross_cents": rng.randint(29, 95000)}
        orders.append(order)
        return order["order_id"]

    def add_refund(order_id, offset, state):
        refunds.append({"refund_id": f"R{len(refunds):04}", "order_id": order_id, "state": state,
                        "created_at": _stamp(start, offset), "cents": rng.randint(1, 16000)})

    # The first order qualifies in both variants; only the changed rule excludes
    # its positive refund at exactly end. The final customer never places an order.
    anchor = add_order(ids[0], 0, "paid")
    for offset, state in ((60, "succeeded"), (end_offset, "succeeded"), (90, "pending")):
        add_refund(anchor, offset, state)
    add_order(ids[1], end_offset, "paid")
    add_order(ids[1], -1, "paid")
    add_order(ids[1], end_offset - 1, "paid")
    for customer in ids[2:-1]:
        for _ in range(rng.randint(0, 6)):
            offset = rng.randint(-172800, end_offset + 172800)
            order_id = add_order(customer, offset, rng.choice(("paid", "paid", "paid", "pending")))
            for _ in range(rng.randint(0, 4)):
                add_refund(order_id, offset + rng.randint(0, end_offset),
                           rng.choice(("succeeded", "succeeded", "pending")))
    for records in (customers, orders, refunds):
        rng.shuffle(records)
    return {"customers": customers, "orders": orders, "refunds": refunds}, parameters


def _inventory(rng, cutoff):
    first, *other = rng.sample(range(1000, 990000), rng.randint(4, 12))
    skus = [f"00{first}", str(first)] + [f"0{i}" for i in other]
    sites = [f"depot-{i}" for i in rng.sample(range(10, 99), rng.randint(2, 5))]
    main, missing = (skus[0], sites[0]), (skus[1], sites[0])
    pairs = [main, missing, (skus[0], sites[1])]
    for sku in skus[2:]:
        pairs.extend((sku, site) for site in rng.sample(sites, rng.randint(1, len(sites))))
    snapshots, reservations = [], []

    def snapshot(pair, offset, sequence, quantity):
        snapshots.append({"snapshot_id": f"S{len(snapshots):04}", "sku": pair[0], "warehouse": pair[1],
                          "observed_at": _stamp(cutoff, offset), "sequence": sequence, "on_hand": quantity})

    def reserve(pair, start, end, quantity):
        reservations.append({"reservation_id": f"H{len(reservations):04}", "sku": pair[0],
                             "warehouse": pair[1], "quantity": quantity, "created_at": _stamp(cutoff, start),
                             "released_at": None if end is None else _stamp(cutoff, end)})

    level = rng.randint(5, 170)
    for offset, revision, qty in ((-60, 1, level + 1), (0, 1, level + 2),
                                  (0, 2, level), (1, 1, level + 3)):
        snapshot(main, offset, revision, qty)
    reserve(main, 0, None, rng.randint(1, 14))
    reserve(main, -60, 0, rng.randint(1, 14))
    reserve(main, 1, None, rng.randint(1, 14))
    # A tracked pair with no observations can have a negative available balance.
    reserve(missing, -20, 60, rng.randint(1, 14))
    for pair in pairs[2:]:
        for revision in range(rng.randint(0, 8)):
            offset = rng.choice((-604800, -86400, -30, 0, 180, 3600))
            snapshot(pair, offset, revision, rng.randint(0, 250))
        for _ in range(rng.randint(0, 4)):
            opened = rng.randint(-120000, 6000)
            end = None if rng.randrange(3) == 0 else opened + rng.randint(1, 90000)
            reserve(pair, opened, end, rng.randint(1, 40))
    for records in (pairs, snapshots, reservations):
        rng.shuffle(records)
    return {"pairs": pairs, "snapshots": snapshots, "reservations": reservations}, {"cutoff": _stamp(cutoff, 0)}


def build_stream_task(root, family: str, layout: str, rule: str, seed: int) -> Task:
    """Build one fresh snapshot. Equal family/seed pairs share logical records and dates."""
    if family not in {"revenue", "inventory"} or layout not in {"v1", "v2", "v3"} or rule not in {"base", "changed"}:
        raise ValueError("unknown family, physical layout, or report rule")
    if type(seed) is not int or not 0 <= seed < 2**64:
        raise ValueError("expected an unsigned 64-bit integer seed")
    rng = Random(f"contract-stream-v1/{family}/{seed}")
    date = datetime(2027, 1, 1) + timedelta(seconds=rng.randrange(5 * 365 * 86400))
    if family == "revenue":
        records, parameters = _revenue(rng, date)
        create_db, oracle, docs = _revenue_db, revenue_oracle, REVENUE_DOCS
    else:
        records, parameters = _inventory(rng, date)
        create_db, oracle, docs = _inventory_db, inventory_oracle, INVENTORY_DOCS
    template, columns = _public_templates()[family, rule]
    request = deepcopy(template)
    request["parameters"] = parameters
    case = f"{family}_{layout}_{rule}_{seed}"
    destination = Path(root) / f"{case}.sqlite"
    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(":memory:")) as database:
        create_db(database, records, layout)
        database.commit()
        image = database.serialize()
    with destination.open("xb") as output:
        output.write(image)
    return Task(case, family, "prospective_stream", layout, rule, request, docs[layout], destination,
                list(columns), oracle(records, request), records)
