"""Allocate import charges against received inventory and post the value adjustment."""

import json
from collections import defaultdict

from .number_valuation import number_basis, number_stock, share, split_amount, update_number_basis
from .purchase_adjustments import _receipt_numbers, _regular_adjustment, _source_rows
from .state import _MAX_ENTRY, _UNITS, _as_number, _date, _fields, _invalid, _missing, _modification_time, _quantity, _required_text
from .valuation import (
    ACCOUNTS, Posting, _add_journal, _inventory_account, _item_cost_config, _settings, effective_method,
    get_price, receipt_value,
)

TABLES = {"LandedCosts": ("landed_costs", "entry"), "LandedCostsCodes": ("landed_cost_codes", "code")}
SCHEMA = """
CREATE TABLE IF NOT EXISTS landed_cost_codes (
    company TEXT NOT NULL, code TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (company, code)
);
CREATE TABLE IF NOT EXISTS landed_costs (
    company TEXT NOT NULL, entry INTEGER NOT NULL, data TEXT NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0,
    reversed_entry INTEGER, closed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (company, entry)
);
CREATE TABLE IF NOT EXISTS landed_cost_sources (
    company TEXT NOT NULL, entry INTEGER NOT NULL, source_entity TEXT NOT NULL,
    source_entry INTEGER NOT NULL, source_line INTEGER NOT NULL,
    PRIMARY KEY (company, entry, source_entity, source_entry, source_line),
    FOREIGN KEY (company, entry) REFERENCES landed_costs (company, entry)
);
CREATE INDEX IF NOT EXISTS landed_base ON landed_cost_sources (company, source_entity, source_entry, source_line);
"""
_BASE_TYPES = {
    "asGoodsReceiptPO": "PurchaseDeliveryNotes", "asPurchaseInvoice": "PurchaseInvoices",
}
_ALLOCATION = {"asCashValueBeforeCustoms", "asCashValueAfterCustoms", "asQuantity", "asEqual"}
_ALLOCATION_LABELS = {
    0: "asCashValueBeforeCustoms", 1: "asCashValueAfterCustoms", 2: "asQuantity", 5: "asEqual",
    "aCashValueBeforeCustoms": "asCashValueBeforeCustoms", "aCashValueAfterCustoms": "asCashValueAfterCustoms",
    "aQuantity": "asQuantity", "aEqual": "asEqual",
}
_CODE_FIELDS = ("Name", "AllocationBy", "LandedCostsAllocationAccount")


def _allocation(value):
    if type(value) not in (int, str):
        raise _invalid("AllocationBy must name a landed cost allocation method.")
    value = _ALLOCATION_LABELS.get(value, value)
    if value not in _ALLOCATION:
        raise _invalid("AllocationBy must be quantity, equal, or cash value before or after customs.")
    return value


def _save_code(db, company, data):
    code = _required_text(data, "Code")
    for field in ("Name", "LandedCostsAllocationAccount"):
        _required_text(data, field)
    data["AllocationBy"] = _allocation(data.get("AllocationBy", "asCashValueBeforeCustoms"))
    db.execute("""INSERT INTO landed_cost_codes VALUES (?, ?, ?) ON CONFLICT (company, code)
                  DO UPDATE SET data = excluded.data""", (company, code, json.dumps(data)))
    return code


def patch_code(db, company, key, payload):
    _fields(payload, (), _CODE_FIELDS)
    row = db.execute("SELECT * FROM landed_cost_codes WHERE company = ? AND code = ?", (company, key)).fetchone()
    if row is None:
        raise _missing("LandedCostsCodes", key)
    _save_code(db, company, {**json.loads(row["data"]), **payload})


def _collection(data, field):
    value = data.get(field, [])
    if not isinstance(value, list):
        raise _invalid(f"{field} must be an array.")
    return value


