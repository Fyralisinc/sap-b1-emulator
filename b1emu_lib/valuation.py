"""Inventory valuation and local-currency inventory journals."""

import json
from dataclasses import dataclass
from itertools import chain

from .state import _UNITS, _as_number, _fields, _invalid, _quantity, _required_text, _validate_unicode

ACCOUNTS = {
    "inventory": "110000",
    "receipt": "510100",
    "issue": "510200",
    "purchasing": "210100",
    "ap-clearing": "210200",
    "ar-clearing": "130000",
    "sales-revenue": "410000",
    "cost-of-sales": "510300",
    "count": "510400",
    "wip": "120000",
    "wip-variance": "510900",
    "price-difference": "510500",
    "variance": "510600",
    "revaluation-increase": "510700",
    "revaluation-decrease": "510800",
    "purchase-expense": "510000",
    "customs-allocation": "210300",
    "customs-expense": "510910",
    "exchange-difference": "620000",
}
OBJECT_TYPES = {
    "Invoices": 13, "DeliveryNotes": 15, "PurchaseInvoices": 18, "PurchaseCreditNotes": 19,
    "PurchaseDeliveryNotes": 20, "PurchaseReturns": 21, "InventoryGenEntries": 59, "InventoryGenExits": 60,
    "StockTransfers": 67, "InventoryPostings": 10000071,
    "MaterialRevaluation": 162,
    "GrossProfitRecalculations": 30,
    "ProductionOrders": 202,
    "Returns": 16, "CreditNotes": 14,
    "ReturnRequest": 234000031,
    "LandedCosts": 69, "IncomingPayments": 24, "VendorPayments": 46,
    "IncomingPaymentsCancellation": 24, "VendorPaymentsCancellation": 46,
}
JOURNAL_TYPES = {
    "Invoices": "ttARInvoice", "DeliveryNotes": "ttDelivery", "PurchaseInvoices": "ttAPInvoice",
    "PurchaseCreditNotes": "ttAPCreditNote", "PurchaseDeliveryNotes": "ttPurchaseDeliveryNote",
    "PurchaseReturns": "ttPurchaseReturn", "InventoryGenEntries": "ttGeneralReceiptToStock",
    "InventoryGenExits": "ttGeneralReleaseFromStock", "StockTransfers": "ttTransferBetweenWarehouses",
    "InventoryPostings": "ttInventoryPosting",
    "MaterialRevaluation": "ttInventoryValuation",
    "GrossProfitRecalculations": "ttJournalEntry",
    "ProductionOrders": "ttProductionOrder",
    "Returns": "ttReturn", "CreditNotes": "ttARCredItnote",
    "LandedCosts": "ttLandedCosts", "IncomingPayments": "ttReceipt", "VendorPayments": "ttVendorPayment",
    "IncomingPaymentsCancellation": "ttReceipt", "VendorPaymentsCancellation": "ttVendorPayment",
}
_MAX_AMOUNT = 10**19 - 1
PRICE_FIELDS = ("UnitPrice", "Price")
METHODS = {
    "moving-average": ("bis_MovingAverage", "A"),
    "fifo": ("bis_FIFO", "F"),
    "standard": ("bis_Standard", "S"),
    "serial-batch": ("bis_SNB", "B"),
}
ITEM_VALUATION_FIELDS = ("CostAccountingMethod", "AvgStdPrice", "ItemWarehouseInfoCollection")
OFFSETS = {
    "InventoryGenEntries": "receipt", "InventoryGenExits": "issue",
    "PurchaseDeliveryNotes": "purchasing", "PurchaseReturns": "purchasing",
    "PurchaseInvoices": "ap-clearing", "PurchaseCreditNotes": "ap-clearing",
    "DeliveryNotes": "cost-of-sales", "Invoices": "cost-of-sales", "InventoryPostings": "count",
    "Returns": "cost-of-sales", "CreditNotes": "cost-of-sales",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS valuation_settings (
    company TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK (mode IN ('perpetual', 'nonperpetual')),
    scope TEXT NOT NULL CHECK (scope IN ('warehouse', 'company')),
    accounts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inventory_costs (
    company TEXT NOT NULL,
    item TEXT NOT NULL,
    location TEXT NOT NULL,
    quantity TEXT NOT NULL,
    value TEXT NOT NULL,
    last_cost TEXT NOT NULL,
    PRIMARY KEY (company, item, location),
    FOREIGN KEY (company, item) REFERENCES items (company, code)
);
CREATE TABLE IF NOT EXISTS journal_entries (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    entity TEXT NOT NULL,
    document INTEGER NOT NULL,
    posting_date TEXT NOT NULL,
    PRIMARY KEY (company, entry),
    UNIQUE (company, entity, document)
);
CREATE TABLE IF NOT EXISTS journal_lines (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    account TEXT NOT NULL,
    balance TEXT NOT NULL,
    PRIMARY KEY (company, entry, account),
    FOREIGN KEY (company, entry) REFERENCES journal_entries (company, entry)
);
CREATE TABLE IF NOT EXISTS valuation_entries (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    entity TEXT NOT NULL,
    document INTEGER NOT NULL,
    line_number INTEGER NOT NULL,
    item TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    posting_date TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    value TEXT NOT NULL,
    balance TEXT NOT NULL,
    average_cost TEXT NOT NULL,
    PRIMARY KEY (company, entry)
);
CREATE INDEX IF NOT EXISTS valuation_document ON valuation_entries (company, entity, document, line_number);
CREATE TABLE IF NOT EXISTS document_unit_prices (
    company TEXT NOT NULL,
    entity TEXT NOT NULL,
    document INTEGER NOT NULL,
    line_number INTEGER NOT NULL,
    price INTEGER NOT NULL,
    PRIMARY KEY (company, entity, document, line_number)
);
CREATE TABLE IF NOT EXISTS item_valuation (
    company TEXT NOT NULL,
    item TEXT NOT NULL,
    method TEXT,
    standard_price INTEGER,
    PRIMARY KEY (company, item),
    FOREIGN KEY (company, item) REFERENCES items (company, code)
);
CREATE TABLE IF NOT EXISTS warehouse_standard_prices (
    company TEXT NOT NULL,
    item TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    price INTEGER NOT NULL,
    PRIMARY KEY (company, item, warehouse),
    FOREIGN KEY (company, item) REFERENCES items (company, code),
    FOREIGN KEY (company, warehouse) REFERENCES warehouses (company, code)
);
CREATE TABLE IF NOT EXISTS fifo_layers (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    item TEXT NOT NULL,
    location TEXT NOT NULL,
    opened_sequence INTEGER NOT NULL,
    origin_sequence INTEGER NOT NULL,
    open_quantity INTEGER NOT NULL CHECK (open_quantity >= 0),
    open_value TEXT NOT NULL,
    PRIMARY KEY (company, entry),
    FOREIGN KEY (company, opened_sequence) REFERENCES valuation_entries (company, entry),
    FOREIGN KEY (company, origin_sequence) REFERENCES valuation_entries (company, entry)
);
CREATE INDEX IF NOT EXISTS fifo_open_layers ON fifo_layers (company, item, location, origin_sequence, entry)
    WHERE open_quantity > 0;
CREATE TABLE IF NOT EXISTS fifo_layer_movements (
    company TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    layer INTEGER NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity <> 0),
    value TEXT NOT NULL,
    PRIMARY KEY (company, sequence, layer),
    FOREIGN KEY (company, sequence) REFERENCES valuation_entries (company, entry),
    FOREIGN KEY (company, layer) REFERENCES fifo_layers (company, entry)
);
"""


@dataclass(frozen=True)
class Posting:
    entity: str
    document: int
    line: int
    date: str
    offset: str | None = None
    original_receipt: int | None = None
    receipt_source: tuple[str, int, int] | None = None
    settlement_value: int | None = None
    preferred_layers: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class LayerPiece:
    layer: int
    origin: int
    quantity: int
    value: int


@dataclass(frozen=True)
class CostChange:
    value: int
    layers: tuple[LayerPiece, ...] = ()


def account_code(code):
    if not isinstance(code, str) or not code.strip() or len(code.encode("utf-16-le", "surrogatepass")) > 30:
        raise _invalid("An account code must contain one to fifteen characters.")
    _validate_unicode(code, "Account code")
    return code


def configure(db, company, mode, scope, overrides, method="moving-average"):
    if mode not in ("perpetual", "nonperpetual") or scope not in ("warehouse", "company"):
        raise _invalid("Choose perpetual or nonperpetual valuation and warehouse or company costing.")
    unknown = set(overrides) - set(ACCOUNTS)
    if unknown:
        raise _invalid(f"Unknown account roles: {', '.join(sorted(unknown))}.")
    accounts = {**ACCOUNTS, **{role: account_code(code) for role, code in overrides.items()}}
    if method not in METHODS or (mode == "nonperpetual" and method in ("standard", "serial-batch")):
        raise _invalid("Standard and serial/batch valuation require perpetual inventory.")
    existing = _settings(db, company)
    config_accounts = json.dumps(accounts, sort_keys=True)
    if existing is not None:
        previous = {**ACCOUNTS, **json.loads(existing["accounts"])}
        if (existing["mode"], existing["scope"], previous, existing["method"]) == (mode, scope, accounts, method):
            return
    if db.execute("SELECT 1 FROM inventory WHERE company = ? LIMIT 1", (company,)).fetchone() or db.execute(
        "SELECT 1 FROM material_revaluations WHERE company = ? LIMIT 1", (company,),
    ).fetchone():
        raise _invalid("Set valuation before this company records stock movements or material revaluations.")
    if mode == "nonperpetual" and db.execute("SELECT 1 FROM item_valuation WHERE company = ? AND method IN ('standard', 'serial-batch')",
                                            (company,)).fetchone():
        raise _invalid("The company has items configured for perpetual-only valuation.")
    if scope == "company" and db.execute("SELECT 1 FROM warehouse_standard_prices WHERE company = ?", (company,)).fetchone():
        raise _invalid("The company has warehouse-specific standard costs.")
    db.execute("""INSERT INTO valuation_settings (company, mode, scope, accounts, method) VALUES (?, ?, ?, ?, ?)
                  ON CONFLICT (company) DO UPDATE SET mode = excluded.mode, scope = excluded.scope,
                  accounts = excluded.accounts, method = excluded.method""", (company, mode, scope, config_accounts, method))


def _item_cost_config(db, company, item):
    return db.execute("SELECT method, standard_price FROM item_valuation WHERE company = ? AND item = ?",
                      (company, item)).fetchone()


def effective_method(settings, config, management):
    explicit = config["method"] if config else None
    default = settings["method"] if settings else "moving-average"
    if not management and default == "serial-batch":
        default = "moving-average"
    return explicit or default


def configure_item(store, db, company, item, payload):
    settings = _settings(db, company)
    current = _item_cost_config(db, company, item)
    method, standard = tuple(current) if current else (None, None)
    if "CostAccountingMethod" in payload:
        public = payload["CostAccountingMethod"]
        method = next((key for key, (label, _) in METHODS.items() if label == public), None)
        if method is None:
            raise _invalid("CostAccountingMethod must be bis_MovingAverage, bis_FIFO, bis_Standard, or bis_SNB.")
    management = store._require_master(db, company, "Items", item)["management"]
    effective = effective_method(settings, {"method": method}, management)
    if effective == "serial-batch" and not management:
        raise _invalid("Serial/batch valuation requires batch or serial management.")
    if effective in ("standard", "serial-batch") and settings and settings["mode"] == "nonperpetual":
        raise _invalid("Standard and serial/batch valuation require perpetual inventory.")
    if "AvgStdPrice" in payload:
        if effective != "standard":
            raise _invalid("AvgStdPrice sets the fixed cost on a standard-cost item.")
        standard = _quantity(payload["AvgStdPrice"], allow_zero=True)
    if effective == "standard" and ("AvgStdPrice" in payload or "ItemWarehouseInfoCollection" in payload):
        method = "standard"
    if effective != "standard":
        standard = None
    if (method, standard) != (tuple(current) if current else (None, None)):
        if db.execute("SELECT 1 FROM inventory WHERE company = ? AND item_code = ?", (company, item)).fetchone():
            raise _invalid("Set the item's valuation method and company standard cost before its first stock movement.")
        db.execute("""INSERT INTO item_valuation VALUES (?, ?, ?, ?) ON CONFLICT (company, item)
                      DO UPDATE SET method = excluded.method, standard_price = excluded.standard_price""",
                   (company, item, method, standard))
        if effective != "standard":
            db.execute("DELETE FROM warehouse_standard_prices WHERE company = ? AND item = ?", (company, item))
    if "ItemWarehouseInfoCollection" not in payload:
        return
    if effective != "standard" or (settings and settings["scope"] != "warehouse"):
        raise _invalid("Warehouse standard prices require warehouse-level standard costing.")
    details = payload["ItemWarehouseInfoCollection"]
    if not isinstance(details, list) or not details:
        raise _invalid("ItemWarehouseInfoCollection must contain warehouse standard prices.")
    seen = set()
    for detail in details:
        _fields(detail, ("WarehouseCode", "StandardAveragePrice"))
        warehouse = _required_text(detail, "WarehouseCode")
        store._require_master(db, company, "Warehouses", warehouse)
        price = _quantity(detail["StandardAveragePrice"], allow_zero=True)
        if warehouse in seen:
            raise _invalid("A warehouse standard price can be supplied only once per request.")
        seen.add(warehouse)
        previous = _warehouse_price(db, company, item, warehouse)
        if price == previous:
            continue
        if store._stock_position(db, company, item, warehouse)[1]:
            raise _invalid("Set the warehouse standard cost before the first stock movement in that warehouse.")
        db.execute("""INSERT INTO warehouse_standard_prices VALUES (?, ?, ?, ?)
                      ON CONFLICT (company, item, warehouse) DO UPDATE SET price = excluded.price""",
                   (company, item, warehouse, price))


def item_valuation_fields(db, company, item, management):
    settings = _settings(db, company)
    row = _item_cost_config(db, company, item)
    if not settings and not row:
        return {}
    method = effective_method(settings, row, management)
    fields = {"CostAccountingMethod": METHODS[method][0]}
    if method == "standard" and row and row["standard_price"] is not None:
        fields["AvgStdPrice"] = _as_number(row["standard_price"])
    return fields


def _warehouse_price(db, company, item, warehouse):
    row = db.execute("SELECT price FROM warehouse_standard_prices WHERE company = ? AND item = ? AND warehouse = ?",
                     (company, item, warehouse)).fetchone()
    return row["price"] if row else None


def _standard_price(db, company, item, location, config):
    override = _warehouse_price(db, company, item, location) if location else None
    return override if override is not None else config["standard_price"] if config else None


def rounded_ratio(numerator, denominator):
    return (numerator + denominator // 2) // denominator


def _checked_amount(value):
    if abs(value) > _MAX_AMOUNT:
        raise _invalid("The movement exceeds the supported monetary amount.")
    return value


def line_price(db, company, entity, entry, number, line, inherited=None):
    prices = {_quantity(line[field], allow_zero=True) for field in PRICE_FIELDS if field in line}
    if len(prices) > 1:
        raise _invalid("Price and UnitPrice must match in the undiscounted price profile.")
    price = next(iter(prices), inherited)
    if price is not None:
        db.execute("INSERT INTO document_unit_prices VALUES (?, ?, ?, ?, ?)", (company, entity, entry, number, price))
    return price


def get_price(db, company, entity, entry, line):
    row = db.execute("""SELECT price FROM document_unit_prices WHERE company = ? AND entity = ?
                        AND document = ? AND line_number = ?""", (company, entity, entry, line)).fetchone()
    return None if row is None else row["price"]


def represented_price(db, company, entity, entry, line):
    price = get_price(db, company, entity, entry, line)
    return {} if price is None else dict.fromkeys(PRICE_FIELDS, _as_number(price))


def receipt_value(price, quantity):
    return None if price is None else rounded_ratio(price * quantity, _UNITS)


def _inventory_account(db, company, warehouse, accounts):
    row = db.execute("SELECT stock_account FROM warehouses WHERE company = ? AND code = ?", (company, warehouse)).fetchone()
    return row["stock_account"] or accounts["inventory"]


def _add_journal(store, db, company, posting, entries):
    from .finance_setup import check_period

    amounts = {}
    for account, value in entries:
        amounts[account] = amounts.get(account, 0) + value
    if not any(amounts.values()):
        return
    check_period(db, company, posting.entity, posting.date)
    if sum(amounts.values()):
        raise RuntimeError("Inventory journal is out of balance.")
    row = db.execute("SELECT entry FROM journal_entries WHERE company = ? AND entity = ? AND document = ?",
                     (company, posting.entity, posting.document)).fetchone()
    if row is None:
        entry = store._next_entry(db, company, "journal_entries")
        db.execute("INSERT INTO journal_entries VALUES (?, ?, ?, ?, ?)",
                   (company, entry, posting.entity, posting.document, posting.date))
    else:
        entry = row["entry"]
    for account, value in amounts.items():
        if not value:
            continue
        previous = db.execute("SELECT balance FROM journal_lines WHERE company = ? AND entry = ? AND account = ?",
                              (company, entry, account)).fetchone()
        current = _checked_amount(value + (int(previous["balance"]) if previous else 0))
        db.execute("""INSERT INTO journal_lines VALUES (?, ?, ?, ?) ON CONFLICT (company, entry, account)
                      DO UPDATE SET balance = excluded.balance""", (company, entry, account, str(current)))
    db.execute("DELETE FROM journal_lines WHERE company = ? AND entry = ? AND balance = '0'", (company, entry))
    db.execute("""DELETE FROM journal_entries WHERE company = ? AND entry = ? AND NOT EXISTS
                  (SELECT 1 FROM journal_lines WHERE company = ? AND entry = ?)""", (company, entry, company, entry))


def _settings(db, company):
    return db.execute("SELECT * FROM valuation_settings WHERE company = ?", (company,)).fetchone()


def _offset_value(db, company, posting, value, standard_document_value):
    if posting.original_receipt is None:
        return value if standard_document_value is None else standard_document_value
    original = db.execute("""SELECT COALESCE(offset_value, value) FROM valuation_entries
                             WHERE company = ? AND entity = ? AND document = ? AND line_number = ?""",
                          (company, posting.entity, posting.original_receipt, posting.line)).fetchone()
    if original is None:
        raise _invalid("The cancelled receipt has no original valuation entry.")
    return -int(original[0])


def _journal_value(store, db, company, warehouse, posting, value, offset_value, settings, method):
    if settings["mode"] != "perpetual" or posting.entity == "StockTransfers":
        return
    accounts = {**ACCOUNTS, **json.loads(settings["accounts"])}
    offset = accounts[posting.offset or OFFSETS[posting.entity]]
    inventory = _inventory_account(db, company, warehouse, accounts)
    variance = accounts["variance" if method == "standard" else "price-difference"]
    _add_journal(store, db, company, posting, ((inventory, value), (offset, -offset_value),
                                              (variance, offset_value - value)))


def book_transfer(store, db, company, posting, source, destination, outgoing_value, incoming_value):
    settings = _settings(db, company)
    if settings is None or settings["mode"] != "perpetual":
        return
    accounts = {**ACCOUNTS, **json.loads(settings["accounts"])}
    outgoing = _inventory_account(db, company, source, accounts)
    incoming = _inventory_account(db, company, destination, accounts)
    _add_journal(store, db, company, posting, ((outgoing, -outgoing_value), (incoming, incoming_value),
                                              (accounts["variance"], outgoing_value - incoming_value)))


def _fifo_release(db, company, item, location, needed, posting):
    reference = posting.receipt_source
    if posting.original_receipt is not None:
        reference = posting.entity, posting.original_receipt, posting.line
    preferred = -1
    if reference is not None:
        source = db.execute("""SELECT entry FROM valuation_entries WHERE company = ? AND entity = ?
                              AND document = ? AND line_number = ? AND quantity > 0""", (company, *reference)).fetchone()
        if source is not None:
            preferred = source["entry"]
    reversing_return = posting.original_receipt is not None and posting.entity in ("Returns", "CreditNotes")
    rows = db.execute("""SELECT entry, origin_sequence, open_quantity, open_value FROM fifo_layers
                         WHERE company = ? AND item = ? AND location = ? AND open_quantity > 0
                         AND (? = 0 OR opened_sequence = ?)
                         ORDER BY (opened_sequence = ? OR origin_sequence = ?) DESC, origin_sequence, entry""",
                      (company, item, location, reversing_return, preferred, preferred, preferred)).fetchall()
    open_layers = {row["entry"]: [row["open_quantity"], int(row["open_value"]), row["origin_sequence"]] for row in rows}
    chosen = {}
    for layer, quantity in posting.preferred_layers:
        if layer in open_layers:
            chosen[layer] = chosen.get(layer, 0) + quantity
    used = {}
    for layer, limit in chain(chosen.items(), ((layer, needed) for layer in open_layers)):
        available, value, origin = open_layers[layer]
        quantity = min(needed, available, limit)
        if not quantity:
            continue
        amount = rounded_ratio(value * quantity, available)
        _checked_amount(rounded_ratio(amount * _UNITS, quantity))
        db.execute("UPDATE fifo_layers SET open_quantity = ?, open_value = ? WHERE company = ? AND entry = ?",
                   (available - quantity, str(value - amount), company, layer))
        open_layers[layer][:2] = [available - quantity, value - amount]
        prior_quantity, prior_amount = used.get(layer, (0, 0))
        used[layer] = prior_quantity + quantity, prior_amount + amount
        needed -= quantity
        if not needed:
            return tuple(LayerPiece(key, open_layers[key][2], size, cost) for key, (size, cost) in used.items())
    raise _invalid("There is insufficient open quantity in FIFO stock layers.")


def _fifo_receive(store, db, company, item, location, sequence, pieces):
    created = []
    for piece in pieces:
        entry = store._next_entry(db, company, "fifo_layers")
        origin = piece.origin or sequence
        db.execute("INSERT INTO fifo_layers VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (company, entry, item, location, sequence, origin, piece.quantity, str(piece.value)))
        created.append(LayerPiece(entry, origin, piece.quantity, piece.value))
    return tuple(created)


def _average_movement(delta, inbound_value, quantity, value, last_cost, had_balance):
    if delta < 0:
        return -rounded_ratio(value * -delta, quantity)
    if inbound_value is not None:
        return inbound_value
    if quantity:
        return rounded_ratio(value * delta, quantity)
    if not had_balance:
        raise _invalid("UnitPrice is required for the first valued receipt in this cost pool.")
    return rounded_ratio(last_cost * delta, _UNITS)


def record_valuation(store, db, company, posting, item, warehouse, delta, value, balance, cost, method, offset_value,
                     *, tracking=None, reval_layer=None):
    from .finance_setup import check_period

    check_period(db, company, posting.entity, posting.date)
    sequence = store._next_entry(db, company, "valuation_entries")
    db.execute("""INSERT INTO valuation_entries (company, entry, entity, document, line_number, item, warehouse, posting_date,
                  quantity, value, balance, average_cost, method, offset_value, tracking, reval_layer)
                  VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
               (company, sequence, posting.entity, posting.document, posting.line, item, warehouse, posting.date,
                delta, str(_checked_amount(value)), str(_checked_amount(balance)), str(_checked_amount(cost)),
                METHODS[method][1], str(_checked_amount(offset_value)), tracking, reval_layer))
    return sequence


