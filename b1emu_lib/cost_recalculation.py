"""Local equivalents of the serial/batch cost recalculation workflows."""

import json
from collections import defaultdict
from decimal import Decimal
from graphlib import CycleError, TopologicalSorter

from .gross_profit import ITEM_COST, represented_basis
from .number_valuation import number_basis, share, split_amount
from .revaluation import SNB_LINES, create_revaluation
from .sales_reversals import REVERSALS, physical_pieces, source_pieces
from .state import _UNITS, _as_number, _date, _invalid, _modification_time
from .valuation import ACCOUNTS, Posting, _add_journal, _checked_amount, _settings, receipt_value

SCHEMA = """
CREATE TABLE IF NOT EXISTS production_cost_recalculations (
    company TEXT NOT NULL,
    production_order INTEGER NOT NULL,
    adjustment TEXT NOT NULL,
    PRIMARY KEY (company, production_order)
);
CREATE TABLE IF NOT EXISTS sales_cost_recalculations (
    company TEXT NOT NULL,
    entity TEXT NOT NULL,
    document INTEGER NOT NULL,
    line_number INTEGER NOT NULL,
    cost TEXT NOT NULL,
    PRIMARY KEY (company, entity, document, line_number)
);
CREATE TABLE IF NOT EXISTS gross_profit_recalculations (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    PRIMARY KEY (company, entry)
);
"""

SALES_TABLES = {"DeliveryNotes": "delivery_notes", "Invoices": "sales_invoices",
                "Returns": "sales_returns", "CreditNotes": "sales_credit_notes"}


def _repriced_issue(db, company, record):
    purchased, amount = number_basis(db, company, record["tracking"])
    if not purchased:
        raise _invalid("A serial or batch in the recalculation has no received cost basis.")
    quantity, booked = abs(record["quantity"]), abs(int(record["value"]))
    new_value = share(amount, quantity, purchased)
    previous = db.execute("SELECT purchased, amount FROM number_issue_basis WHERE company = ? AND sequence = ?",
                          (company, record["entry"])).fetchone()
    if previous is None:
        return booked if share(amount, _UNITS, purchased) == int(record["average_cost"]) else new_value
    # Preserve the rounding remainder of the original warehouse movement.
    old_value = share(int(previous["amount"]), quantity, int(previous["purchased"]))
    return max(0, booked + new_value - old_value)


def _production_rows(db, company, direction, orders):
    entity, table, sign = (("InventoryGenExits", "inventory_gen_exits_lines", "<") if direction == "issues"
                           else ("InventoryGenEntries", "inventory_gen_entries_lines", ">"))
    base = "" if direction == "issues" else "AND COALESCE(line.base_line, -1) = -1"
    result = defaultdict(list)
    for row in db.execute(f"""SELECT v.*, line.base_entry AS production_order FROM {table} line
                              JOIN valuation_entries v ON v.company = line.company AND v.document = line.entry
                              AND v.line_number = line.line_num AND v.entity = ?
                              WHERE line.company = ? AND v.method = 'B' AND v.quantity {sign} 0
                              AND line.base_entry IS NOT NULL {base} ORDER BY v.entry""", (entity, company)):
        if row["production_order"] in orders:
            result[row["production_order"]].append(row)
    return result


def _production(store, db, company, date):
    orders = {row["entry"]: row for row in db.execute(
        """SELECT orders.* FROM production_orders orders JOIN product_trees tree
           ON tree.company = orders.company AND tree.code = orders.item_code
           WHERE orders.company = ? AND orders.status = 'boposClosed' AND orders.order_type <> 'bopotDisassembly'
           AND orders.completed_quantity + orders.rejected_quantity > 0
           ORDER BY orders.entry""", (company,),
    )}
    issues = _production_rows(db, company, "issues", orders)
    receipts = _production_rows(db, company, "receipts", orders)
    eligible = [key for key in orders if issues[key] and receipts[key]]
    producers = defaultdict(set)
    for key in eligible:
        for row in receipts[key]:
            producers[row["tracking"]].add(key)
    graph = {key: sorted({producer for row in issues[key] for producer in producers[row["tracking"]]})
             for key in eligible}
    try:
        sequence = list(TopologicalSorter(graph).static_order())
    except CycleError:
        raise _invalid("Closed production orders form a serial/batch costing cycle.") from None

    results = []
    for key in sequence:
        delta = sum(_repriced_issue(db, company, row) + int(row["value"]) for row in issues[key])
        previous = db.execute("""SELECT adjustment FROM production_cost_recalculations
                                 WHERE company = ? AND production_order = ?""", (company, key)).fetchone()
        incremental = _checked_amount(delta - (int(previous["adjustment"]) if previous else 0))
        if not incremental:
            continue
        quantities = defaultdict(int)
        for row in receipts[key]:
            quantities[row["tracking"]] += row["quantity"]
        adjustments = {tracking: amount for tracking, amount in split_amount(incremental, quantities).items() if amount}
        details = [{"SnbAbsEntry": tracking, "DebitCredit": format(Decimal(amount).scaleb(-6), "f")}
                   for tracking, amount in adjustments.items()]
        order = orders[key]
        entry = create_revaluation(store, db, company, {
            "DocDate": date, "RevalType": "M", "Comments": f"Production cost recalculation for order {key}",
            "MaterialRevaluationLines": [{"ItemCode": order["item_code"], "WarehouseCode": order["warehouse_code"],
                                         SNB_LINES: details}],
        })
        db.execute("""INSERT INTO production_cost_recalculations VALUES (?, ?, ?)
                      ON CONFLICT (company, production_order) DO UPDATE SET adjustment = excluded.adjustment""",
                   (company, key, str(delta)))
        results.append({"ProductionOrder": key, "ItemCode": order["item_code"], "CostAdjustment": _as_number(incremental),
                        "MaterialRevaluation": entry, SNB_LINES: [
                            {"SnbAbsEntry": tracking, "DebitCredit": _as_number(amount)}
                            for tracking, amount in adjustments.items()]})
    return results


