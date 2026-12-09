"""Settle an order's posted work-in-process balance at closure."""

import json
from collections import defaultdict

from .number_valuation import number_basis, number_stock, split_amount, update_number_basis
from .production import DISASSEMBLY
from .purchase_adjustments import _regular_adjustment
from .valuation import ACCOUNTS, Posting, _add_journal, _inventory_account, _settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS production_closures (
    company TEXT NOT NULL,
    production_order INTEGER NOT NULL,
    closing_date TEXT NOT NULL,
    PRIMARY KEY (company, production_order)
);
"""


def _movements(db, company, order, entity, table, direction):
    return db.execute(f"""SELECT v.*, line.base_line FROM {table}_lines line JOIN valuation_entries v
                          ON v.company = line.company AND v.document = line.entry
                          AND v.line_number = line.line_num AND v.entity = ?
                          WHERE line.company = ? AND line.base_entry = ? AND v.quantity {direction} 0
                          ORDER BY v.entry""", (entity, company, order)).fetchall()


def _capitalized(store, db, company, order, posting, settings, receipts, variance):
    item, warehouse = order["item_code"], order["warehouse_code"]
    method = receipts[0]["method"]
    values = defaultdict(int)
    if method == "S":
        return values
    if method == "A":
        return _regular_adjustment(store, db, company, posting, settings, order, "moving-average", receipts,
                                   sum(row["quantity"] for row in receipts), variance, floor_at_zero=True)
    if method == "F":
        quantities = {row["entry"]: row["quantity"] for row in receipts}
        shares = split_amount(variance, quantities)
        for row in receipts:
            amount = shares[row["entry"]]
            if amount:
                changes = _regular_adjustment(store, db, company, posting, settings, order, "fifo", [row],
                                              row["quantity"], amount, floor_at_zero=True)
                for code, change in changes.items():
                    values[code] += change
    else:
        quantities = defaultdict(int)
        for row in receipts:
            quantities[row["tracking"]] += row["quantity"]
        for tracking, amount in split_amount(variance, quantities).items():
            if not amount:
                continue
            purchased, basis = number_basis(db, company, tracking)
            amount = max(amount, -basis)
            changes = update_number_basis(store, db, company, posting, item, warehouse, tracking,
                                          number_stock(db, company, tracking), 0,
                                          (purchased, basis), (purchased, basis + amount), amount)
            for code, change in changes.items():
                values[code] += change
    return values


def close_production(store, db, company, order, date):
    key = order["entry"]
    db.execute("INSERT INTO production_closures VALUES (?, ?, ?)", (company, key, date))
    settings = _settings(db, company)
    if settings is None or settings["mode"] != "perpetual":
        return
    issues = _movements(db, company, key, "InventoryGenExits", "inventory_gen_exits", "<")
    receipts = _movements(db, company, key, "InventoryGenEntries", "inventory_gen_entries", ">")
    # Offset values reflect what was actually debited to or credited from WIP.
    variance = -sum(int(row["offset_value"]) for row in (*issues, *receipts))
    if not variance:
        return
    posting = Posting("ProductionOrders", key, -1, date)
    accounts = {**ACCOUNTS, **json.loads(settings["accounts"])}
    disassembly = order["order_type"] == DISASSEMBLY
    finished = [row for row in receipts if row["base_line"] in (None, -1)]
    values = _capitalized(store, db, company, order, posting, settings, finished, variance) if finished and not disassembly else {}
    entries = [(_inventory_account(db, company, code, accounts), value) for code, value in values.items()]
    residual = "price-difference" if not disassembly and finished and finished[0]["method"] == "B" else "wip-variance"
    entries.extend(((accounts["wip"], -variance), (accounts[residual], variance - sum(values.values()))))
    _add_journal(store, db, company, posting, entries)