def change_value(store, db, company, item, warehouse, delta, posting, inbound_value, carried_layers=(), positions=()):
    settings = _settings(db, company)
    if settings is None:
        return None
    if posting is None:
        raise _invalid("This movement requires a source document for inventory valuation.")
    location = warehouse if settings["scope"] == "warehouse" else ""
    config = _item_cost_config(db, company, item)
    management = store._require_master(db, company, "Items", item)["management"]
    method = effective_method(settings, config, management)
    if method == "serial-batch":
        from .number_valuation import change_numbers

        return change_numbers(store, db, company, item, warehouse, delta, posting, settings, inbound_value, positions)
    row = db.execute("SELECT * FROM inventory_costs WHERE company = ? AND item = ? AND location = ?",
                     (company, item, location)).fetchone()
    quantity, value, last_cost = (int(row[key]) for key in ("quantity", "value", "last_cost")) if row else (0, 0, 0)
    remaining = quantity + delta
    if remaining < 0:
        raise _invalid("Insufficient valued stock in the cost pool.")
    pieces = ()
    standard_document_value = None
    if method == "standard":
        last_cost = _standard_price(db, company, item, location, config)
        if last_cost is None:
            raise _invalid("Set the item's standard cost before posting stock movements.")
        movement = rounded_ratio(last_cost * remaining, _UNITS) - value
        if posting.offset != "wip" and not (posting.receipt_source and posting.receipt_source[0] == "Returns"):
            standard_document_value = inbound_value if delta > 0 else posting.settlement_value
    elif method == "fifo" and delta < 0:
        pieces = _fifo_release(db, company, item, location, -delta, posting)
        movement = -sum(piece.value for piece in pieces)
    elif method == "moving-average" and delta < 0 and (
        posting.original_receipt is not None and posting.entity in ("Returns", "CreditNotes")
        or posting.receipt_source and posting.receipt_source[0] == "Returns" and posting.settlement_value is not None
    ):
        booked = (_offset_value(db, company, posting, 0, None) if posting.original_receipt is not None
                  else posting.settlement_value)
        movement = max(booked, -value) if remaining else -value
    else:
        movement = _average_movement(delta, inbound_value, quantity, value, last_cost, row is not None)
        if method == "fifo":
            pieces = carried_layers or (LayerPiece(0, 0, delta, movement),)
            assert sum(piece.quantity for piece in pieces) == delta and sum(piece.value for piece in pieces) == movement
    _checked_amount(movement)
    _checked_amount(rounded_ratio(abs(movement) * _UNITS, abs(delta)))
    balance = _checked_amount(value + movement)
    if remaining and method != "standard":
        last_cost = _checked_amount(rounded_ratio(balance * _UNITS, remaining))
    offset_value = _checked_amount(_offset_value(db, company, posting, movement, standard_document_value))
    db.execute("""INSERT INTO inventory_costs VALUES (?, ?, ?, ?, ?, ?)
                  ON CONFLICT (company, item, location) DO UPDATE SET quantity = excluded.quantity,
                  value = excluded.value, last_cost = excluded.last_cost""",
               (company, item, location, str(remaining), str(balance), str(last_cost)))
    sequence = record_valuation(store, db, company, posting, item, warehouse, delta, movement, balance,
                                last_cost, method, offset_value)
    if pieces:
        sign = 1 if delta > 0 else -1
        if sign > 0:
            pieces = _fifo_receive(store, db, company, item, location, sequence, pieces)
        db.executemany("INSERT INTO fifo_layer_movements VALUES (?, ?, ?, ?, ?)",
                       [(company, sequence, piece.layer, sign * piece.quantity, str(sign * piece.value)) for piece in pieces])
    _journal_value(store, db, company, warehouse, posting, movement, offset_value, settings, method)
    return CostChange(movement, pieces)


