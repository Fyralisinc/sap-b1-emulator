"""Batch, serial and bin stock for explicitly allocated movements."""

import json
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from .state import _DECIMAL_STRING, _MAX_ENTRY, _UNITS, _as_number, _date, _fields, _invalid, _missing, _quantity, _required_text
from .valuation import book_transfer

ITEM_FLAGS = ("ManageBatchNumbers", "ManageSerialNumbers")
BIN_FLAG = "EnableBinLocations"
DOCUMENT_BINS = "DocumentLinesBinAllocations"
TRANSFER_BINS = "StockTransferLinesBinAllocations"
NUMBER_FIELDS = ("BatchNumbers", "SerialNumbers")
DOCUMENT_FIELDS = (*NUMBER_FIELDS, DOCUMENT_BINS)
TRANSFER_FIELDS = (*NUMBER_FIELDS, TRANSFER_BINS)
SCHEMA = """
CREATE TABLE IF NOT EXISTS bin_locations (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    code TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    PRIMARY KEY (company, entry),
    UNIQUE (company, code),
    FOREIGN KEY (company, warehouse) REFERENCES warehouses (company, code)
);
CREATE TABLE IF NOT EXISTS tracked_numbers (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    item TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('batch', 'serial')),
    number TEXT NOT NULL,
    system_number INTEGER NOT NULL,
    manufacture_date TEXT,
    expiry_date TEXT,
    PRIMARY KEY (company, entry),
    UNIQUE (company, item, kind, number),
    UNIQUE (company, item, kind, system_number),
    FOREIGN KEY (company, item) REFERENCES items (company, code)
);
CREATE VIEW IF NOT EXISTS batch_number_details AS SELECT * FROM tracked_numbers WHERE kind = 'batch';
CREATE VIEW IF NOT EXISTS serial_number_details AS SELECT * FROM tracked_numbers WHERE kind = 'serial';
CREATE TABLE IF NOT EXISTS allocated_stock (
    company TEXT NOT NULL,
    item TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    bin INTEGER NOT NULL,
    tracking INTEGER NOT NULL,
    quantity TEXT NOT NULL,
    PRIMARY KEY (company, item, warehouse, bin, tracking),
    FOREIGN KEY (company, item, warehouse) REFERENCES inventory (company, item_code, warehouse_code)
);
CREATE TABLE IF NOT EXISTS movement_allocations (
    company TEXT NOT NULL,
    entity TEXT NOT NULL,
    entry INTEGER NOT NULL,
    line_number INTEGER NOT NULL,
    allocation TEXT NOT NULL,
    PRIMARY KEY (company, entity, entry, line_number)
);
CREATE TABLE IF NOT EXISTS allocation_log (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    entity TEXT NOT NULL,
    document INTEGER NOT NULL,
    line_number INTEGER NOT NULL,
    item TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    kind TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    PRIMARY KEY (company, entry)
);
CREATE TABLE IF NOT EXISTS allocation_log_positions (
    company TEXT NOT NULL,
    entry INTEGER PRIMARY KEY,
    log_entry INTEGER NOT NULL,
    bin INTEGER NOT NULL,
    tracking INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    FOREIGN KEY (company, log_entry) REFERENCES allocation_log (company, entry)
);
"""


def flag(payload, field):
    value = payload.get(field, "tNO")
    if value not in ("tYES", "tNO"):
        raise _invalid(f"{field} must be tYES or tNO.")
    return value == "tYES"


def item_management(payload, current=None):
    settings = {field: current == kind for field, kind in zip(ITEM_FLAGS, ("batch", "serial"))}
    for field in ITEM_FLAGS:
        if field in payload:
            settings[field] = flag(payload, field)
    if all(settings.values()):
        raise _invalid("An item can be managed by batch or by serial number.")
    return next((kind for field, kind in zip(ITEM_FLAGS, ("batch", "serial")) if settings[field]), "")