def _base_line(db, company, line):
    from .trade import TABLES as TRADE_TABLES

    base_type = line["BaseDocumentType"]
    if isinstance(base_type, (str, int)) and type(base_type) is not bool:
        base_type = {2: "asGoodsReceiptPO", 4: "asPurchaseInvoice"}.get(base_type, base_type)
    if not isinstance(base_type, str) or base_type not in _BASE_TYPES:
        raise _invalid("BaseDocumentType must be asGoodsReceiptPO or asPurchaseInvoice.")
    entity = _BASE_TYPES[base_type]
    entry, number = line["BaseEntry"], line["BaseLine"]
    if type(entry) is not int or not 0 < entry <= _MAX_ENTRY or type(number) is not int or not 0 <= number <= _MAX_ENTRY:
        raise _invalid("BaseEntry and BaseLine must identify a line of the base document.")
    table = TRADE_TABLES[entity]
    row = db.execute(f"""SELECT line.*, header.card_code, header.doc_date, header.cancelled FROM {table}_lines line
                         JOIN {table} header ON header.company = line.company AND header.entry = line.entry
                         WHERE line.company = ? AND line.entry = ? AND line.line_num = ?""", (company, entry, number)).fetchone()
    if row is None or row["cancelled"]:
        raise _invalid("The landed cost base line is missing or cancelled.")
    return base_type, entity, row


def _receipt_reference(entity, row):
    if entity == "PurchaseInvoices" and row["base_entry"] is not None:
        return "PurchaseDeliveryNotes", row["base_entry"], row["base_line"]
    return entity, row["entry"], row["line_num"]


def _active_base(db, company, entity, entry, line=None):
    return db.execute("""SELECT 1 FROM landed_cost_sources source JOIN landed_costs document
        ON document.company = source.company AND document.entry = source.entry
        WHERE source.company = ? AND source.source_entity = ? AND source.source_entry = ?
        AND (? IS NULL OR source.source_line = ?) AND NOT document.cancelled LIMIT 1""",
                      (company, entity, entry, line, line)).fetchone() is not None


def guard_receipt_cancellation(db, company, entry):
    if _active_base(db, company, "PurchaseDeliveryNotes", entry):
        raise _invalid("Cancel the active landed cost document before cancelling its purchase receipt.")


def _post(store, db, company, entry, data, settings, *, reverse=False):
    accounts = {**ACCOUNTS, **json.loads(settings["accounts"])}
    sign = -1 if reverse else 1
    entries = defaultdict(int)
    for line in data["LandedCost_ItemLines"]:
        _, entity, base = _base_line(db, company, line)
        source = _receipt_reference(entity, base)
        receipts = _source_rows(db, company, *source)
        item, warehouse = base["item_code"], base["warehouse_code"]
        quantity = base["inventory_quantity"] or base["quantity"]
        total = sign * line["_Capitalized"]
        if not total:
            continue
        management = store._require_master(db, company, "Items", item)["management"]
        method = effective_method(settings, _item_cost_config(db, company, item), management)
        posting = Posting("LandedCosts", entry, line["LineNumber"], data["PostingDate"])
        if method == "serial-batch":
            quantities, _ = _receipt_numbers(receipts)
            if not quantities:
                raise _invalid("The base line has no traceable serial or batch valuation.")
            values = defaultdict(int)
            for tracking, amount in split_amount(total, quantities).items():
                purchased, old_amount = number_basis(db, company, tracking)
                changed = update_number_basis(store, db, company, posting, item, warehouse, tracking,
                                              number_stock(db, company, tracking), 0, (purchased, old_amount),
                                              (purchased, old_amount + amount), amount)
                for code, value in changed.items():
                    values[code] += value
        else:
            values = _regular_adjustment(store, db, company, posting, settings, base, method, receipts, quantity, total)
        for code, value in values.items():
            entries[_inventory_account(db, company, code, accounts)] += value
        difference = "variance" if method == "standard" else "price-difference"
        entries[accounts[difference]] += total - sum(values.values())
    customs = data["_Customs"] * sign
    entries[accounts["customs-allocation"]] -= customs
    if data["CustomsAffectsInventory"] == "tNO":
        entries[accounts["customs-expense"]] += customs
    for charge in data["LandedCost_CostLines"]:
        entries[charge["_Account"]] -= sign * charge["_Amount"]
    if settings["mode"] == "perpetual":
        _add_journal(store, db, company, Posting("LandedCosts", entry, 0, data["PostingDate"]), entries.items())


