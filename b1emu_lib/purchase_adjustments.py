"""Financial purchasing adjustments against stock already received."""

import json
from collections import defaultdict

from .allocations import DOCUMENT_BINS, NUMBER_FIELDS, _collection, _number_allocations, save_allocations
from .number_valuation import number_basis, number_stock, share, split_amount, update_number_basis
from .state import _UNITS, _invalid
from .valuation import (
    ACCOUNTS, _add_journal, _inventory_account, _item_cost_config, _settings, effective_method,
    receipt_value, record_valuation,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS purchase_adjustment_numbers (
    company TEXT NOT NULL,
    entity TEXT NOT NULL,
    document INTEGER NOT NULL,
    line_number INTEGER NOT NULL,
    tracking INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    amount TEXT NOT NULL,
    PRIMARY KEY (company, entity, document, line_number, tracking)
);
"""


def _source_rows(db, company, entity, document, line):
    return db.execute("""SELECT * FROM valuation_entries WHERE company = ? AND entity = ?
                         AND document = ? AND line_number = ? AND quantity > 0 ORDER BY entry""",
                      (company, entity, document, line)).fetchall()


def _receipt_numbers(receipts):
    quantities, amounts = defaultdict(int), defaultdict(int)
    for row in receipts:
        if row["tracking"]:
            quantities[row["tracking"]] += row["quantity"]
            amounts[row["tracking"]] += int(row["offset_value"])
    return quantities, amounts


def _used_numbers(db, company, base_entity, base):
    successors = (("PurchaseInvoices", "purchase_invoices_lines"), ("PurchaseReturns", "purchase_returns_lines"))
    if base_entity == "PurchaseInvoices":
        successors = (("PurchaseCreditNotes", "purchase_credit_notes_lines"),)
    used = defaultdict(int)
    for entity, table in successors:
        for ledger, quantity in (("purchase_adjustment_numbers", "record.quantity"),
                                 ("valuation_entries", "-record.quantity")):
            rows = db.execute(f"""SELECT record.tracking, {quantity} AS used FROM {ledger} record
                                  JOIN {table} line ON line.company = record.company
                                  AND line.entry = record.document AND line.line_num = record.line_number
                                  WHERE record.company = ? AND record.entity = ? AND record.tracking IS NOT NULL
                                  AND line.base_entry = ? AND line.base_line = ? AND {quantity} > 0""",
                              (company, entity, base["entry"], base["line_num"]))
            for row in rows:
                used[row["tracking"]] += row["used"]
    return used


def _select_numbers(available, quantity):
    selected = {}
    for key, balance in available.items():
        take = min(quantity, max(0, balance))
        if take:
            selected[key] = take
            quantity -= take
    if quantity:
        raise _invalid("The base line has insufficient traceable serial or batch quantities.")
    return selected


def _legacy_invoices(db, company, receipt, receipts):
    """Attribute pre-upgrade GRPO copies without retroactively posting journals or costs."""
    quantities, amounts = _receipt_numbers(receipts)
    if not quantities:
        return
    used = _used_numbers(db, company, "PurchaseDeliveryNotes", receipt)
    lines = db.execute("""SELECT line.*, price.price FROM purchase_invoices_lines line
                           LEFT JOIN document_unit_prices price ON price.company = line.company
                           AND price.entity = 'PurchaseInvoices' AND price.document = line.entry
                           AND price.line_number = line.line_num
                           WHERE line.company = ? AND line.base_entry = ? AND line.base_line = ?
                           AND NOT EXISTS (SELECT 1 FROM purchase_adjustment_numbers numbers
                               WHERE numbers.company = line.company AND numbers.entity = 'PurchaseInvoices'
                               AND numbers.document = line.entry AND numbers.line_number = line.line_num)
                           ORDER BY line.entry, line.line_num""",
                       (company, receipt["entry"], receipt["line_num"])).fetchall()
    for line in lines:
        available = {key: quantity - used[key] for key, quantity in quantities.items()}
        selected = _select_numbers(available, line["inventory_quantity"] or line["quantity"])
        billed = receipt_value(line["price"], line["quantity"])
        paid = split_amount(billed, selected) if billed is not None else {}
        for key, quantity in selected.items():
            amount = paid.get(key, share(amounts[key], quantity, quantities[key]))
            db.execute("INSERT INTO purchase_adjustment_numbers VALUES (?, 'PurchaseInvoices', ?, ?, ?, ?, ?)",
                       (company, line["entry"], line["line_num"], key, quantity, str(amount)))
            used[key] += quantity


def _adjust_numbers(store, db, company, posting, base_entity, base, receipts, line, stock_qty,
                    price, commercial_qty, management):
    item, warehouse = base["item_code"], base["warehouse_code"]
    quantities, original = _receipt_numbers(receipts)
    if base_entity == "PurchaseDeliveryNotes":
        _legacy_invoices(db, company, base, receipts)
    elif base["base_entry"] is not None:
        parent = {"entry": base["base_entry"], "line_num": base["base_line"]}
        parent_receipts = _source_rows(db, company, "PurchaseDeliveryNotes", parent["entry"], parent["line_num"])
        _legacy_invoices(db, company, parent, parent_receipts)
        for row in db.execute("""SELECT tracking, quantity, amount FROM purchase_adjustment_numbers
                                 WHERE company = ? AND entity = 'PurchaseInvoices' AND document = ?
                                 AND line_number = ? ORDER BY tracking""",
                              (company, base["entry"], base["line_num"])):
            quantities[row["tracking"]] = row["quantity"]
            original[row["tracking"]] = int(row["amount"])
    used = _used_numbers(db, company, base_entity, base)
    available = {key: quantity - used[key] for key, quantity in quantities.items()}
    if _collection(line, DOCUMENT_BINS):
        raise _invalid("A price-only adjustment cannot allocate bins.")
    if any(_collection(line, field) for field in NUMBER_FIELDS):
        selected, details = _number_allocations(store, db, company, item, management, line, stock_qty,
                                                posting.line, incoming=False)
        selected = dict(selected)
        if any(quantity > available.get(key, 0) for key, quantity in selected.items()):
            raise _invalid("Number quantity exceeds the remaining quantity attributed to the base line.")
        save_allocations(db, company, (posting.entity, posting.document, posting.line), details)
    else:
        selected = _select_numbers(available, stock_qty)

    commercial_amount = receipt_value(price, commercial_qty)
    billed = split_amount(commercial_amount, selected) if commercial_amount is not None else {}
    warehouse_values = defaultdict(int)
    total = accrual = 0
    attributed = []
    for tracking, quantity in selected.items():
        purchased, amount = number_basis(db, company, tracking)
        base_amount = original.get(tracking, 0)
        received = quantities[tracking]
        accrued = share(base_amount, used[tracking] + quantity, received) - share(base_amount, used[tracking], received)
        amount_on_document = billed.get(tracking, accrued)
        if posting.entity == "PurchaseInvoices":
            adjustment = amount_on_document - accrued
            accrual += accrued
        else:
            adjustment = -amount_on_document
        if adjustment:
            values = update_number_basis(store, db, company, posting, item, warehouse, tracking,
                                         number_stock(db, company, tracking), 0, (purchased, amount),
                                         (purchased, amount + adjustment), adjustment)
            for code, value in values.items():
                warehouse_values[code] += value
        total += adjustment
        attributed.append((company, posting.entity, posting.document, posting.line, tracking, quantity, str(amount_on_document)))
    db.executemany("INSERT INTO purchase_adjustment_numbers VALUES (?, ?, ?, ?, ?, ?, ?)", attributed)
    return warehouse_values, total, accrual


def _pool(db, company, item, location):
    row = db.execute("SELECT * FROM inventory_costs WHERE company = ? AND item = ? AND location = ?",
                     (company, item, location)).fetchone()
    return tuple(int(row[key]) for key in ("quantity", "value", "last_cost")) if row else (0, 0, 0)


def _pool_adjustment(db, company, item, location, change):
    quantity, value, cost = _pool(db, company, item, location)
    if value + change < 0:
        raise _invalid("The price adjustment would make the inventory cost pool negative.")
    value += change
    if quantity:
        cost = share(value, _UNITS, quantity)
    if change:
        db.execute("""UPDATE inventory_costs SET value = ?, last_cost = ?
                      WHERE company = ? AND item = ? AND location = ?""",
                   (str(value), str(cost), company, item, location))
    return value, cost


def _regular_adjustment(store, db, company, posting, settings, base, method, receipts, quantity, total, *,
                        floor_at_zero=False):
    warehouse, item = base["warehouse_code"], base["item_code"]
    location = warehouse if settings["scope"] == "warehouse" else ""
    on_hand, pool_value, cost = _pool(db, company, item, location)
    values = defaultdict(int)
    if method == "moving-average":
        change = share(total, min(quantity, on_hand), quantity)
        if floor_at_zero:
            change = max(change, -pool_value)
        balance, cost = _pool_adjustment(db, company, item, location, change)
        if location or not change:
            values[warehouse] = change
        else:
            stocks = db.execute("""SELECT warehouse_code, quantity FROM inventory
                                   WHERE company = ? AND item_code = ? ORDER BY warehouse_code""", (company, item))
            values.update(split_amount(change, {row["warehouse_code"]: int(row["quantity"]) for row in stocks}))
        for index, (code, amount) in enumerate(values.items()):
            record_valuation(store, db, company, posting, item, code, 0, amount, balance, cost, method,
                             total if not index else 0)
        return values
    if method == "fifo" and receipts:
        # FIFO transfers retain the origin sequence, so price adjustments follow any open fragments.
        layers = db.execute("""SELECT layer.*, v.warehouse FROM fifo_layers layer JOIN valuation_entries v
                               ON v.company = layer.company AND v.entry = layer.opened_sequence
                               WHERE layer.company = ? AND layer.origin_sequence = ?
                               AND layer.open_quantity > 0 ORDER BY layer.entry""", (company, receipts[0]["entry"])).fetchall()
        open_quantity = sum(row["open_quantity"] for row in layers)
        apportioned = split_amount(share(total, open_quantity, receipts[0]["quantity"]),
                                   {row["entry"]: row["open_quantity"] for row in layers})
        for index, layer in enumerate(layers):
            layer_location = layer["location"]
            code = layer_location or layer["warehouse"]
            change = apportioned[layer["entry"]]
            old_value = int(layer["open_value"])
            if floor_at_zero:
                change = max(change, -old_value)
            value = old_value + change
            if value < 0:
                raise _invalid("The price adjustment would make a receipt layer negative.")
            db.execute("UPDATE fifo_layers SET open_value = ? WHERE company = ? AND entry = ?",
                       (str(value), company, layer["entry"]))
            balance, _ = _pool_adjustment(db, company, item, layer_location, change)
            record_valuation(store, db, company, posting, item, code, 0, change, balance,
                             share(value, _UNITS, layer["open_quantity"]), method, total if not index else 0,
                             reval_layer=layer["entry"])
            values[code] += change
        if layers:
            return values
    record_valuation(store, db, company, posting, item, warehouse, 0, 0, _pool(db, company, item, location)[1],
                     cost, method, total)
    return values


def post_price_adjustment(store, db, company, posting, base_entity, base, line, quantity, stock_qty, price):
    """Return whether this financial line handled the allocation fields."""
    settings = _settings(db, company)
    if settings is None:
        return False
    item = base["item_code"]
    management = store._require_master(db, company, "Items", item)["management"]
    method = effective_method(settings, _item_cost_config(db, company, item), management)
    receipts = _source_rows(db, company, base_entity, base["entry"], base["line_num"])
    invoice = posting.entity == "PurchaseInvoices"
    if method == "serial-batch":
        values, total, accrual = _adjust_numbers(store, db, company, posting, base_entity, base,
                                                receipts, line, stock_qty, price, quantity, management)
    else:
        if any(_collection(line, field) for field in (*NUMBER_FIELDS, DOCUMENT_BINS)):
            raise _invalid("Allocation rows require stock movement or a serial/batch price adjustment.")
        billed = receipt_value(price, quantity)
        source_qty = sum(row["quantity"] for row in receipts)
        source_amount = sum(int(row["offset_value"]) for row in receipts)
        copied = 0
        if invoice and source_qty:
            copied = db.execute("""SELECT COALESCE(SUM(quantity), 0) FROM (
                SELECT COALESCE(inventory_quantity, quantity) AS quantity FROM purchase_invoices_lines
                WHERE company = ? AND base_entry = ? AND base_line = ?
                UNION ALL
                SELECT COALESCE(inventory_quantity, quantity) FROM purchase_returns_lines
                WHERE company = ? AND base_entry = ? AND base_line = ?
            )""", (company, base["entry"], base["line_num"], company, base["entry"], base["line_num"])).fetchone()[0]
        accrued = share(source_amount, copied + stock_qty, source_qty) - share(source_amount, copied, source_qty)
        accrual = accrued if invoice else 0
        amount = billed if billed is not None else accrued
        total = amount - accrual if invoice else -amount
        if not invoice and base["base_entry"] is not None and method == "fifo":
            receipts = _source_rows(db, company, "PurchaseDeliveryNotes", base["base_entry"], base["base_line"])
        values = _regular_adjustment(store, db, company, posting, settings, base, method, receipts, stock_qty, total) if total else {}
    if settings["mode"] == "perpetual":
        accounts = {**ACCOUNTS, **json.loads(settings["accounts"])}
        entries = [(_inventory_account(db, company, code, accounts), value) for code, value in values.items()]
        difference_account = accounts["variance" if method == "standard" else "price-difference"]
        entries.extend(((difference_account, total - sum(values.values())),
                        (accounts["purchasing"], accrual), (accounts["ap-clearing"], -accrual - total)))
        _add_journal(store, db, company, posting, entries)
    return True
