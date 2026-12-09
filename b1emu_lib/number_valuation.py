"""Company-wide inventory cost for each batch and serial identity."""

import json
from collections import defaultdict

from .state import _UNITS, _invalid
from .valuation import (
    ACCOUNTS, OFFSETS, CostChange, _add_journal, _checked_amount, _inventory_account,
    record_valuation, rounded_ratio,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS number_costs (
    company TEXT NOT NULL,
    tracking INTEGER NOT NULL,
    purchased TEXT NOT NULL,
    amount TEXT NOT NULL,
    PRIMARY KEY (company, tracking),
    FOREIGN KEY (company, tracking) REFERENCES tracked_numbers (company, entry)
);
CREATE INDEX IF NOT EXISTS allocated_stock_by_number ON allocated_stock (company, tracking);
CREATE TABLE IF NOT EXISTS number_issue_basis (
    company TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    purchased TEXT NOT NULL,
    amount TEXT NOT NULL,
    PRIMARY KEY (company, sequence),
    FOREIGN KEY (company, sequence) REFERENCES valuation_entries (company, entry)
);
"""


def number_stock(db, company, tracking):
    balances = defaultdict(int)
    for row in db.execute("""SELECT warehouse, quantity FROM allocated_stock
                             WHERE company = ? AND tracking = ? AND quantity <> '0'""", (company, tracking)):
        balances[row["warehouse"]] += int(row["quantity"])
    return balances


def number_basis(db, company, tracking):
    row = db.execute("SELECT purchased, amount FROM number_costs WHERE company = ? AND tracking = ?",
                     (company, tracking)).fetchone()
    return (int(row["purchased"]), int(row["amount"])) if row is not None else (0, 0)


def share(amount, quantity, total):
    if not total:
        return 0
    sign = -1 if amount < 0 else 1
    return sign * rounded_ratio(abs(amount) * quantity, total)


def split_amount(amount, quantities):
    """Allocate by quantity and retain the full amount even when shares round."""
    total = sum(quantities.values())
    apportioned = {}
    cumulative = prior = 0
    for key, quantity in quantities.items():
        cumulative += quantity
        current = share(amount, cumulative, total)
        apportioned[key] = current - prior
        prior = current
    return apportioned


def update_number_basis(store, db, company, posting, item, warehouse, tracking, stock, delta,
                        old_basis, new_basis, offset_value):
    old_purchased, old_amount = old_basis
    purchased, amount = new_basis
    if amount < 0 or purchased < sum(stock.values()) + delta:
        raise _invalid("The adjustment exceeds the serial or batch carrying value or quantity.")
    _checked_amount(amount)
    cost = share(amount, _UNITS, purchased)
    db.execute("""INSERT INTO number_costs VALUES (?, ?, ?, ?) ON CONFLICT (company, tracking)
                  DO UPDATE SET purchased = excluded.purchased, amount = excluded.amount""",
               (company, tracking, str(purchased), str(amount)))
    values = {}
    for code in sorted(set(stock) | {warehouse}):
        before_quantity = stock.get(code, 0)
        movement = delta if code == warehouse else 0
        after_quantity = before_quantity + movement
        if after_quantity < 0:
            raise _invalid("Insufficient stock for the selected serial or batch in this warehouse.")
        before = share(old_amount, before_quantity, old_purchased)
        after = share(amount, after_quantity, purchased)
        if movement or after != before or (code == warehouse and offset_value):
            offset = offset_value if code == warehouse else 0
            if offset is None:
                offset = after - before
            sequence = record_valuation(store, db, company, posting, item, code, movement, after - before, after, cost,
                                        "serial-batch", offset, tracking=tracking)
            if movement < 0 and posting.entity in ("InventoryGenExits", "Invoices", "DeliveryNotes"):
                db.execute("INSERT INTO number_issue_basis VALUES (?, ?, ?, ?)",
                           (company, sequence, str(old_purchased), str(old_amount)))
            elif movement > 0 and posting.entity in ("Returns", "CreditNotes"):
                db.execute("INSERT INTO number_issue_basis VALUES (?, ?, ?, ?)",
                           (company, sequence, str(purchased), str(amount)))
            values[code] = after - before
    return values


def _original_offset(db, company, posting, tracking):
    if posting.original_receipt is None:
        return None
    row = db.execute("""SELECT offset_value FROM valuation_entries WHERE company = ? AND entity = ?
                        AND document = ? AND line_number = ? AND tracking = ? AND quantity > 0""",
                     (company, posting.entity, posting.original_receipt, posting.line, tracking)).fetchone()
    if row is None:
        raise _invalid("The cancellation has no original serial or batch receipt value.")
    return -int(row["offset_value"])


def change_numbers(store, db, company, item, warehouse, delta, posting, settings, inbound_value, positions):
    quantities = defaultdict(int)
    for _, tracking, quantity in positions:
        if not tracking:
            raise _invalid("Serial/batch costing requires an allocation for every unit.")
        quantities[tracking] += quantity
    if not quantities or sum(quantities.values()) != delta or any(quantity * delta <= 0 for quantity in quantities.values()):
        raise _invalid("Serial/batch costing requires explicit stock allocations.")
    receiving = delta > 0
    transfer = posting.entity == "StockTransfers"
    document_amount = inbound_value if receiving and not transfer else posting.settlement_value
    apportioned = {} if document_amount is None else split_amount(
        document_amount, {tracking: abs(quantity) for tracking, quantity in quantities.items()},
    )
    kind = store._require_master(db, company, "Items", item)["management"]
    warehouse_values = defaultdict(int)
    total_offset = 0
    for tracking, delta in quantities.items():
        stock = number_stock(db, company, tracking)
        purchased, amount = number_basis(db, company, tracking)
        new_basis = (purchased, amount)
        offset = None
        if receiving and posting.entity in ("Returns", "CreditNotes") and inbound_value is None:
            extra = max(0, sum(stock.values()) + delta - purchased)
            new_basis = (purchased + extra, amount + share(amount, extra, purchased))
        elif receiving and not transfer:
            offset = apportioned.get(tracking)
            if offset is None:
                if not purchased:
                    raise _invalid("UnitPrice is required for the first valued receipt of this serial or batch.")
                offset = share(amount, delta, purchased)
            new_basis = (delta, offset) if kind == "serial" else (purchased + delta, amount + offset)
        elif not receiving and (posting.original_receipt is not None or posting.entity in ("PurchaseReturns", "PurchaseCreditNotes")):
            original = _original_offset(db, company, posting, tracking)
            reduction = share(amount, -delta, purchased)
            offset = original if original is not None else apportioned.get(tracking, -reduction)
            new_basis = purchased + delta, amount - reduction
            if posting.original_receipt is not None and posting.entity in ("Returns", "CreditNotes"):
                effect = db.execute("""SELECT purchased, amount FROM sales_return_number_effects WHERE company = ?
                                       AND entity = ? AND document = ? AND line_number = ? AND tracking = ?""",
                                    (company, posting.entity, posting.original_receipt, posting.line, tracking)).fetchone()
                if effect is not None:
                    new_basis = purchased - int(effect["purchased"]), amount - int(effect["amount"])
                else:
                    # Older documents tracked the receipt value, without storing its basis delta.
                    table = "sales_returns_lines" if posting.entity == "Returns" else "sales_credit_notes_lines"
                    original_line = db.execute(f"""SELECT return_cost FROM {table}
                                                   WHERE company = ? AND entry = ? AND line_num = ?""",
                                               (company, posting.original_receipt, posting.line)).fetchone()
                    if kind == "batch" and original_line["return_cost"] is not None:
                        new_basis = purchased + delta, amount + original
                    else:
                        new_basis = purchased, amount
        if receiving and posting.entity in ("Returns", "CreditNotes"):
            db.execute("INSERT INTO sales_return_number_effects VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (company, posting.entity, posting.document, posting.line, tracking,
                        str(new_basis[0] - purchased), str(new_basis[1] - amount)))
        values = update_number_basis(store, db, company, posting, item, warehouse, tracking, stock, delta,
                                     (purchased, amount), new_basis, offset)
        for code, value in values.items():
            warehouse_values[code] += value
        total_offset += sum(values.values()) if offset is None else offset
    total_value = sum(warehouse_values.values())
    if not transfer:
        accounts = {**ACCOUNTS, **json.loads(settings["accounts"])}
        debits = [(_inventory_account(db, company, code, accounts), value) for code, value in warehouse_values.items()]
        debits.extend(((accounts[posting.offset or OFFSETS[posting.entity]], -total_offset),
                       (accounts["price-difference"], total_offset - total_value)))
        _add_journal(store, db, company, posting, debits)
    return CostChange(total_value)
