"""Inventory receipts, issues, and transfers."""

from .allocations import DOCUMENT_BINS, DOCUMENT_FIELDS, TRANSFER_FIELDS, apply_allocations, represented_allocations
from .state import (
    _as_number,
    _date,
    _fields,
    _invalid,
    _modification_time,
    _quantity,
    _required_text,
)
from .uom import LINE_UOM_FIELDS, represented_line, resolve_line
from .valuation import PRICE_FIELDS, Posting, inventory_unit_cost, line_price, receipt_value, represented_price


_MOVEMENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS {table} (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    doc_date TEXT NOT NULL,
    update_date TEXT NOT NULL,
    update_time TEXT NOT NULL,
    PRIMARY KEY (company, entry)
);

CREATE TABLE IF NOT EXISTS {table}_lines (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    line_num INTEGER NOT NULL,
    item_code TEXT NOT NULL,
    warehouse_code TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (company, entry, line_num),
    FOREIGN KEY (company, entry) REFERENCES {table} (company, entry),
    FOREIGN KEY (company, item_code) REFERENCES items (company, code),
    FOREIGN KEY (company, warehouse_code) REFERENCES warehouses (company, code)
);
"""

_TRANSFER_HEADER = """
CREATE TABLE IF NOT EXISTS stock_transfers (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    doc_date TEXT NOT NULL,
    from_warehouse TEXT NOT NULL,
    to_warehouse TEXT NOT NULL,
    update_date TEXT NOT NULL,
    update_time TEXT NOT NULL,
    PRIMARY KEY (company, entry),
    FOREIGN KEY (company, from_warehouse) REFERENCES warehouses (company, code),
    FOREIGN KEY (company, to_warehouse) REFERENCES warehouses (company, code)
);
"""

MOVEMENT_SCHEMA = "".join(
    _MOVEMENT_SCHEMA.format(table=table)
    for table in ("inventory_gen_entries", "inventory_gen_exits")
) + _TRANSFER_HEADER + """
CREATE TABLE IF NOT EXISTS stock_transfers_lines (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    line_num INTEGER NOT NULL,
    item_code TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (company, entry, line_num),
    FOREIGN KEY (company, entry) REFERENCES stock_transfers (company, entry),
    FOREIGN KEY (company, item_code) REFERENCES items (company, code)
);