def _sales_source(db, company, entity, document, line, tracked_only):
    return db.execute("""SELECT entry, tracking, quantity, value, average_cost FROM valuation_entries WHERE company = ? AND entity = ?
                         AND document = ? AND line_number = ? AND (? = 0 OR method = 'B')
                         AND quantity < 0 ORDER BY entry""", (company, entity, document, line, tracked_only)).fetchall()


def _legacy_invoice_values(db, company, entity, line, *, current):
    source, document, number = entity, line["entry"], line["line_num"]
    skip = 0
    size = line["inventory_quantity"] if line["inventory_quantity"] is not None else line["quantity"]
    if entity == "Invoices" and line["base_entry"] is not None:
        source, document, number = "DeliveryNotes", line["base_entry"], line["base_line"]
        skip = db.execute("""SELECT COALESCE(SUM(COALESCE(inventory_quantity, quantity)), 0) FROM sales_invoices_lines
                             WHERE company = ? AND base_entry = ? AND base_line = ?
                             AND (entry < ? OR (entry = ? AND line_num < ?))""",
                          (company, document, number, line["entry"], line["entry"], line["line_num"])).fetchone()[0]
    booked = repriced = 0
    for row in _sales_source(db, company, source, document, number, current):
        available = -row["quantity"]
        start = min(skip, available)
        skip -= start
        take = min(size, available - start)
        size -= take
        original = -int(row["value"])
        booked += share(original, start + take, available) - share(original, start, available)
        if current and take:
            revised = _repriced_issue(db, company, row)
            repriced += share(revised, start + take, available) - share(revised, start, available)
        if not size:
            return booked, repriced
    return None


def _sales_values(db, company, entity, line, *, current):
    size = line["inventory_quantity"] if line["inventory_quantity"] is not None else line["quantity"]
    key = (entity, line["entry"], line["line_num"])
    copied_invoice = entity == "Invoices" and line["base_entry"] is not None
    credit_from_return = entity == "CreditNotes" and line["base_return_entry"] is not None
    if entity == "CreditNotes" and line["without_inventory_movement"] and not credit_from_return:
        return None if current else (0, 0)
    if copied_invoice or credit_from_return:
        pieces = source_pieces(db, company, *key, size)
        if copied_invoice and not any(piece.sequence for piece in pieces):
            return _legacy_invoice_values(db, company, entity, line, current=current)
    else:
        pieces = physical_pieces(db, company, *key, size)
    if not any(piece.sequence for piece in pieces):
        return None
    booked = sum(piece.share(piece.value) for piece in pieces)
    if not current:
        return booked, 0
    if any(piece.method != "B" for piece in pieces):
        return None
    revised = 0
    for piece in pieces:
        record = db.execute("SELECT * FROM valuation_entries WHERE company = ? AND entry = ?",
                            (company, piece.sequence)).fetchone()
        revised += piece.share(_repriced_issue(db, company, record))
    return booked, revised


def represented_profit(db, company, entity, line, price):
    previous = _saved_sales_cost(db, company, entity, line)
    if previous is None:
        values = _sales_values(db, company, entity, line, current=False)
        if values is None:
            return {}
        previous = values[0]
    return represented_basis(ITEM_COST, previous, price, line["quantity"], reverse=entity in REVERSALS)