def create_bin(store, db, company, payload):
    _fields(payload, ("Warehouse", "BinCode"))
    warehouse = _required_text(payload, "Warehouse")
    code = _required_text(payload, "BinCode")
    if not store._require_master(db, company, "Warehouses", warehouse)["bin_enabled"]:
        raise _invalid("Bin locations must be enabled in this warehouse.")
    if db.execute("SELECT 1 FROM bin_locations WHERE company = ? AND code = ?", (company, code)).fetchone():
        raise _invalid("BinCode must be unique in this company.")
    entry = store._next_entry(db, company, "bin_locations")
    db.execute("INSERT INTO bin_locations VALUES (?, ?, ?, ?)", (company, entry, code, warehouse))
    return entry


def stock_modes(db, company, item, warehouse):
    row = db.execute("""SELECT items.management, warehouses.bin_enabled FROM items
                        JOIN warehouses ON warehouses.company = items.company
                        WHERE items.company = ? AND items.code = ? AND warehouses.code = ?""",
                     (company, item, warehouse)).fetchone()
    return row["management"], bool(row["bin_enabled"])


def patch_warehouse_bin(db, company, warehouse, payload):
    _fields(payload, (), ("DefaultBin", "DefaultBinEnforced"))
    if not payload:
        raise _invalid("Specify a default bin setting.")
    row = db.execute("SELECT * FROM warehouses WHERE company = ? AND code = ?", (company, warehouse)).fetchone()
    if row is None:
        raise _missing("Warehouses", warehouse)
    if not row["bin_enabled"]:
        raise _invalid("Default bin settings require a bin-enabled warehouse.")
    entry = payload.get("DefaultBin", row["default_bin"])
    if entry is not None:
        count_bin(db, company, warehouse, True, {"BinEntry": entry})
    enforced = flag(payload, "DefaultBinEnforced") if "DefaultBinEnforced" in payload else row["enforce_default_bin"]
    if enforced and entry is None:
        raise _invalid("A default bin is required to enforce receiving into it.")
    db.execute("UPDATE warehouses SET default_bin = ?, enforce_default_bin = ? WHERE company = ? AND code = ?",
               (entry, enforced, company, warehouse))


def _collection(line, key):
    values = line.get(key, [])
    if not isinstance(values, list):
        raise _invalid(f"{key} must be an array.")
    return values


def _key(value, field):
    if type(value) is not int or not 0 < value <= _MAX_ENTRY:
        raise _invalid(f"{field} must be a positive integer key.")
    return value