"""


def migrate_transfers(db):
    header = db.execute("SELECT sql FROM sqlite_master WHERE name = 'stock_transfers'").fetchone()[0]
    if "from_warehouse <> to_warehouse" not in header:
        return
    lines = db.execute("SELECT sql FROM sqlite_master WHERE name = 'stock_transfers_lines'").fetchone()[0]
    db.execute("ALTER TABLE stock_transfers_lines RENAME TO legacy_stock_transfers_lines")
    db.execute("ALTER TABLE stock_transfers RENAME TO legacy_stock_transfers")
    db.execute(_TRANSFER_HEADER)
    db.execute(lines)
    db.execute("INSERT INTO stock_transfers SELECT * FROM legacy_stock_transfers")
    db.execute("INSERT INTO stock_transfers_lines SELECT * FROM legacy_stock_transfers_lines")
    db.execute("DROP TABLE legacy_stock_transfers_lines")
    db.execute("DROP TABLE legacy_stock_transfers")


def _lines(data, field, header_fields=()):
    _fields(data, (field, *header_fields), ("DocDate",))
    lines = data[field]
    if not isinstance(lines, list) or not lines:
        raise _invalid(f"{field} must contain at least one line.")
    return lines


def create_movement(store, db, company, entity, table, data):
    from .finance_setup import check_period

    if entity == "StockTransfers":
        return _create_transfer(store, db, company, data)

    lines = _lines(data, "DocumentLines")
    linked = isinstance(lines[0], dict) and "BaseType" in lines[0]
    receipt = entity == "InventoryGenEntries"
    backflush_entries = {}
    automatic_byproducts = []
    update_date, update_time = _modification_time()
    doc_date = _date(data, update_date)
    check_period(db, company, entity, doc_date)
    entry = store._next_entry(db, company, table)
    db.execute(
        f"""INSERT INTO {table} (company, entry, doc_date, update_date, update_time)
            VALUES (?, ?, ?, ?, ?)""",
        (company, entry, doc_date, update_date, update_time),
    )
    for line_num, line in enumerate(lines):
        conversion = None
        parent = component_receipt = False
        if linked:
            from .production import backflush_components, production_line

            movement, conversion, parent, component_receipt = production_line(store, db, company, entity, line)
            item, warehouse, quantity, base_entry, base_line = movement
            if parent and receipt:
                _post_backflush(store, db, company, entry, base_entry, False, doc_date, update_date, update_time,
                                backflush_entries)
        else:
            optional = (*LINE_UOM_FIELDS, *DOCUMENT_FIELDS)
            if receipt:
                optional += PRICE_FIELDS
            _fields(line, ("ItemCode", "WarehouseCode", "Quantity"), optional)
            item = _required_text(line, "ItemCode")
            warehouse = _required_text(line, "WarehouseCode")
            quantity = _quantity(line["Quantity"])
            store._require_master(db, company, "Items", item)
            store._require_master(db, company, "Warehouses", warehouse)
            conversion = resolve_line(db, company, item, line, quantity)
            base_entry = base_line = None
        inventory_quantity = conversion.inventory_quantity if conversion else quantity
        price = None
        if receipt:
            inherited = _component_price(db, company, item, warehouse) if component_receipt else None
            price = line_price(db, company, entity, entry, line_num, line, inherited)
        posting = Posting(entity, entry, line_num, doc_date, "wip" if linked else None)
        apply_allocations(store, db, company, posting, item, inventory_quantity, line,
                          destination=warehouse if receipt else None, source=None if receipt else warehouse,
                          inbound_value=receipt_value(price, quantity))
        _insert_movement_line(db, table, company, entry, line_num,
                              (item, warehouse, quantity, base_entry, base_line), conversion,
                              line.get("TransactionType"))
        if parent:
            if receipt:
                automatic_byproducts.extend(backflush_components(store, db, company, base_entry, byproduct=True))
            else:
                _post_backflush(store, db, company, entry, base_entry, True, doc_date, update_date, update_time,
                                backflush_entries)
    for number, (component, conversion) in enumerate(automatic_byproducts, len(lines)):
        _post_automatic_component(store, db, company, "InventoryGenEntries", table, entry, number, doc_date,
                                  component, conversion)
    return entry


def _component_price(db, company, item, warehouse):
    from .valuation import _settings

    settings = _settings(db, company)
    if settings is not None and settings["mode"] == "perpetual":
        return inventory_unit_cost(db, company, item, warehouse) or 0
    return None


def _post_backflush(store, db, company, parent_document, order, receipt, date, update_date, update_time, entries):
    from .production import backflush_components

    components = backflush_components(store, db, company, order)
    if not components:
        return
    entity, table, link = (
        ("InventoryGenEntries", "inventory_gen_entries", "backflush_issue") if receipt
        else ("InventoryGenExits", "inventory_gen_exits", "backflush_receipt")
    )
    if entity not in entries:
        entry = store._next_entry(db, company, table)
        db.execute(
            f"""INSERT INTO {table} (company, entry, doc_date, update_date, update_time, {link})
                VALUES (?, ?, ?, ?, ?, ?)""",
            (company, entry, date, update_date, update_time, parent_document),
        )
        entries[entity] = (entry, 0)
    entry, first_line = entries[entity]
    for number, (component, conversion) in enumerate(components, first_line):
        _post_automatic_component(store, db, company, entity, table, entry, number, date, component, conversion)
    entries[entity] = (entry, first_line + len(components))


def _post_automatic_component(store, db, company, entity, table, entry, number, date, component, conversion):
    item, warehouse, quantity, _, _ = component
    receipt = entity == "InventoryGenEntries"
    posting = Posting(entity, entry, number, date, "wip")
    price = None
    if receipt:
        price = line_price(db, company, entity, entry, number, {}, _component_price(db, company, item, warehouse))
    line = {} if receipt else _backflush_bins(db, company, item, warehouse, quantity)
    apply_allocations(store, db, company, posting, item, quantity, line,
                      source=None if receipt else warehouse, destination=warehouse if receipt else None,
                      inbound_value=receipt_value(price, quantity))
    _insert_movement_line(db, table, company, entry, number, component, conversion)


def _backflush_bins(db, company, item, warehouse, remaining):
    location = db.execute("SELECT bin_enabled, default_bin FROM warehouses WHERE company = ? AND code = ?",
                          (company, warehouse)).fetchone()
    if not location["bin_enabled"]:
        return {}
    allocations = []
    for row in db.execute("""SELECT bin, quantity FROM allocated_stock
                             WHERE company = ? AND item = ? AND warehouse = ? AND tracking = 0 AND quantity <> '0'
                             ORDER BY (bin IS ?) DESC, bin""", (company, item, warehouse, location["default_bin"])):
        quantity = min(int(row["quantity"]), remaining)
        allocations.append({"BinAbsEntry": row["bin"], "Quantity": _as_number(quantity)})
        remaining -= quantity
        if not remaining:
            return {DOCUMENT_BINS: allocations}
    raise _invalid(f"Insufficient stock for item {item!r} in warehouse {warehouse!r}.")


def _insert_movement_line(db, table, company, entry, line_num, component, conversion, transaction=None):
    snapshot = conversion.columns() if conversion else (None,) * 5
    db.execute(
        f"""INSERT INTO {table}_lines
            (company, entry, line_num, item_code, warehouse_code, quantity, base_entry, base_line,
             inventory_quantity, uom_entry, uom_code, use_base_units, units_of_measurement)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (company, entry, line_num, *component, *snapshot),
    )
    if transaction is not None:
        db.execute("""UPDATE inventory_gen_entries_lines SET transaction_type = ?
                      WHERE company = ? AND entry = ? AND line_num = ?""", (transaction, company, entry, line_num))


