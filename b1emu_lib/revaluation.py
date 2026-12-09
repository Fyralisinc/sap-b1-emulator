"""Price change and debit/credit documents for inventory cost pools."""

import json
from decimal import Decimal

from .number_valuation import number_basis, number_stock, share, split_amount, update_number_basis
from .state import _MAX_ENTRY, _UNITS, _as_number, _date, _fields, _invalid, _modification_time, _quantity, _required_text
from .valuation import (
    ACCOUNTS, METHODS, Posting, _MAX_AMOUNT, _add_journal, _checked_amount, _inventory_account, _item_cost_config,
    _settings, _standard_price, account_code, effective_method, receipt_value, record_valuation,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS material_revaluations (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    posting_date TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (company, entry)
);
"""

SNB_LINES = "SNBLinesCollection"
FIFO_LINES = "FIFOLayers"
INCREASE = "RevaluationIncrementAccount"
DECREASE = "RevaluationDecrementAccount"
TEXT_FIELDS = ("Comments", "JournalMemo", "Reference1", "Reference2")
MAX_ADJUSTMENT = Decimal(_MAX_AMOUNT).scaleb(-6)


def signed_amount(value):
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        text = str(value)
        if text.startswith("-") and text[1:2] not in ("-", "+"):
            return -_quantity(text[1:], allow_zero=True, maximum=MAX_ADJUSTMENT)
    return _quantity(value, allow_zero=True, maximum=MAX_ADJUSTMENT)


def _key(data, field):
    value = data[field]
    if type(value) is not int or not 0 < value <= _MAX_ENTRY:
        raise _invalid(f"{field} must be a positive integer key.")
    return value


def _children(line, key):
    children = line.get(key)
    if not isinstance(children, list) or not children:
        raise _invalid(f"{key} must contain at least one row.")
    return children


def _journal(store, db, company, posting, settings, line, values, total):
    if settings["mode"] != "perpetual":
        return
    accounts = {**ACCOUNTS, **json.loads(settings["accounts"])}
    offset = line.get(INCREASE, accounts["revaluation-increase"]) if total >= 0 else line.get(DECREASE, accounts["revaluation-decrease"])
    entries = [(_inventory_account(db, company, warehouse, accounts), amount)
               for warehouse, amount in values.items() if warehouse and amount]
    entries.extend(((offset, -total), (accounts["price-difference"], total - sum(values.values()))))
    _add_journal(store, db, company, posting, entries)


def _adjustment(detail, kind, price_field, debit_field, quantity, old_value):
    if kind == "P":
        new = _quantity(detail[price_field], allow_zero=True)
        return (receipt_value(new, quantity) or 0) - old_value, new
    requested = signed_amount(detail[debit_field])
    basis = _quantity(detail["Quantity"]) if "Quantity" in detail else quantity
    if not basis:
        raise _invalid("Debit/credit with no stock requires a reference Quantity.")
    return share(requested, min(basis, quantity), basis), None


def _item_stock(db, company, item, location):
    rows = db.execute("""SELECT warehouse_code, quantity FROM inventory WHERE company = ? AND item_code = ?
                         AND (? = '' OR warehouse_code = ?) ORDER BY warehouse_code""", (company, item, location, location))
    return {row["warehouse_code"]: int(row["quantity"]) for row in rows if int(row["quantity"])}


def _store_standard(db, company, item, location, cost):
    if location:
        db.execute("""INSERT INTO warehouse_standard_prices VALUES (?, ?, ?, ?) ON CONFLICT (company, item, warehouse)
                      DO UPDATE SET price = excluded.price""", (company, item, location, cost))
    else:
        db.execute("""INSERT INTO item_valuation VALUES (?, ?, 'standard', ?) ON CONFLICT (company, item)
                      DO UPDATE SET standard_price = excluded.standard_price""", (company, item, cost))


def _regular(store, db, company, posting, settings, item, location, warehouse, method, config, kind, line):
    field = "Price" if kind == "P" else "DebitCredit"
    _fields(line, ("ItemCode", field), ("WarehouseCode", INCREASE, DECREASE, *(("Quantity",) if kind == "M" else ())))
    stock = _item_stock(db, company, item, location)
    qty = sum(stock.values())
    report_only = settings["mode"] == "nonperpetual"
    if report_only:
        requested = signed_amount(line["DebitCredit"])
        if method == "fifo":
            result = {"DebitCredit": _as_number(requested), "OnHand": _as_number(qty), "RevalAmountToStock": 0}
            if "Quantity" in line:
                result["Quantity"] = _as_number(_quantity(line["Quantity"]))
            return result
    row = db.execute("SELECT value, last_cost FROM inventory_costs WHERE company = ? AND item = ? AND location = ?",
                     (company, item, location)).fetchone()
    old_value = int(row["value"]) if row else 0
    old_cost = int(row["last_cost"]) if row else 0
    if method == "standard":
        old_cost = _standard_price(db, company, item, location, config) or 0
    if report_only:
        stock_delta, new_price = (requested if qty else 0), None
        total = requested
    else:
        stock_delta, new_price = _adjustment(line, kind, "Price", "DebitCredit", qty, old_value)
        total = stock_delta if kind == "P" else signed_amount(line["DebitCredit"])
    next_value = old_value + stock_delta
    if next_value < 0:
        raise _invalid("Revaluation would make inventory value negative.")
    cost = new_price if new_price is not None else share(next_value, _UNITS, qty) if qty else old_cost
    if method == "standard":
        _store_standard(db, company, item, location, cost)
        next_value = receipt_value(cost, qty)
        stock_delta = next_value - old_value
    db.execute("""INSERT INTO inventory_costs VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (company, item, location)
                  DO UPDATE SET value = excluded.value, last_cost = excluded.last_cost""",
               (company, item, location, str(qty), str(next_value), str(_checked_amount(cost))))
    values = split_amount(stock_delta, stock) if stock else {}
    if not values:
        values = {warehouse: 0}
    for index, (code, change) in enumerate(values.items()):
        record_valuation(store, db, company, posting, item, code, 0, change, next_value, cost, method,
                         total if not index else 0)
    _journal(store, db, company, posting, settings, line, values, total)
    result = {"ActualPrice": _as_number(old_cost), "Price": _as_number(cost), "OnHand": _as_number(qty),
              "DebitCredit": _as_number(total), "RevalAmountToStock": _as_number(stock_delta)}
    if "Quantity" in line:
        result["Quantity"] = _as_number(_quantity(line["Quantity"]))
    return result


def _fifo(store, db, company, posting, settings, item, location, kind, line):
    _fields(line, ("ItemCode", FIFO_LINES), ("WarehouseCode", INCREASE, DECREASE))
    seen = set()
    details = []
    for detail in _children(line, FIFO_LINES):
        field = "Price" if kind == "P" else "LineTotal"
        _fields(detail, ("LayerID", "TransactionSequenceNum", field), ("Quantity",) if kind == "M" else ())
        key = _key(detail, "LayerID")
        sequence = _key(detail, "TransactionSequenceNum")
        layer = db.execute("""SELECT layer.*, source.warehouse FROM fifo_layers layer JOIN valuation_entries source
                              ON source.company = layer.company AND source.entry = layer.opened_sequence
                              WHERE layer.company = ? AND layer.entry = ? AND layer.opened_sequence = ?
                                AND layer.item = ? AND layer.location = ?""",
                           (company, key, sequence, item, location)).fetchone()
        if layer is None or key in seen:
            raise _invalid("Each FIFO row must identify a distinct layer in this cost pool.")
        seen.add(key)
        quantity, value = layer["open_quantity"], int(layer["open_value"])
        if not quantity and kind == "P":
            raise _invalid("A FIFO price change requires an open layer.")
        delta, _ = _adjustment(detail, kind, "Price", "LineTotal", quantity, value)
        total = delta if kind == "P" else signed_amount(detail["LineTotal"])
        new_value = value + delta
        if new_value < 0:
            raise _invalid("Revaluation would make a FIFO layer negative.")
        cost = share(new_value, _UNITS, quantity)
        warehouse = layer["warehouse"]
        db.execute("UPDATE fifo_layers SET open_value = ? WHERE company = ? AND entry = ?",
                   (str(_checked_amount(new_value)), company, key))
        record_valuation(store, db, company, posting, item, warehouse, 0, delta, new_value, cost,
                         "fifo", total, reval_layer=key)
        _journal(store, db, company, posting, settings, line, {warehouse: delta}, total)
        reference_qty = _quantity(detail["Quantity"]) if "Quantity" in detail else quantity
        details.append({"LayerID": key, "TransactionSequenceNum": sequence, "Quantity": _as_number(reference_qty),
                        "Price": _as_number(cost), "ActualPrice": _as_number(share(value, _UNITS, quantity)),
                        "LineTotal": _as_number(total), "RevalAmountToStock": _as_number(delta)})
    pool = db.execute("SELECT quantity FROM inventory_costs WHERE company = ? AND item = ? AND location = ?",
                      (company, item, location)).fetchone()
    quantity = int(pool["quantity"])
    value = sum(int(row[0]) for row in db.execute(
        "SELECT open_value FROM fifo_layers WHERE company = ? AND item = ? AND location = ? AND open_quantity > 0",
        (company, item, location),
    ))
    db.execute("""UPDATE inventory_costs SET value = ?, last_cost = CASE WHEN quantity = '0' THEN last_cost ELSE ? END
                  WHERE company = ? AND item = ? AND location = ?""",
               (str(_checked_amount(value)), str(_checked_amount(share(value, _UNITS, quantity))), company, item, location))
    return {FIFO_LINES: details, "OnHand": _as_number(quantity)}


def _snb(store, db, company, posting, settings, item, kind, line):
    _fields(line, ("ItemCode", SNB_LINES), ("WarehouseCode", INCREASE, DECREASE))
    seen = set()
    details = []
    for detail in _children(line, SNB_LINES):
        field = "NewCost" if kind == "P" else "DebitCredit"
        _fields(detail, ("SnbAbsEntry", field), ("SystemNumber",))
        tracking = _key(detail, "SnbAbsEntry")
        master = db.execute("SELECT * FROM tracked_numbers WHERE company = ? AND item = ? AND entry = ?",
                            (company, item, tracking)).fetchone()
        if master is None or tracking in seen or detail.get("SystemNumber", master["system_number"]) != master["system_number"]:
            raise _invalid("Each row must identify a distinct serial or batch of this item.")
        seen.add(tracking)
        purchased, value = number_basis(db, company, tracking)
        if not purchased:
            raise _invalid("This serial or batch has no received cost basis.")
        stock = number_stock(db, company, tracking)
        quantity = sum(stock.values())
        previous = share(value, _UNITS, purchased)
        if kind == "P":
            price = _quantity(detail["NewCost"], allow_zero=True)
            total = receipt_value(price, purchased) - value if quantity else 0
        else:
            total = signed_amount(detail["DebitCredit"])
        warehouse = sorted(stock)[0] if stock else line.get("WarehouseCode", "")
        values = update_number_basis(store, db, company, posting, item, warehouse, tracking,
                                     stock, 0, (purchased, value), (purchased, value + total), total)
        _journal(store, db, company, posting, settings, line, values, total)
        details.append({"SnbAbsEntry": tracking, "SystemNumber": master["system_number"], "Number": master["number"],
                        "CurrentCost": _as_number(previous), "NewCost": _as_number(share(value + total, _UNITS, purchased)),
                        "OpenQuantity": _as_number(quantity), "DebitCredit": _as_number(total),
                        "RevalAmountToStock": _as_number(sum(values.values()))})
    return {SNB_LINES: details}


def create_revaluation(store, db, company, payload):
    _fields(payload, ("MaterialRevaluationLines",), ("RevalType", "DocDate", *TEXT_FIELDS))
    settings = _settings(db, company)
    if settings is None:
        raise _invalid("Configure inventory valuation before posting a material revaluation.")
    kind = payload.get("RevalType", "P")
    if kind not in ("P", "M"):
        raise _invalid("RevalType must be P (Price Change) or M (Inventory Debit/Credit).")
    if kind == "P" and settings["mode"] == "nonperpetual":
        raise _invalid("Nonperpetual inventory supports Inventory Debit/Credit revaluation.")
    date = _date(payload, _modification_time()[0])
    entries = _children(payload, "MaterialRevaluationLines")
    header = {field: _required_text(payload, field) for field in TEXT_FIELDS if field in payload}
    for field, value in header.items():
        limit = 11 if field.startswith("Reference") else 254
        if len(value.encode("utf-16-le")) > limit * 2:
            raise _invalid(f"{field} exceeds the supported length.")
    entry = store._next_entry(db, company, "material_revaluations")
    lines = []
    seen = set()
    for number, line in enumerate(entries):
        _fields(line, ("ItemCode",), ("WarehouseCode", "Price", "DebitCredit", "Quantity", FIFO_LINES, SNB_LINES, INCREASE, DECREASE))
        item = _required_text(line, "ItemCode")
        master = store._require_master(db, company, "Items", item)
        config = _item_cost_config(db, company, item)
        method = effective_method(settings, config, master["management"])
        warehouse = _required_text(line, "WarehouseCode") if "WarehouseCode" in line else ""
        if warehouse:
            store._require_master(db, company, "Warehouses", warehouse)
        location = ""
        if settings["scope"] == "warehouse" and method != "serial-batch":
            if not warehouse:
                warehouses = db.execute("SELECT code FROM warehouses WHERE company = ? LIMIT 2", (company,)).fetchall()
                if len(warehouses) != 1:
                    raise _invalid("Specify WarehouseCode for warehouse-level inventory revaluation.")
                warehouse = warehouses[0]["code"]
            location = warehouse
        if (item, location) in seen:
            raise _invalid("A revaluation can include each item and cost pool only once.")
        seen.add((item, location))
        for field in (INCREASE, DECREASE):
            if field in line:
                account_code(line[field])
        posting = Posting("MaterialRevaluation", entry, number, date)
        if method == "serial-batch":
            values = _snb(store, db, company, posting, settings, item, kind, line)
        elif method == "fifo" and settings["mode"] == "perpetual":
            values = _fifo(store, db, company, posting, settings, item, location, kind, line)
        else:
            values = _regular(store, db, company, posting, settings, item, location, warehouse, method, config, kind, line)
        lines.append({"LineNum": number, "ItemCode": item, "WarehouseCode": warehouse, "ValuationMethod": METHODS[method][0],
                      **{field: line[field] for field in (INCREASE, DECREASE) if field in line}, **values})
    db.execute("INSERT INTO material_revaluations VALUES (?, ?, ?, ?, ?)",
               (company, entry, date, kind, json.dumps({**header, "MaterialRevaluationLines": lines}, ensure_ascii=False)))
    return entry


def represent_revaluation(db, company, row):
    journal = db.execute("SELECT entry FROM journal_entries WHERE company = ? AND entity = 'MaterialRevaluation' AND document = ?",
                         (company, row["entry"])).fetchone()
    return {"DocEntry": row["entry"], "DocNum": row["entry"], "DocDate": row["posting_date"], "RevalType": row["kind"],
            "TransNum": journal["entry"] if journal else None, **json.loads(row["payload"])}