def _track_number(store, db, company, item, kind, detail, incoming):
    field = "BatchNumber" if kind == "batch" else "InternalSerialNumber"
    optional = ("BaseLineNumber", "SystemSerialNumber", "ManufacturingDate", "ExpiryDate")
    if kind == "batch":
        _fields(detail, (field, "Quantity"), optional)
    else:
        _fields(detail, (), (field, "Quantity", *optional))
    dates = {name: _date({"DocDate": detail[name]}, None) for name in ("ManufacturingDate", "ExpiryDate")
             if name in detail}
    number = _required_text(detail, field) if field in detail else None
    if number is not None and len(number.encode("utf-16-le")) > (64 if kind == "batch" else 72):
        raise _invalid(f"{field} exceeds the supported length.")
    system = _key(detail["SystemSerialNumber"], "SystemSerialNumber") if "SystemSerialNumber" in detail else None
    if system is not None:
        found = db.execute("""SELECT * FROM tracked_numbers WHERE company = ? AND item = ?
                              AND kind = ? AND system_number = ?""", (company, item, kind, system)).fetchone()
        if found is None or (number is not None and found["number"] != number):
            raise _invalid("SystemSerialNumber must identify the supplied number for this item.")
    else:
        if number is None:
            raise _invalid(f"{field} or SystemSerialNumber is required.")
        found = db.execute("""SELECT * FROM tracked_numbers WHERE company = ? AND item = ?
                              AND kind = ? AND number = ?""", (company, item, kind, number)).fetchone()
    if found is None:
        if not incoming:
            raise _invalid(f"{field} {number!r} has no stock history for this item.")
        entry = store._next_entry(db, company, "tracked_numbers")
        system = db.execute("""SELECT COALESCE(MAX(system_number), 0) + 1 FROM tracked_numbers
                               WHERE company = ? AND item = ? AND kind = ?""", (company, item, kind)).fetchone()[0]
        db.execute("INSERT INTO tracked_numbers VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (company, entry, item, kind, number, system, dates.get("ManufacturingDate"), dates.get("ExpiryDate")))
        found = store._find(db, company, "tracked_numbers", "entry", entry)
    if any(dates[name] != found[column] for name, column in
           (("ManufacturingDate", "manufacture_date"), ("ExpiryDate", "expiry_date")) if name in dates):
        raise _invalid("Number dates must match the existing batch or serial master.")
    return found


def _number_allocations(store, db, company, item, kind, line, quantity, number, incoming):
    key = "BatchNumbers" if kind == "batch" else "SerialNumbers"
    values = {field: _collection(line, field) for field in NUMBER_FIELDS}
    if any(values[field] for field in NUMBER_FIELDS if not kind or field != key):
        raise _invalid("Number allocations must match the item's management type.")
    if not kind:
        return [(0, quantity)], {}
    allocations = []
    represented = []
    seen = set()
    for detail in values[key]:
        master = _track_number(store, db, company, item, kind, detail, incoming)
        if detail.get("BaseLineNumber", number) != number or master["entry"] in seen:
            raise _invalid("Number allocations must be unique and refer to the current document line.")
        seen.add(master["entry"])
        allocated = _quantity(detail.get("Quantity", 1))
        if kind == "serial" and allocated != _UNITS:
            raise _invalid("Each serial number must allocate exactly one inventory unit.")
        allocations.append((master["entry"], allocated))
        field = "BatchNumber" if kind == "batch" else "InternalSerialNumber"
        represented.append({field: master["number"], "Quantity": _as_number(allocated),
                            "SystemSerialNumber": master["system_number"], "BaseLineNumber": number,
                            **number_dates(master)})
    if sum(amount for _, amount in allocations) != quantity:
        raise _invalid(f"{key} must allocate the entire inventory quantity.")
    return allocations, {key: represented}


def _bin_allocations(db, company, line, number, allocations, sides, kind, transfer):
    key = TRANSFER_BINS if transfer else DOCUMENT_BINS
    balances = {action: defaultdict(int) for action, _, _, _ in sides}
    positions = {action: [] for action, _, _, _ in sides}
    side_by_action = {action: (warehouse, enabled) for action, warehouse, enabled, _ in sides}
    represented = []
    for detail in _collection(line, key):
        required = ("BinAbsEntry", "Quantity", "BinActionType") if transfer else ("BinAbsEntry", "Quantity")
        _fields(detail, required, ("SerialAndBatchNumbersBaseLine", "BaseLineNumber", "AllowNegativeQuantity"))
        action = detail.get("BinActionType")
        if not isinstance(action, (str, type(None))) or action not in side_by_action:
            raise _invalid("BinActionType must identify the source or destination side of the transfer.")
        warehouse, enabled = side_by_action[action]
        if not enabled or detail.get("BaseLineNumber", number) != number or flag(detail, "AllowNegativeQuantity"):
            raise _invalid("Bin allocations require a bin-enabled warehouse, the current line and nonnegative stock.")
        bin_entry = _key(detail["BinAbsEntry"], "BinAbsEntry")
        if not db.execute("SELECT 1 FROM bin_locations WHERE company = ? AND entry = ? AND warehouse = ?",
                          (company, bin_entry, warehouse)).fetchone():
            raise _invalid("BinAbsEntry must identify a bin in the allocated warehouse.")
        reference = detail.get("SerialAndBatchNumbersBaseLine", -1)
        valid_reference = type(reference) is int and (0 <= reference < len(allocations) if kind else reference == -1)
        if not valid_reference:
            raise _invalid("Bin allocations must reference the zero-based batch or serial allocation, or -1 for an unmanaged item.")
        track, _ = allocations[reference if kind else 0]
        quantity = _quantity(detail["Quantity"])
        if kind == "serial" and quantity != _UNITS:
            raise _invalid("A serial number must be allocated to a single bin on each side.")
        balances[action][track] += quantity
        positions[action].append((bin_entry, track, quantity))
        represented.append({**detail, "Quantity": _as_number(quantity), "BaseLineNumber": number,
                            "SerialAndBatchNumbersBaseLine": reference})
    for action, warehouse, enabled, sign in sides:
        if enabled:
            if sign > 0:
                default, enforced = db.execute("SELECT default_bin, enforce_default_bin FROM warehouses WHERE company = ? AND code = ?",
                                               (company, warehouse)).fetchone()
                if default is not None and not positions[action]:
                    positions[action] = [(default, track, amount) for track, amount in allocations]
                    for index, (track, amount) in enumerate(allocations):
                        detail = {"BinAbsEntry": default, "Quantity": _as_number(amount), "BaseLineNumber": number,
                                  "SerialAndBatchNumbersBaseLine": index if kind else -1}
                        if transfer:
                            detail["BinActionType"] = action
                        represented.append(detail)
                    continue
                if enforced and any(bin_entry != default for bin_entry, _, _ in positions[action]):
                    raise _invalid("This warehouse requires incoming stock to be assigned to its default bin.")
            if balances[action] != dict(allocations):
                raise _invalid("Bin allocations must cover the full inventory quantity for each batch or serial number and warehouse side.")
        else:
            positions[action] = [(0, track, quantity) for track, quantity in allocations] if kind else []
    return positions, {key: represented} if represented else {}


def _change_position(db, company, item, warehouse, kind, bin_entry, track, delta):
    current = db.execute("""SELECT quantity FROM allocated_stock
                            WHERE company = ? AND item = ? AND warehouse = ? AND bin = ? AND tracking = ?""",
                         (company, item, warehouse, bin_entry, track)).fetchone()
    quantity = (int(current["quantity"]) if current else 0) + delta
    if quantity < 0:
        raise _invalid("Insufficient stock in the selected bin, batch, or serial number.")
    if kind == "serial" and delta > 0 and db.execute(
        "SELECT 1 FROM allocated_stock WHERE company = ? AND tracking = ? AND quantity <> '0' LIMIT 1",
        (company, track),
    ).fetchone():
        raise _invalid("This serial number is already in stock.")
    db.execute("""INSERT INTO allocated_stock VALUES (?, ?, ?, ?, ?, ?)
                  ON CONFLICT (company, item, warehouse, bin, tracking) DO UPDATE SET quantity = excluded.quantity""",
               (company, item, warehouse, bin_entry, track, str(quantity)))


def change_allocated_side(store, db, company, posting, item, warehouse, kind, signed_quantity, positions, *,
                          inbound_value=None, carried_layers=()):
    value = store._change_stock(db, company, item, warehouse, signed_quantity, allocated=True, posting=posting,
                                inbound_value=inbound_value, carried_layers=carried_layers, positions=positions)
    if not positions:
        return value
    for bin_entry, track, delta in positions:
        _change_position(db, company, item, warehouse, kind, bin_entry, track, delta)
    log = store._next_entry(db, company, "allocation_log")
    db.execute("INSERT INTO allocation_log VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (company, log, posting.entity, posting.document, posting.line, item, warehouse, kind, signed_quantity))
    position_rows = [(company, log, bin_entry, track, delta) for bin_entry, track, delta in positions]
    db.executemany("""INSERT INTO allocation_log_positions (company, log_entry, bin, tracking, quantity)
                      VALUES (?, ?, ?, ?, ?)""", position_rows)
    return value


def count_bin(db, company, warehouse, enabled, line):
    if not enabled:
        if "BinEntry" in line:
            raise _invalid("BinEntry requires a bin-enabled warehouse.")
        return 0
    entry = _key(line.get("BinEntry"), "BinEntry")
    if db.execute("SELECT 1 FROM bin_locations WHERE company = ? AND warehouse = ? AND entry = ?",
                  (company, warehouse, entry)).fetchone() is None:
        raise _invalid("BinEntry must identify a bin in the counted warehouse.")
    return entry


def bin_quantity(db, company, item, warehouse, entry):
    rows = db.execute("SELECT quantity FROM allocated_stock WHERE company = ? AND item = ? AND warehouse = ? AND bin = ?",
                      (company, item, warehouse, entry))
    return sum(int(row["quantity"]) for row in rows)


POST_NUMBER_FIELDS = ("InventoryPostingBatchNumbers", "InventoryPostingSerialNumbers")
COUNT_NUMBER_FIELDS = ("InventoryCountingBatchNumbers", "InventoryCountingSerialNumbers")


def count_observations(kind, line, quantity):
    key = COUNT_NUMBER_FIELDS[0 if kind == "batch" else 1]
    if any(field in line for field in COUNT_NUMBER_FIELDS if not kind or field != key):
        raise _invalid("Counted number rows must match the item's management type.")
    if key not in line:
        return {}
    if quantity is None:
        raise _invalid("Only a counted line can specify counted batch or serial numbers.")
    field = "BatchNumber" if kind == "batch" else "InternalSerialNumber"
    details = {}
    total = 0
    for detail in _collection(line, key):
        required = (field, "Quantity") if kind == "batch" else (field,)
        _fields(detail, required, ("Quantity", "ManufactureDate", "ExpiryDate"))
        identity = _required_text(detail, field)
        if identity in details:
            raise _invalid("An inventory count line can include a batch or serial number only once.")
        amount = _quantity(detail.get("Quantity", 1))
        if kind == "serial" and amount != _UNITS:
            raise _invalid("Each serial number must count exactly one inventory unit.")
        for date in ("ManufactureDate", "ExpiryDate"):
            if date in detail:
                _date({"DocDate": detail[date]}, None)
        details[identity] = {**detail, "Quantity": _as_number(amount)}
        total += amount
    if total != quantity:
        raise _invalid(f"{key} must cover the counted inventory quantity.")
    return {key: list(details.values())}


def count_differences(db, company, item, warehouse, bin_entry, kind, observed):
    counted_key, posted_key = ((COUNT_NUMBER_FIELDS[0], POST_NUMBER_FIELDS[0]) if kind == "batch"
                                else (COUNT_NUMBER_FIELDS[1], POST_NUMBER_FIELDS[1]))
    if counted_key not in observed:
        return {}
    field = "BatchNumber" if kind == "batch" else "InternalSerialNumber"
    quantities = {row["number"]: int(row["quantity"]) for row in db.execute(
        """SELECT tracked_numbers.number, allocated_stock.quantity FROM allocated_stock
           JOIN tracked_numbers ON tracked_numbers.company = allocated_stock.company
               AND tracked_numbers.entry = allocated_stock.tracking
           WHERE allocated_stock.company = ? AND allocated_stock.item = ? AND allocated_stock.warehouse = ?
               AND allocated_stock.bin = ? AND allocated_stock.quantity <> '0'""",
        (company, item, warehouse, bin_entry),
    )}
    differences = []
    for detail in observed[counted_key]:
        identity = detail[field]
        change = _quantity(detail["Quantity"]) - quantities.pop(identity, 0)
        if change:
            differences.append({**detail, "Quantity": _as_number(change)})
    differences.extend({field: identity, "Quantity": _as_number(-quantity)} for identity, quantity in quantities.items())
    return {posted_key: differences}


def posting_adjustments(store, db, company, item, kind, bin_entry, variance, line):
    key = POST_NUMBER_FIELDS[0 if kind == "batch" else 1]
    collections = {field: _collection(line, field) for field in POST_NUMBER_FIELDS}
    if any(values for field, values in collections.items() if not kind or field != key):
        raise _invalid("Posting allocations must match the item's management type.")
    if not kind:
        return [(bin_entry, 0, variance)] if bin_entry and variance else [], {}
    seen, positions, represented = set(), [], []
    for detail in collections[key]:
        if not isinstance(detail, dict):
            raise _invalid("Expected a JSON object.")
        signed = _signed_adjustment(detail.get("Quantity"))
        if kind == "serial" and abs(signed) != _UNITS:
            raise _invalid("Each serial adjustment must be plus or minus one.")
        inputs = {name: value for name, value in detail.items() if name not in ("Quantity", "ManufactureDate")}
        if "ManufactureDate" in detail:
            inputs["ManufacturingDate"] = detail["ManufactureDate"]
        master = _track_number(store, db, company, item, kind, {**inputs, "Quantity": _as_number(abs(signed))}, signed > 0)
        if master["entry"] in seen:
            raise _invalid("A posted batch or serial can appear only once per count line.")
        seen.add(master["entry"])
        positions.append((bin_entry, master["entry"], signed))
        field = "BatchNumber" if kind == "batch" else "InternalSerialNumber"
        represented.append({field: master["number"], "Quantity": _as_number(signed)})
    if sum(amount for _, _, amount in positions) != variance:
        raise _invalid(f"{key} must reconcile to the counted variance.")
    return positions, {key: represented} if represented else {}


def _signed_adjustment(value):
    try:
        text = str(value)
        if not _DECIMAL_STRING.fullmatch(text):
            raise ValueError
        signed = Decimal(text)
    except (InvalidOperation, ValueError):
        raise _invalid("Quantity must be a nonzero inventory adjustment.") from None
    quantity = _quantity(signed.copy_abs())
    return -quantity if signed.is_signed() else quantity


def save_allocations(db, company, document, details):
    if details:
        db.execute("INSERT INTO movement_allocations VALUES (?, ?, ?, ?, ?)",
                   (company, *document, json.dumps(details, ensure_ascii=False)))


def apply_allocations(store, db, company, posting, item, quantity, line, *, source=None, destination=None,
                      inbound_value=None, receipt_layers=()):
    entity, entry, number = posting.entity, posting.document, posting.line
    transfer = entity == "StockTransfers"
    if source is None and destination is None:
        if any(_collection(line, field) for field in DOCUMENT_FIELDS):
            raise _invalid("Allocation rows require a stock-moving document line.")
        return
    warehouse = source or destination
    kind, bins = stock_modes(db, company, item, warehouse)
    if transfer:
        _, to_bins = stock_modes(db, company, item, destination)
        sides = [("batFromWarehouse", source, bins, -1), ("batToWarehouse", destination, to_bins, 1)]
    else:
        sides = [(None, warehouse, bins, -1 if source else 1)]
    allocations, tracking = _number_allocations(store, db, company, item, kind, line, quantity, number, source is None)
    positions, bin_details = _bin_allocations(db, company, line, number, allocations, sides, kind, transfer)
    if transfer and source == destination:
        if not bins:
            raise _invalid("Transfers within one warehouse require bin locations.")
        source_positions, destination_positions = positions["batFromWarehouse"], positions["batToWarehouse"]
        net = defaultdict(int)
        for sign, rows in ((-1, source_positions), (1, destination_positions)):
            for bin_entry, track, amount in rows:
                net[bin_entry, track] += sign * amount
        if not any(net.values()):
            raise _invalid("A bin transfer must move stock to a different bin.")
    outgoing = incoming = None
    for action, warehouse, _, sign in sides:
        carried = -outgoing.value if outgoing is not None else inbound_value
        value = change_allocated_side(store, db, company, posting, item, warehouse, kind, sign * quantity,
                                      [(bin_entry, track, sign * amount) for bin_entry, track, amount in positions[action]],
                                      inbound_value=carried if sign > 0 else None,
                                      carried_layers=outgoing.layers if outgoing is not None else receipt_layers)
        if sign < 0:
            outgoing = value
        else:
            incoming = value
    if transfer and outgoing is not None and incoming is not None:
        book_transfer(store, db, company, posting, source, destination, -outgoing.value, incoming.value)
    save_allocations(db, company, (entity, entry, number), {**tracking, **bin_details})


def represented_allocations(db, company, entity, entry, number):
    row = db.execute("""SELECT allocation FROM movement_allocations
                        WHERE company = ? AND entity = ? AND entry = ? AND line_number = ?""",
                     (company, entity, entry, number)).fetchone()
    return json.loads(row["allocation"]) if row else {}


def number_dates(row):
    return {field: row[column] for field, column in
            (("ManufacturingDate", "manufacture_date"), ("ExpiryDate", "expiry_date")) if row[column] is not None}