def _create_transfer(store, db, company, data):
    from .finance_setup import check_period

    lines = _lines(data, "StockTransferLines", ("FromWarehouse", "ToWarehouse"))
    source = _required_text(data, "FromWarehouse")
    destination = _required_text(data, "ToWarehouse")
    store._require_master(db, company, "Warehouses", source)
    store._require_master(db, company, "Warehouses", destination)
    update_date, update_time = _modification_time()
    doc_date = _date(data, update_date)
    check_period(db, company, "StockTransfers", doc_date)
    entry = store._next_entry(db, company, "stock_transfers")
    db.execute(
        """INSERT INTO stock_transfers
           (company, entry, doc_date, from_warehouse, to_warehouse, update_date, update_time)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (company, entry, doc_date, source, destination, update_date, update_time),
    )
    for line_num, line in enumerate(lines):
        _fields(line, ("ItemCode", "Quantity"), ("FromWarehouseCode", "WarehouseCode", *LINE_UOM_FIELDS, *TRANSFER_FIELDS))
        if line.get("FromWarehouseCode", source) != source:
            raise _invalid("FromWarehouseCode must match FromWarehouse.")
        if line.get("WarehouseCode", destination) != destination:
            raise _invalid("WarehouseCode must match ToWarehouse.")
        item = _required_text(line, "ItemCode")
        quantity = _quantity(line["Quantity"])
        store._require_master(db, company, "Items", item)
        conversion = resolve_line(db, company, item, line, quantity)
        inventory_quantity = conversion.inventory_quantity if conversion else quantity
        posting = Posting("StockTransfers", entry, line_num, doc_date)
        apply_allocations(store, db, company, posting, item, inventory_quantity, line, source=source, destination=destination)
        snapshot = conversion.columns() if conversion else (None,) * 5
        db.execute(
            """INSERT INTO stock_transfers_lines
               (company, entry, line_num, item_code, quantity, inventory_quantity,
                uom_entry, uom_code, use_base_units, units_of_measurement)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (company, entry, line_num, item, quantity, *snapshot),
        )
    return entry


def represent_movement(db, company, entity, table, row):
    entry = row["entry"]
    transfer = entity == "StockTransfers"
    result = {
        "DocEntry": entry,
        "DocNum": entry,
        "DocDate": row["doc_date"],
        "DocumentStatus": "bost_Close" if transfer else "bost_Open",
        "UpdateDate": row["update_date"],
        "UpdateTime": row["update_time"],
    }
    if entity == "InventoryGenExits" and row["backflush_receipt"] is not None:
        result["Comments"] = f"Automatic backflush for production receipt {row['backflush_receipt']}."
    if entity == "InventoryGenEntries" and row["backflush_issue"] is not None:
        result["Comments"] = f"Automatic backflush for disassembly issue {row['backflush_issue']}."
    rows = db.execute(
        f"SELECT * FROM {table}_lines WHERE company = ? AND entry = ? ORDER BY line_num",
        (company, entry),
    )
    if transfer:
        source = row["from_warehouse"]
        destination = row["to_warehouse"]
        result.update(FromWarehouse=source, ToWarehouse=destination)
        result["StockTransferLines"] = [
            {
                "LineNum": line["line_num"],
                "ItemCode": line["item_code"],
                "FromWarehouseCode": source,
                "WarehouseCode": destination,
                "Quantity": _as_number(line["quantity"]),
                **represented_line(line),
                **represented_allocations(db, company, entity, entry, line["line_num"]),
            }
            for line in rows
        ]
    else:
        result["DocumentLines"] = []
        for line in rows:
            document_line = {
                "LineNum": line["line_num"],
                "ItemCode": line["item_code"],
                "WarehouseCode": line["warehouse_code"],
                "Quantity": _as_number(line["quantity"]),
                **represented_line(line),
                **represented_allocations(db, company, entity, entry, line["line_num"]),
                **represented_price(db, company, entity, entry, line["line_num"]),
            }
            if line["base_entry"] is not None:
                document_line.update(BaseType=202, BaseEntry=line["base_entry"], BaseLine=line["base_line"])
            if entity == "InventoryGenEntries" and line["transaction_type"] is not None:
                document_line["TransactionType"] = line["transaction_type"]
            result["DocumentLines"].append(document_line)
    return result