def _saved_sales_cost(db, company, entity, line):
    row = db.execute("""SELECT cost FROM sales_cost_recalculations WHERE company = ? AND entity = ?
                        AND document = ? AND line_number = ?""",
                     (company, entity, line["entry"], line["line_num"])).fetchone()
    return int(row["cost"]) if row else None


def reverse_recalculated_cogs(store, db, company, posting, original_line):
    previous = _saved_sales_cost(db, company, posting.entity, original_line)
    if previous is None:
        return
    booked = _sales_values(db, company, posting.entity, original_line, current=False)
    if booked is None:
        return
    change = previous - booked[0]
    accounts = {**ACCOUNTS, **json.loads(_settings(db, company)["accounts"])}
    _add_journal(store, db, company, posting, ((accounts["cost-of-sales"], change),
                                             (accounts["price-difference"], -change)))


def _sales(store, db, company, date, settings):
    results = []
    adjustment = 0
    update_date, update_time = _modification_time()
    for entity, table in SALES_TABLES.items():
        lines = db.execute(f"""SELECT line.*, p.price FROM {table}_lines line JOIN {table} doc USING (company, entry)
                               LEFT JOIN document_unit_prices p ON p.company = line.company AND p.entity = ?
                               AND p.document = line.entry AND p.line_number = line.line_num
                               LEFT JOIN sales_gross_profit_bases b ON b.company = line.company AND b.entity = ?
                               AND b.document = line.entry AND b.line_number = line.line_num
                               WHERE line.company = ? AND NOT doc.cancelled AND COALESCE(b.base, ?) = ?
                               ORDER BY line.entry, line.line_num""", (entity, entity, company, ITEM_COST, ITEM_COST)).fetchall()
        for line in lines:
            values = _sales_values(db, company, entity, line, current=True)
            if values is None:
                continue
            booked, current = values
            previous = _saved_sales_cost(db, company, entity, line)
            change = _checked_amount(current - (booked if previous is None else previous))
            if not change:
                continue
            db.execute("""INSERT INTO sales_cost_recalculations VALUES (?, ?, ?, ?, ?)
                          ON CONFLICT (company, entity, document, line_number) DO UPDATE SET cost = excluded.cost""",
                       (company, entity, line["entry"], line["line_num"], str(_checked_amount(current))))
            db.execute(f"UPDATE {table} SET update_date = ?, update_time = ? WHERE company = ? AND entry = ?",
                       (update_date, update_time, company, line["entry"]))
            stock_posting = not ((entity == "Invoices" and line["base_entry"] is not None) or
                                 (entity == "CreditNotes" and line["without_inventory_movement"]))
            signed_change = -change if entity in REVERSALS else change
            if stock_posting:
                adjustment += signed_change
            sale = receipt_value(line["price"], line["quantity"])
            profit = current - sale if sale is not None and entity in REVERSALS else None if sale is None else sale - current
            results.append({"Entity": entity, "DocEntry": line["entry"], "LineNum": line["line_num"],
                            "CostAdjustment": _as_number(change), "CogsPosting": _as_number(signed_change if stock_posting else 0),
                            "Cost": _as_number(current), "GrossProfit": None if profit is None else _as_number(profit)})
    journal = None
    accounts = {**ACCOUNTS, **json.loads(settings["accounts"])}
    if adjustment and accounts["cost-of-sales"] != accounts["price-difference"]:
        run = store._next_entry(db, company, "gross_profit_recalculations")
        db.execute("INSERT INTO gross_profit_recalculations VALUES (?, ?)", (company, run))
        _add_journal(store, db, company, Posting("GrossProfitRecalculations", run, 0, date),
                     ((accounts["cost-of-sales"], adjustment), (accounts["price-difference"], -adjustment)))
        journal = db.execute("""SELECT entry FROM journal_entries WHERE company = ?
                                AND entity = 'GrossProfitRecalculations' AND document = ?""",
                             (company, run)).fetchone()["entry"]
    return results, journal


def recalculate(store, db, company, mode, date=None):
    if mode not in ("production", "gross-profit"):
        raise _invalid("Choose production or gross-profit recalculation.")
    settings = _settings(db, company)
    if settings is None or settings["mode"] != "perpetual":
        raise _invalid("Cost recalculation requires perpetual inventory valuation.")
    date = _date({"DocDate": date} if date is not None else {}, _modification_time()[0])
    production = _production(store, db, company, date)
    sales, journal = _sales(store, db, company, date, settings) if mode == "gross-profit" else ([], None)
    return {"Mode": mode, "PostingDate": date, "Production": production, "Sales": sales, "CogsJournalEntry": journal}