def create(store, db, company, entity, payload):
    if entity == "LandedCostsCodes":
        _fields(payload, ("Code", "Name", "LandedCostsAllocationAccount"), ("AllocationBy",))
        code = _required_text(payload, "Code")
        if store._find(db, company, "landed_cost_codes", "code", code) is not None:
            raise _invalid(f"Landed cost code {code!r} already exists.")
        return _save_code(db, company, dict(payload))
    _fields(payload, ("LandedCost_ItemLines",), ("PostingDate", "DueDate", "VendorCode", "Remarks", "JournalRemarks",
                                               "LandedCost_CostLines", "CustomsAffectsInventory", "ActualCustoms"))
    settings = _settings(db, company)
    if settings is None:
        raise _invalid("Configure inventory valuation before posting landed costs.")
    date = _date({"DocDate": payload.get("PostingDate", _modification_time()[0])}, None)
    due = _date({"DocDate": payload.get("DueDate", date)}, None)
    from .finance_setup import check_period

    check_period(db, company, entity, date)
    affects = payload.get("CustomsAffectsInventory", "tYES")
    if affects not in ("tYES", "tNO"):
        raise _invalid("CustomsAffectsInventory must be tYES or tNO.")
    requested = _collection(payload, "LandedCost_ItemLines")
    if not requested:
        raise _invalid("LandedCost_ItemLines must contain at least one line.")
    items, sources, weights, customs = [], set(), {}, {}
    vendor = _required_text(payload, "VendorCode") if "VendorCode" in payload else None
    for number, line in enumerate(requested):
        _fields(line, ("BaseDocumentType", "BaseEntry", "BaseLine"), ("Quantity", "Customs"))
        base_type, base_entity, base = _base_line(db, company, line)
        reference = _receipt_reference(base_entity, base)
        if reference in sources or _active_base(db, company, *reference):
            raise _invalid("The receipt line is already assigned to a landed cost document.")
        source_rows = _source_rows(db, company, *reference)
        source_quantity = sum(row["quantity"] for row in source_rows)
        base_quantity = base["inventory_quantity"] or base["quantity"]
        if source_quantity != base_quantity:
            raise _invalid("Landed costs require a complete valued stock receipt line.")
        if "Quantity" in line and _quantity(line["Quantity"]) != base["quantity"]:
            raise _invalid("Landed costs require the entire base line quantity.")
        if date < base["doc_date"] or any(date < row["posting_date"] for row in source_rows):
            raise _invalid("The landed cost posting date precedes the receipt.")
        vendor = vendor or base["card_code"]
        if vendor != base["card_code"]:
            raise _invalid("The base documents must belong to the landed cost vendor.")
        sources.add(reference)
        price = get_price(db, company, base_entity, base["entry"], base["line_num"])
        base_value = receipt_value(price, base["quantity"])
        if base_value is None:
            base_value = sum(int(row["offset_value"]) for row in source_rows)
        weights[number] = (base_quantity, base_value)
        customs[number] = _quantity(line.get("Customs", 0), allow_zero=True)
        items.append({"LineNumber": number, "BaseDocumentType": base_type, "BaseEntry": base["entry"],
                      "BaseLine": base["line_num"], "Number": base["item_code"], "Warehouse": base["warehouse_code"],
                      "VendorCode": vendor, "Quantity": _as_number(base["quantity"]), "_Base": base_value,
                      "_CommercialQuantity": base["quantity"]})
    if "ActualCustoms" in payload:
        total = _quantity(payload["ActualCustoms"], allow_zero=True)
        if any("Customs" in line for line in requested):
            if total != sum(customs.values()):
                raise _invalid("ActualCustoms must match the sum of item customs amounts.")
        else:
            bases = {number: values[1] for number, values in weights.items()}
            customs = split_amount(total, bases if sum(bases.values()) else {number: v[0] for number, v in weights.items()})
    costs, allocations = [], defaultdict(int)
    for line in _collection(payload, "LandedCost_CostLines"):
        _fields(line, ("LandedCostCode",), ("Amount", "amount", "AllocationBy"))
        if ("Amount" in line) == ("amount" in line):
            raise _invalid("Specify a single Amount for each landed cost.")
        code = _required_text(line, "LandedCostCode")
        definition = store._require_master(db, company, "LandedCostsCodes", code)
        definition = json.loads(definition["data"])
        method = _allocation(line.get("AllocationBy", definition["AllocationBy"]))
        charge = _quantity(line.get("Amount", line.get("amount")))
        basis = {number: {"asEqual": 1, "asQuantity": quantity, "asCashValueBeforeCustoms": value,
                          "asCashValueAfterCustoms": value + customs[number]}[method]
                 for number, (quantity, value) in weights.items()}
        if not sum(basis.values()):
            raise _invalid("The chosen landed cost allocation has no positive basis.")
        for number, value in split_amount(charge, basis).items():
            allocations[number] += value
        costs.append({"LandedCostCode": code, "AllocationBy": method, "Amount": _as_number(charge),
                      "_Amount": charge, "_Account": definition["LandedCostsAllocationAccount"]})
    if not costs and not sum(customs.values()):
        raise _invalid("Provide at least one landed cost or customs amount.")
    for line in items:
        number = line["LineNumber"]
        allocated, duty = allocations[number], customs[number]
        capitalized = allocated + (duty if affects == "tYES" else 0)
        quantity = line["_CommercialQuantity"]
        line.update(_Capitalized=capitalized, Customs=_as_number(duty), AllocatedUnitCostsLineTotal=_as_number(allocated),
                    BaseDocumentValueLineTotal=_as_number(line["_Base"]),
                    BaseDocumentPrice=_as_number(share(line["_Base"], _UNITS, quantity)),
                    WarehousePrice=_as_number(share(line["_Base"] + capitalized, _UNITS, quantity)),
                    LineTotal=_as_number(line["_Base"] + capitalized), TotalCosts=_as_number(allocated + duty))
    data = {"PostingDate": date, "DueDate": due, "VendorCode": vendor, "CustomsAffectsInventory": affects,
            "LandedCost_ItemLines": items, "LandedCost_CostLines": costs, "_Customs": sum(customs.values()),
            "ActualCustoms": _as_number(sum(customs.values())), "TotalFreightCharges": _as_number(sum(allocations.values())),
            "Total": _as_number(sum(line["_Base"] for line in items) + sum(allocations.values()) + sum(customs.values()))}
    data.update({field: _required_text(payload, field) for field in ("Remarks", "JournalRemarks") if field in payload})
    entry = store._next_entry(db, company, "landed_costs")
    db.execute("INSERT INTO landed_costs (company, entry, data) VALUES (?, ?, ?)", (company, entry, json.dumps(data)))
    db.executemany("INSERT INTO landed_cost_sources VALUES (?, ?, ?, ?, ?)",
                   ((company, entry, *source) for source in sorted(sources)))
    _post(store, db, company, entry, data, settings)
    return entry