def inventory_unit_cost(db, company, item, warehouse):
    settings = _settings(db, company)
    config = _item_cost_config(db, company, item)
    method = (config["method"] if config else None) or (settings["method"] if settings else None)
    location = warehouse if not settings or settings["scope"] == "warehouse" else ""
    if method == "standard":
        return _standard_price(db, company, item, location, config)
    row = db.execute("""SELECT cost.last_cost FROM inventory_costs cost JOIN valuation_settings settings USING (company)
                        WHERE cost.company = ? AND cost.item = ?
                          AND cost.location = CASE WHEN settings.scope = 'warehouse' THEN ? ELSE '' END""",
                     (company, item, warehouse)).fetchone()
    return None if row is None else int(row["last_cost"])


def stock_cost(db, company, item, warehouse):
    price = inventory_unit_cost(db, company, item, warehouse)
    return {} if price is None else {"StandardAveragePrice": _as_number(price)}


def represent_journal(db, company, row):
    lines = []
    records = db.execute("""SELECT l.*, p.card_code FROM journal_lines l LEFT JOIN finance_journal_parties p
                         USING (company, entry, account) WHERE l.company = ? AND l.entry = ? ORDER BY l.account""",
                         (company, row["entry"]))
    for record in records:
        value = int(record["balance"])
        if value:
            lines.append({"Line_ID": len(lines), "AccountCode": record["account"], "ShortName": record["card_code"] or record["account"],
                          "Debit": _as_number(max(value, 0)), "Credit": _as_number(max(-value, 0))})
    return {"JdtNum": row["entry"], "OriginalJournal": JOURNAL_TYPES[row["entity"]], "Original": row["document"],
            "BaseReference": str(row["document"]), "ReferenceDate": row["posting_date"], "JournalEntryLines": lines}