def action(store, db, company, row, name):
    if row["cancelled"]:
        raise _invalid("This landed cost document is cancelled.")
    if name == "CloseLandedCost":
        db.execute("UPDATE landed_costs SET closed = 1 WHERE company = ? AND entry = ?", (company, row["entry"]))
        return
    data = json.loads(row["data"])
    cancel_entry = store._next_entry(db, company, "landed_costs")
    from .finance_setup import check_period

    data["PostingDate"] = _modification_time()[0]
    check_period(db, company, "LandedCosts", data["PostingDate"])
    db.execute("UPDATE landed_costs SET cancelled = 1, closed = 1 WHERE company = ? AND entry = ?", (company, row["entry"]))
    db.execute("INSERT INTO landed_costs VALUES (?, ?, ?, 1, ?, 1)",
               (company, cancel_entry, json.dumps(data), row["entry"]))
    _post(store, db, company, cancel_entry, data, _settings(db, company), reverse=True)


def represent(db, company, entity, row):
    data = json.loads(row["data"])
    if entity == "LandedCostsCodes":
        return data
    journal = db.execute("SELECT entry FROM journal_entries WHERE company = ? AND entity = ? AND document = ?",
                         (company, entity, row["entry"])).fetchone()
    header = {field: value for field, value in data.items() if not field.startswith("_")}
    for collection in ("LandedCost_ItemLines", "LandedCost_CostLines"):
        header[collection] = [{field: value for field, value in line.items() if not field.startswith("_")}
                              for line in data[collection]]
    return {**header, "DocEntry": row["entry"], "LandedCostNumber": row["entry"],
            "ClosedDocument": "tYES" if row["closed"] else "tNO", "Cancelled": "tYES" if row["cancelled"] else "tNO",
            "CancellationOf": row["reversed_entry"], "TransactionNumber": journal["entry"] if journal else None}
