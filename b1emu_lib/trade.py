"""Quantity-based sales and purchasing documents with line-level source links."""

from .allocations import DOCUMENT_FIELDS, apply_allocations, represented_allocations
from .cost_recalculation import SALES_TABLES, reverse_recalculated_cogs, represented_profit
from .gross_profit import FIELDS as PROFIT_FIELDS, ITEM_COST, capture_basis, line_basis, represented_basis
from .finance import TERMS_FIELDS, cancel_credit, create_service_invoice, document_terms, finish_document, record_line, represented_document
from .finance_setup import check_period, converted
from .landed_costs import guard_receipt_cancellation
from .purchase_adjustments import post_price_adjustment
from .sales_reversals import (
    REQUEST, REVERSALS, extended_base, post_sales_amount, reserve_source, reserved_by_requests, return_valuation,
)
from .state import (
    _MAX_ENTRY,
    _as_number,
    _date,
    _fields,
    _invalid,
    _modification_time,
    _quantity,
    _required_text,
)
from .uom import LINE_COLUMNS, LINE_UOM_FIELDS, copy_conversion, represented_line, resolve_line
from .valuation import OBJECT_TYPES, PRICE_FIELDS, Posting, _add_journal, get_price, line_price, receipt_value


TABLES = {
    "Orders": "sales_orders",
    "DeliveryNotes": "delivery_notes",
    "Invoices": "sales_invoices",
    REQUEST: "sales_return_requests",
    "Returns": "sales_returns",
    "CreditNotes": "sales_credit_notes",
    "PurchaseOrders": "purchase_orders",
    "PurchaseDeliveryNotes": "purchase_delivery_notes",
    "PurchaseReturns": "purchase_returns",
    "PurchaseInvoices": "purchase_invoices",
    "PurchaseCreditNotes": "purchase_credit_notes",
}
_SALES = {"Orders", "DeliveryNotes", "Invoices", REQUEST, *REVERSALS}
_CREDITS = {"PurchaseCreditNotes", "CreditNotes"}
_OPEN_LINES = {"Orders", "DeliveryNotes", "PurchaseOrders", REQUEST}
_BASES = {
    "DeliveryNotes": (17, "Orders"),
    "Invoices": (15, "DeliveryNotes"),
    "Returns": (15, "DeliveryNotes"),
    "CreditNotes": (13, "Invoices"),
    "PurchaseDeliveryNotes": (22, "PurchaseOrders"),
    "PurchaseReturns": (20, "PurchaseDeliveryNotes"),
    "PurchaseInvoices": (20, "PurchaseDeliveryNotes"),
    "PurchaseCreditNotes": (18, "PurchaseInvoices"),
}
_ORDER_BASES = {
    "Invoices": (17, "Orders"),
    "PurchaseInvoices": (22, "PurchaseOrders"),
}
_ALTERNATE_BASES = {
    **{entity: (*base, "base_order_entry") for entity, base in _ORDER_BASES.items()},
    "CreditNotes": (16, "Returns", "base_return_entry"),
}
_EXTENDED_BASES = {
    REQUEST: {15: "DeliveryNotes", 13: "Invoices"},
    "Returns": {234000031: REQUEST},
    "CreditNotes": {234000031: REQUEST},
    "DeliveryNotes": {16: "Returns"},
}
_BASE_REQUIRED = {"PurchaseReturns", "PurchaseCreditNotes"}
_BASE_FIELDS = ("BaseType", "BaseEntry", "BaseLine")
_QUANTITY_COLUMNS = {
    **LINE_COLUMNS, "inventory_quantity": "INTEGER CHECK (inventory_quantity >= 0)",
    "remaining_inventory_quantity": "INTEGER CHECK (remaining_inventory_quantity >= 0)",
}


def _create_tables(db, entity, table):
    db.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
        company TEXT NOT NULL, entry INTEGER NOT NULL, card_code TEXT NOT NULL, doc_date TEXT NOT NULL,
        update_date TEXT, update_time TEXT, comments TEXT,
        cancelled INTEGER NOT NULL DEFAULT 0 CHECK (cancelled IN (0, 1)),
        manually_closed INTEGER NOT NULL DEFAULT 0 CHECK (manually_closed IN (0, 1)),
        reversed_entry INTEGER,
        PRIMARY KEY (company, entry),
        FOREIGN KEY (company, card_code) REFERENCES business_partners (company, code)
    )""")
    base_fk = ""
    if entity in _BASES:
        base_table = TABLES[_BASES[entity][1]]
        base_fk = (", FOREIGN KEY (company, base_entry, base_line) "
                   f"REFERENCES {base_table}_lines (company, entry, line_num)")
    extra_columns = ""
    base_check = "CHECK ((base_entry IS NULL) = (base_line IS NULL))"
    if entity in _ALTERNATE_BASES:
        _, alternate, column = _ALTERNATE_BASES[entity]
        extra_columns += f"{column} INTEGER,"
        base_check = f"""CHECK (base_entry IS NULL OR {column} IS NULL),
                          CHECK ((base_entry IS NULL AND {column} IS NULL) = (base_line IS NULL))"""
        base_fk += (f", FOREIGN KEY (company, {column}, base_line) "
                    f"REFERENCES {TABLES[alternate]}_lines (company, entry, line_num)")
    if entity in _CREDITS or entity == REQUEST:
        extra_columns += ("without_inventory_movement INTEGER NOT NULL DEFAULT 0 "
                          "CHECK (without_inventory_movement IN (0, 1)),")
    if entity in REVERSALS:
        extra_columns += "return_cost INTEGER CHECK (return_cost >= 0),"
    if entity == REQUEST:
        extra_columns += "return_action INTEGER, return_reason INTEGER,"
    db.execute(f"""CREATE TABLE IF NOT EXISTS {table}_lines (
        company TEXT NOT NULL, entry INTEGER NOT NULL, line_num INTEGER NOT NULL,
        item_code TEXT NOT NULL, warehouse_code TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity > 0),
        remaining INTEGER CHECK (remaining BETWEEN 0 AND quantity),
        base_entry INTEGER, base_line INTEGER,
        {extra_columns}
        {base_check},
        PRIMARY KEY (company, entry, line_num),
        FOREIGN KEY (company, entry) REFERENCES {table} (company, entry),
        FOREIGN KEY (company, item_code) REFERENCES items (company, code),
        FOREIGN KEY (company, warehouse_code) REFERENCES warehouses (company, code)
        {base_fk}
    )""")


def _create_base_index(db, entity, table):
    if entity in {"PurchaseReturns", "PurchaseInvoices", "PurchaseCreditNotes", *REVERSALS}:
        db.execute(f"""CREATE INDEX IF NOT EXISTS {table}_lines_base
                       ON {table}_lines (company, base_entry, base_line)""")


def _rename_legacy_invoice_lines(db):
    legacy = {}
    # Rename the referencing credit table before its invoice table. Its foreign key
    # follows the renamed invoice table until both copies have been migrated.
    entities = ("PurchaseCreditNotes", "PurchaseInvoices", "Invoices")
    columns = {
        entity: {row["name"] for row in db.execute(f"PRAGMA table_info({TABLES[entity]}_lines)")}
        for entity in entities
    }
    rebuild_ap_invoice = columns["PurchaseInvoices"] and "base_order_entry" not in columns["PurchaseInvoices"]
    for entity in entities:
        extra = "without_inventory_movement" if entity == "PurchaseCreditNotes" else "base_order_entry"
        if not columns[entity]:
            continue
        if extra in columns[entity] and not (entity == "PurchaseCreditNotes" and rebuild_ap_invoice):
            continue
        table = TABLES[entity]
        db.execute(f"ALTER TABLE {table}_lines RENAME TO legacy_{table}_lines")
        fallback = "1" if entity == "PurchaseCreditNotes" else "NULL"
        legacy[table] = (extra, extra if extra in columns[entity] else fallback)
    return legacy


def migrate_trade(db):
    """Normalize older single-line tables without changing document keys or stock."""
    legacy = {}
    for table in reversed(TABLES.values()):
        columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
        if "item_code" in columns:
            db.execute(f"ALTER TABLE {table} RENAME TO legacy_{table}")
            legacy[table] = columns
        elif columns:
            # Sales headers from before multi-line purchasing already have line tables.
            for column, definition in (
                ("comments", "TEXT"), ("cancelled", "INTEGER NOT NULL DEFAULT 0"),
                ("manually_closed", "INTEGER NOT NULL DEFAULT 0"), ("reversed_entry", "INTEGER"),
            ):
                if column not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    legacy_lines = _rename_legacy_invoice_lines(db)
    optional = {"update_date": "NULL", "update_time": "NULL", "comments": "NULL",
                "cancelled": "0", "manually_closed": "0", "reversed_entry": "NULL"}
    line_columns = "company, entry, line_num, item_code, warehouse_code, quantity, remaining, base_entry, base_line"
    for entity, table in TABLES.items():
        _create_tables(db, entity, table)
        if table in legacy_lines:
            extra, source = legacy_lines[table]
            db.execute(f"""INSERT INTO {table}_lines ({line_columns}, {extra})
                           SELECT {line_columns}, {source} FROM legacy_{table}_lines""")
        if table not in legacy:
            continue
        columns = legacy[table]
        values = ", ".join(name if name in columns else fallback for name, fallback in optional.items())
        db.execute(f"""INSERT INTO {table} (company, entry, card_code, doc_date, {', '.join(optional)})
                       SELECT company, entry, card_code, doc_date, {values} FROM legacy_{table}""")
        remaining = "remaining" if "remaining" in columns else "NULL"
        base_entry = "base_entry" if "base_entry" in columns else "NULL"
        credit_column = ", without_inventory_movement" if entity == "PurchaseCreditNotes" else ""
        credit_value = ", 1" if entity == "PurchaseCreditNotes" else ""
        db.execute(f"""INSERT INTO {table}_lines ({line_columns}{credit_column})
                       SELECT company, entry, 0, item_code, warehouse_code, quantity, {remaining}, {base_entry},
                              CASE WHEN {base_entry} IS NOT NULL THEN 0 END{credit_value}
                       FROM legacy_{table}""")

    for table in legacy_lines:
        db.execute(f"DROP TABLE legacy_{table}_lines")
    for table in legacy:
        db.execute(f"DROP TABLE legacy_{table}")
    for entity, table in TABLES.items():
        _create_base_index(db, entity, table)
        columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table}_lines)")}
        for column, definition in _QUANTITY_COLUMNS.items():
            if column not in columns:
                db.execute(f"ALTER TABLE {table}_lines ADD COLUMN {column} {definition}")


def _document_lines(db, table, company, entry):
    return db.execute(f"SELECT * FROM {table}_lines WHERE company = ? AND entry = ? ORDER BY line_num",
                      (company, entry)).fetchall()


def _copied_quantities(db, entity, company, entry, line, column="base_entry"):
    table = TABLES[entity]
    return db.execute(f"""SELECT COALESCE(SUM(l.quantity), 0), COALESCE(SUM(COALESCE(l.inventory_quantity, l.quantity)), 0)
                          FROM {table}_lines l JOIN {table} h USING (company, entry)
                          WHERE l.company = ? AND l.{column} = ? AND l.base_line = ? AND NOT h.cancelled""",
                      (company, entry, line)).fetchone()


def _extended_quantities(db, company, entity, line, target):
    table = TABLES[target]
    return db.execute(f"""SELECT COALESCE(SUM(l.quantity), 0), COALESCE(SUM(COALESCE(l.inventory_quantity, l.quantity)), 0)
                          FROM sales_extended_bases b JOIN {table}_lines l
                            ON l.company = b.company AND l.entry = b.document AND l.line_num = b.line_number
                          JOIN {table} h ON h.company = l.company AND h.entry = l.entry
                          WHERE b.company = ? AND b.entity = ? AND b.base_entity = ? AND b.base_document = ?
                          AND b.base_line = ? AND NOT h.cancelled""",
                      (company, target, entity, line["entry"], line["line_num"])).fetchone()


def _inventory_quantity(line):
    converted = line["inventory_quantity"]
    return line["quantity"] if converted is None else converted


def _remaining(db, company, entity, line):
    if entity in _OPEN_LINES:
        converted = line["remaining_inventory_quantity"]
        remaining = line["remaining"]
        inventory = remaining if converted is None else converted
        if entity == "DeliveryNotes":
            reserved, reserved_inventory = reserved_by_requests(db, company, entity, line)
            return remaining - reserved, inventory - reserved_inventory
        return remaining, inventory
    successors = ("PurchaseCreditNotes",)
    column = "base_entry"
    if entity == "PurchaseDeliveryNotes":
        successors = ("PurchaseInvoices", "PurchaseReturns")
    elif entity in ("Invoices", "Returns"):
        successors = ("CreditNotes",)
        column = "base_return_entry" if entity == "Returns" else "base_entry"
    remaining, inventory = line["quantity"], _inventory_quantity(line)
    for successor in successors:
        copied, copied_inventory = _copied_quantities(db, successor, company, line["entry"], line["line_num"], column)
        remaining -= copied
        inventory -= copied_inventory
    if entity == "Returns":
        used, used_inventory = _extended_quantities(db, company, entity, line, "DeliveryNotes")
        remaining -= used
        inventory -= used_inventory
    elif entity == "Invoices":
        used, used_inventory = reserved_by_requests(db, company, entity, line)
        remaining -= used
        inventory -= used_inventory
    return remaining, inventory


def _base_line(db, company, entity, card_code, line):
    choices = dict(_EXTENDED_BASES.get(entity, {}))
    if entity in _BASES:
        base_type, base_entity = _BASES[entity]
        choices[base_type] = base_entity
    alternate = _ALTERNATE_BASES.get(entity)
    if alternate is not None:
        choices[alternate[0]] = alternate[1]
    if type(line["BaseType"]) is not int or line["BaseType"] not in choices:
        allowed = " or ".join(str(key) for key in sorted(choices))
        raise _invalid(f"BaseType must be {allowed} for {entity}.")
    base_entity = choices[line["BaseType"]]
    entry, number = line["BaseEntry"], line["BaseLine"]
    if type(entry) is not int or not 0 < entry <= _MAX_ENTRY:
        raise _invalid("BaseEntry must be a positive 32-bit document key.")
    if type(number) is not int or not 0 <= number <= _MAX_ENTRY:
        raise _invalid("BaseLine must be a zero-based document line number.")
    table = TABLES[base_entity]
    base = db.execute(f"""SELECT line.*, header.card_code, header.cancelled, header.manually_closed FROM {table}_lines line
                         JOIN {table} header USING (company, entry)
                         WHERE line.company = ? AND line.entry = ? AND line.line_num = ?""",
                      (company, entry, number)).fetchone()
    if base is None or base["cancelled"]:
        raise _invalid("BaseEntry and BaseLine must identify an uncancelled base line in this company.")
    if base["card_code"] != card_code:
        raise _invalid("CardCode must match the base document.")
    if base_entity == REQUEST and base["manually_closed"]:
        raise _invalid("Reopen the return request before copying its remaining quantity.")
    remaining, remaining_inventory = _remaining(db, company, base_entity, base)
    quantity = _quantity(line["Quantity"]) if "Quantity" in line else remaining
    if not 0 < quantity <= remaining:
        raise _invalid("Quantity exceeds the remaining quantity on the base line.")
    conversion = copy_conversion(base, line, quantity, remaining, remaining_inventory)
    return base_entity, base, quantity, conversion


def _stock_direction(entity, base_entity, without_inventory_movement):
    if (entity in ("DeliveryNotes", "PurchaseReturns")
            or (entity == "Invoices" and base_entity != "DeliveryNotes")
            or (entity == "PurchaseCreditNotes" and not without_inventory_movement)):
        return -1
    if entity == "PurchaseDeliveryNotes" or (entity == "PurchaseInvoices" and base_entity != "PurchaseDeliveryNotes"):
        return 1
    if entity in REVERSALS and not without_inventory_movement:
        return 1
    return 0


def _insert_line(db, table, company, entry, number, item, warehouse, quantity, remaining, base_entry, base_line,
                 **extra):
    columns = ["company", "entry", "line_num", "item_code", "warehouse_code",
               "quantity", "remaining", "base_entry", "base_line", *extra]
    placeholders = ", ".join("?" for _ in columns)
    db.execute(f"""INSERT INTO {table}_lines
                   ({', '.join(columns)}) VALUES ({placeholders})""",
               (company, entry, number, item, warehouse, quantity, remaining, base_entry, base_line, *extra.values()))


def _request_origin(db, company, request):
    link = extended_base(db, company, REQUEST, request["entry"], request["line_num"])
    if link is None:
        return None, None
    entity = link["base_entity"]
    row = db.execute(f"""SELECT * FROM {TABLES[entity]}_lines WHERE company = ? AND entry = ? AND line_num = ?""",
                     (company, link["base_document"], link["base_line"])).fetchone()
    return entity, row


def create_trade(store, db, company, entity, payload):
    _fields(payload, ("CardCode", "DocumentLines"), ("DocDate", "DocType", *TERMS_FIELDS))
    lines = payload["DocumentLines"]
    if not isinstance(lines, list) or not lines:
        raise _invalid("DocumentLines must contain at least one line.")
    card_code = _required_text(payload, "CardCode")
    partner = store._require_master(db, company, "BusinessPartners", card_code)
    card_type = "cCustomer" if entity in _SALES else "cSupplier"
    if partner["card_type"] != card_type:
        raise _invalid(f"CardCode must identify a {card_type} business partner.")

    table = TABLES[entity]
    entry = store._next_entry(db, company, table)
    date, time = _modification_time()
    doc_date = _date(payload, date)
    terms = document_terms(db, company, entity, payload, doc_date)
    totals = [0, 0, 0, 0]
    db.execute(f"""INSERT INTO {table} (company, entry, card_code, doc_date, update_date, update_time)
                   VALUES (?, ?, ?, ?, ?, ?)""", (company, entry, card_code, doc_date, date, time))
    doc_type = payload.get("DocType", "dDocument_Items")
    if doc_type == "dDocument_Service":
        create_service_invoice(store, db, company, entity, entry, doc_date, terms, lines)
        return entry
    if doc_type != "dDocument_Items":
        raise _invalid("DocType must be dDocument_Items or dDocument_Service.")

    for number, line in enumerate(lines):
        if not isinstance(line, dict):
            raise _invalid("Expected a JSON object.")
        linked = entity in _BASE_REQUIRED or ((entity in _BASES or entity == REQUEST)
                                              and any(field in line for field in _BASE_FIELDS))
        base_entry = base_line = None
        base_entity = None
        extra = {}
        profit_fields = PROFIT_FIELDS if entity in _SALES else ()
        credit_fields = ("WithoutInventoryMovement",) if entity in _CREDITS or entity == REQUEST else ()
        request_fields = ("ReturnAction", "ReturnReason") if entity == REQUEST else ()
        reversal_fields = ("ReturnCost",) if entity in REVERSALS else ()
        without = line.get("WithoutInventoryMovement", "tNO")
        if credit_fields and without not in ("tYES", "tNO"):
            raise _invalid("WithoutInventoryMovement must be tYES or tNO.")
        without_inventory_movement = bool(credit_fields) and without == "tYES"
        origin_entity = origin = None
        if linked:
            optional = ("Quantity", *PRICE_FIELDS, *LINE_UOM_FIELDS, *DOCUMENT_FIELDS, *profit_fields,
                        *credit_fields, *request_fields, "VatGroup")
            if entity in REVERSALS or (entity == "DeliveryNotes" and line.get("BaseType") == 16):
                optional += ("WarehouseCode",)
            _fields(line, _BASE_FIELDS, optional)
            base_entity, base, quantity, conversion = _base_line(db, company, entity, card_code, line)
            item, warehouse = base["item_code"], base["warehouse_code"]
            origin_entity, origin = base_entity, base
            if base_entity == REQUEST:
                origin_entity, origin = _request_origin(db, company, base)
                requested_without_stock = bool(base["without_inventory_movement"])
                if entity == "Returns" and (requested_without_stock or origin_entity == "Invoices"):
                    raise _invalid("This return request must be copied to an A/R credit note.")
                if entity == "CreditNotes" and origin_entity == "DeliveryNotes" and not requested_without_stock:
                    raise _invalid("Copy a stock-moving delivery return request to an A/R return.")
                if "WithoutInventoryMovement" in line and without_inventory_movement != requested_without_stock:
                    raise _invalid("WithoutInventoryMovement must match the return request.")
                without_inventory_movement = requested_without_stock
            if base_entity == "Returns" and entity == "CreditNotes":
                if line.get("WithoutInventoryMovement") == "tNO":
                    raise _invalid("A credit based on an A/R return cannot move inventory again.")
                without_inventory_movement = True
            if "WarehouseCode" in line:
                if without_inventory_movement:
                    raise _invalid("A warehouse override requires a stock-moving return or credit.")
                warehouse = _required_text(line, "WarehouseCode")
                store._require_master(db, company, "Warehouses", warehouse)
            base_entry, base_line = base["entry"], base["line_num"]
            base_table = TABLES[base_entity]
            if base_entity in _OPEN_LINES and entity != REQUEST:
                inventory = conversion.inventory_quantity if conversion else quantity
                db.execute(f"""UPDATE {base_table}_lines SET remaining = remaining - ?,
                               remaining_inventory_quantity = remaining_inventory_quantity - ?
                               WHERE company = ? AND entry = ? AND line_num = ?""",
                           (quantity, inventory, company, base_entry, base_line))
            if entity != "PurchaseCreditNotes":
                db.execute(f"UPDATE {base_table} SET update_date = ?, update_time = ? WHERE company = ? AND entry = ?",
                           (date, time, company, base_entry))
            if entity in _ALTERNATE_BASES and base_entity == _ALTERNATE_BASES[entity][1]:
                extra[_ALTERNATE_BASES[entity][2]] = base_entry
                base_entry = None
            if line["BaseType"] in _EXTENDED_BASES.get(entity, {}):
                db.execute("INSERT INTO sales_extended_bases VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (company, entity, entry, number, base_entity, base["entry"], base["line_num"]))
                base_entry = base_line = None
        else:
            _fields(line, ("ItemCode", "WarehouseCode", "Quantity"),
                    (*PRICE_FIELDS, *LINE_UOM_FIELDS, *DOCUMENT_FIELDS, *profit_fields, *credit_fields,
                     *reversal_fields, *request_fields, "VatGroup"))
            item, warehouse = _required_text(line, "ItemCode"), _required_text(line, "WarehouseCode")
            store._require_master(db, company, "Items", item)
            store._require_master(db, company, "Warehouses", warehouse)
            quantity = _quantity(line["Quantity"])
            default_unit = "sales_entry" if entity in _SALES else "purchasing_entry"
            conversion = resolve_line(db, company, item, line, quantity, default_unit=default_unit)
        inventory = conversion.inventory_quantity if conversion else quantity
        direction = _stock_direction(entity, base_entity, without_inventory_movement)
        inherited = get_price(db, company, base_entity, base["entry"], base["line_num"]) if linked else None
        price = line_price(db, company, entity, entry, number, line, inherited)
        local_price = converted(price, terms[3]) if price is not None else None
        source = None
        settlement = None
        if direction < 0 and entity in {"PurchaseReturns", "PurchaseCreditNotes"}:
            source = (base_entity, base["entry"], base["line_num"])
            if base_entity == "PurchaseInvoices" and base["base_entry"] is not None:
                source = ("PurchaseDeliveryNotes", base["base_entry"], base["base_line"])
            if local_price is not None:
                settlement = -receipt_value(local_price, quantity)
        if entity == "DeliveryNotes" and base_entity == "Returns":
            source = (base_entity, base["entry"], base["line_num"])
        posting = Posting(entity, entry, number, doc_date, receipt_source=source, settlement_value=settlement)
        accounting_base = (base_entity, base["entry"], base["line_num"]) if linked else None
        for index, value in enumerate(record_line(db, company, posting, line, price, quantity, terms, base=accounting_base)):
            totals[index] += value
        pieces = ()
        if entity != REQUEST and origin_entity is not None and (
            origin_entity == "DeliveryNotes" or entity == "CreditNotes" or source and source[0] == "Returns"
        ):
            pieces = reserve_source(store, db, company, posting, item, line, origin_entity, origin, inventory, direction)
        if source and source[0] == "Returns" and any(piece.sequence for piece in pieces):
            posting = Posting(entity, entry, number, doc_date, receipt_source=source,
                              settlement_value=-sum(piece.share(piece.value) for piece in pieces),
                              preferred_layers=tuple((piece.layer, piece.quantity) for piece in pieces if piece.layer))
        inbound_value, receipt_layers = None, ()
        if credit_fields:
            extra["without_inventory_movement"] = without_inventory_movement
        if entity == REQUEST:
            for field, column in (("ReturnAction", "return_action"), ("ReturnReason", "return_reason")):
                if field in line:
                    value = line[field]
                    if type(value) is not int or not -1 <= value <= _MAX_ENTRY:
                        raise _invalid(f"{field} must be a setup identifier or -1.")
                    extra[column] = value
        if entity in REVERSALS:
            if "ReturnCost" in line:
                if not direction:
                    raise _invalid("ReturnCost requires a stock-moving return or credit.")
                extra["return_cost"] = _quantity(line["ReturnCost"], allow_zero=True)
            if direction:
                inbound_value, receipt_layers = return_valuation(store, db, company, item, warehouse, line, inventory, pieces)
        elif direction > 0:
            inbound_value = receipt_value(local_price, quantity)
        price_adjustment = ((entity == "PurchaseCreditNotes" and without_inventory_movement) or
                            (entity == "PurchaseInvoices" and base_entity == "PurchaseDeliveryNotes"))
        if not price_adjustment or not post_price_adjustment(
            store, db, company, posting, base_entity, base, line, quantity, inventory, local_price,
        ):
            apply_allocations(store, db, company, posting, item, inventory, line,
                              source=warehouse if direction < 0 else None, destination=warehouse if direction > 0 else None,
                              inbound_value=inbound_value, receipt_layers=receipt_layers)
        remaining = quantity if entity in _OPEN_LINES else None
        if conversion is not None:
            extra.update(zip(LINE_COLUMNS, conversion.columns()))
            if remaining is not None:
                extra["remaining_inventory_quantity"] = inventory
        _insert_line(db, table, company, entry, number, item, warehouse, quantity, remaining, base_entry, base_line,
                     **extra)
        if entity in _SALES:
            capture_basis(db, company, posting, item, warehouse, line, quantity, inventory,
                          (base_entity, base) if linked else None)
    if any(totals) or any(field in payload for field in TERMS_FIELDS) or any(line.get("VatGroup") for line in lines):
        finish_document(store, db, company, Posting(entity, entry, 0, doc_date), terms, totals)
    return entry


def close_order(db, company, row, action):
    lines = _document_lines(db, "purchase_orders", company, row["entry"])
    if not any(line["remaining"] for line in lines):
        raise _invalid("Only an open purchase order can be closed or cancelled.")
    cancelled = action == "Cancel"
    if cancelled and any(line["remaining"] != line["quantity"] for line in lines):
        raise _invalid("A purchase order with received or directly invoiced quantities cannot be cancelled.")
    date, time = _modification_time()
    db.execute("""UPDATE purchase_orders SET manually_closed = ?, cancelled = ?, update_date = ?, update_time = ?
                  WHERE company = ? AND entry = ?""", (not cancelled, cancelled, date, time, company, row["entry"]))
    db.execute("""UPDATE purchase_orders_lines SET remaining = 0,
                  remaining_inventory_quantity = CASE WHEN remaining_inventory_quantity IS NOT NULL THEN 0 END
                  WHERE company = ? AND entry = ?""", (company, row["entry"]))


def cancel_receipt(store, db, company, header):
    original = header["entry"]
    if header["cancelled"]:
        raise _invalid("Only an uncancelled purchase receipt can be cancelled.")
    guard_receipt_cancellation(db, company, original)
    for table in ("purchase_returns_lines", "purchase_invoices_lines"):
        if db.execute(f"SELECT 1 FROM {table} WHERE company = ? AND base_entry = ? LIMIT 1", (company, original)).fetchone():
            raise _invalid("A purchase receipt with vendor returns or linked invoices cannot be cancelled.")
    table = "purchase_delivery_notes"
    date, time = _modification_time()
    check_period(db, company, "PurchaseDeliveryNotes", date)
    entry = store._next_entry(db, company, table)
    db.execute("""INSERT INTO purchase_delivery_notes
                  (company, entry, card_code, doc_date, update_date, update_time, cancelled, reversed_entry)
                  VALUES (?, ?, ?, ?, ?, ?, 1, ?)""", (company, entry, header["card_code"], date, date, time, original))
    for line in _document_lines(db, table, company, original):
        item, warehouse, quantity = line["item_code"], line["warehouse_code"], line["quantity"]
        inventory = _inventory_quantity(line)
        allocations = represented_allocations(db, company, "PurchaseDeliveryNotes", original, line["line_num"])
        posting = Posting("PurchaseDeliveryNotes", entry, line["line_num"], date, original_receipt=original)
        apply_allocations(store, db, company, posting, item, inventory, allocations, source=warehouse)
        price = get_price(db, company, posting.entity, original, posting.line)
        line_price(db, company, posting.entity, entry, posting.line, {}, price)
        order, order_line = line["base_entry"], line["base_line"]
        conversion = {column: line[column] for column in LINE_COLUMNS}
        _insert_line(db, table, company, entry, line["line_num"], item, warehouse, quantity, None, order, order_line,
                     **conversion)
        result = db.execute("""UPDATE purchase_orders SET update_date = ?, update_time = ?
                               WHERE company = ? AND entry = ? AND manually_closed = 0 AND cancelled = 0""",
                            (date, time, company, order))
        if result.rowcount:
            db.execute("""UPDATE purchase_orders_lines SET remaining = remaining + ?,
                          remaining_inventory_quantity = remaining_inventory_quantity + ?
                          WHERE company = ? AND entry = ? AND line_num = ?""",
                       (quantity, inventory, company, order, order_line))
    db.execute("""UPDATE purchase_delivery_notes SET cancelled = 1, update_date = ?, update_time = ?
                  WHERE company = ? AND entry = ?""", (date, time, company, original))


def request_action(db, company, header, action):
    if header["cancelled"]:
        raise _invalid("The return request was cancelled.")
    entry = header["entry"]
    lines = _document_lines(db, TABLES[REQUEST], company, entry)
    if action == "Cancel" and any(line["quantity"] != line["remaining"] for line in lines):
        raise _invalid("Cancel the linked returns or credit notes before cancelling the request.")
    if action in ("Close", "Reopen"):
        if not any(line["remaining"] for line in lines) or bool(header["manually_closed"]) != (action == "Reopen"):
            raise _invalid("The return request is not in a status that permits this action.")
    date, time = _modification_time()
    # Reopening can compete with newer requests or documents for the released quantity.
    required = {}
    for line in lines:
        origin_entity, origin = _request_origin(db, company, line)
        if origin_entity is None:
            continue
        key = (origin_entity, origin["entry"], origin["line_num"])
        already, already_inventory = required.get(key, (0, 0))
        balance = line["remaining"]
        inventory = line["remaining_inventory_quantity"]
        demand = already + balance, already_inventory + (balance if inventory is None else inventory)
        required[key] = demand
        if action == "Reopen":
            available = _remaining(db, company, origin_entity, origin)
            if demand[0] > available[0] or demand[1] > available[1]:
                raise _invalid("The original document no longer has enough quantity to reopen this return request.")
        db.execute(f"UPDATE {TABLES[origin_entity]} SET update_date = ?, update_time = ? WHERE company = ? AND entry = ?",
                   (date, time, company, origin["entry"]))
    db.execute("""UPDATE sales_return_requests SET manually_closed = ?, cancelled = ?, update_date = ?, update_time = ?
                  WHERE company = ? AND entry = ?""", (action == "Close", action == "Cancel", date, time, company, entry))


def _line_base(db, company, entity, line):
    link = extended_base(db, company, entity, line["entry"], line["line_num"])
    if link is not None:
        return tuple(link)
    alternate = _ALTERNATE_BASES.get(entity)
    if alternate and line[alternate[2]] is not None:
        return alternate[1], line[alternate[2]], line["base_line"]
    if line["base_entry"] is not None:
        return _BASES[entity][1], line["base_entry"], line["base_line"]
    return None


def _reopen_line(db, company, source, quantity, inventory, date, time):
    if source is None:
        return
    base_entity, base_entry, base_line = source
    table = TABLES[base_entity]
    db.execute(f"UPDATE {table} SET update_date = ?, update_time = ? WHERE company = ? AND entry = ?",
               (date, time, company, base_entry))
    if base_entity in _OPEN_LINES:
        db.execute(f"""UPDATE {table}_lines SET remaining = remaining + ?,
                       remaining_inventory_quantity = CASE WHEN remaining_inventory_quantity IS NULL
                          THEN NULL ELSE remaining_inventory_quantity + ? END
                       WHERE company = ? AND entry = ? AND line_num = ?""",
                   (quantity, inventory, company, base_entry, base_line))


def cancel_sales_reversal(store, db, company, entity, header):
    original = header["entry"]
    if header["cancelled"]:
        raise _invalid("Only an uncancelled return or credit note can be cancelled.")
    table = TABLES[entity]
    lines = _document_lines(db, table, company, original)
    if entity == "Returns" and any(any(_copied_quantities(db, "CreditNotes", company, original, line["line_num"],
                                                         "base_return_entry"))
                                   or any(_extended_quantities(db, company, entity, line, "DeliveryNotes"))
                                   for line in lines):
        raise _invalid("The return has an active credit note or replacement delivery.")
    date, time = _modification_time()
    entry = store._next_entry(db, company, table)
    check_period(db, company, entity, date)
    db.execute(f"""INSERT INTO {table} (company, entry, card_code, doc_date, update_date, update_time, cancelled, reversed_entry)
                   VALUES (?, ?, ?, ?, ?, ?, 1, ?)""", (company, entry, header["card_code"], date, date, time, original))
    financial_only = entity == "CreditNotes" and all(line["without_inventory_movement"] for line in lines)
    reversed_finance = entity == "CreditNotes" and cancel_credit(store, db, company, original, entry, date,
                                                                  reversing_all=financial_only)
    if financial_only:
        accounts = db.execute("""SELECT l.account, l.balance FROM journal_entries j JOIN journal_lines l USING (company, entry)
                                 WHERE j.company = ? AND j.entity = ? AND j.document = ?""",
                              (company, entity, original)).fetchall()
        _add_journal(store, db, company, Posting(entity, entry, 0, date),
                     ((row["account"], -int(row["balance"])) for row in accounts))
    for line in lines:
        number = line["line_num"]
        inventory, quantity = _inventory_quantity(line), line["quantity"]
        extras = {column: line[column] for column in (*LINE_COLUMNS, "inventory_quantity", "return_cost")}
        if entity == "CreditNotes":
            extras["without_inventory_movement"] = line["without_inventory_movement"]
        posting = Posting(entity, entry, number, date, original_receipt=original)
        if entity == "Returns" or not line["without_inventory_movement"]:
            allocations = represented_allocations(db, company, entity, original, number)
            apply_allocations(store, db, company, posting, line["item_code"], inventory, allocations,
                              source=line["warehouse_code"])
            reverse_recalculated_cogs(store, db, company, posting, line)
        price = get_price(db, company, entity, original, number)
        if entity == "CreditNotes" and not financial_only and not reversed_finance:
            post_sales_amount(store, db, company, posting, price, quantity, cancellation=True)
        line_price(db, company, entity, entry, number, {}, price)
        _insert_line(db, table, company, entry, number, line["item_code"], line["warehouse_code"],
                     quantity, None, None, None, **extras)
        _reopen_line(db, company, _line_base(db, company, entity, line), quantity, inventory, date, time)
    db.execute("INSERT INTO sales_reversal_cancellations VALUES (?, ?, ?)", (company, entity, original))
    db.execute(f"UPDATE {table} SET cancelled = 1, update_date = ?, update_time = ? WHERE company = ? AND entry = ?",
               (date, time, company, original))
    return store._find(db, company, table, "entry", entry)


def represent_trade(db, company, entity, row):
    entry = row["entry"]
    cancelled = row["cancelled"]
    reversed_entry = row["reversed_entry"]
    tracks_open = entity in _OPEN_LINES or entity in ("PurchaseDeliveryNotes", "Returns")
    lines = []
    has_open_line = False
    cancelled_lines = {}
    if reversed_entry is not None and entity in REVERSALS:
        original = db.execute(f"SELECT * FROM {TABLES[entity]} WHERE company = ? AND entry = ?",
                              (company, reversed_entry)).fetchone()
        cancelled_lines = {line["LineNum"]: line for line in represent_trade(db, company, entity, original)["DocumentLines"]}
    for record in _document_lines(db, TABLES[entity], company, entry):
        line = {"LineNum": record["line_num"], "ItemCode": record["item_code"],
                "WarehouseCode": record["warehouse_code"], "Quantity": _as_number(record["quantity"])}
        line.update(represented_line(record))
        line.update(represented_allocations(db, company, entity, entry, record["line_num"]))
        price = get_price(db, company, entity, entry, record["line_num"])
        if price is not None:
            line.update(dict.fromkeys(PRICE_FIELDS, _as_number(price)))
        if record["line_num"] in cancelled_lines:
            original = cancelled_lines[record["line_num"]]
            line.update({field: original[field] for field in PROFIT_FIELDS if field in original})
            if "GrossProfit" in original:
                line["GrossProfit"] = -original["GrossProfit"]
        elif entity in _SALES:
            basis = line_basis(db, company, entity, entry, record["line_num"])
            if basis is not None:
                amount = int(basis["amount"]) if basis["amount"] is not None else None
                if amount is not None or basis["base"] != ITEM_COST:
                    unit_price = int(basis["unit_price"]) if basis["unit_price"] is not None else None
                    line.update(represented_basis(basis["base"], amount, price, record["quantity"], unit_price,
                                                  reverse=entity in REVERSALS))
            if (basis is None or basis["amount"] is None) and entity in SALES_TABLES and price is not None:
                line.update(represented_profit(db, company, entity, record, price))
        if tracks_open and not cancelled:
            remaining, remaining_inventory = _remaining(db, company, entity, record)
            has_open_line |= bool(remaining)
            if record["inventory_quantity"] is not None:
                line["RemainingOpenInventoryQuantity"] = _as_number(remaining_inventory)
            if entity == "Returns":
                line.update(RemainingOpenQuantity=_as_number(remaining),
                            LineStatus="bost_Open" if remaining else "bost_Close")
        elif tracks_open and record["inventory_quantity"] is not None:
            line["RemainingOpenInventoryQuantity"] = 0
        if entity in _OPEN_LINES:
            remaining = _remaining(db, company, entity, record)[0] if not cancelled and not row["manually_closed"] else 0
            line.update(RemainingOpenQuantity=_as_number(remaining), LineStatus="bost_Open" if remaining else "bost_Close")
            if (cancelled or row["manually_closed"]) and "RemainingOpenInventoryQuantity" in line:
                line["RemainingOpenInventoryQuantity"] = 0
        if reversed_entry is not None:
            line.update(BaseType=OBJECT_TYPES[entity], BaseEntry=reversed_entry, BaseLine=record["line_num"])
        else:
            base = _line_base(db, company, entity, record)
            if base is not None:
                base_entity, base_entry, base_line = base
                codes = {"Orders": 17, "PurchaseOrders": 22, **OBJECT_TYPES}
                line.update(BaseType=codes[base_entity], BaseEntry=base_entry, BaseLine=base_line)
        if entity in _CREDITS or entity == REQUEST:
            line["WithoutInventoryMovement"] = "tYES" if record["without_inventory_movement"] else "tNO"
        if entity == REQUEST:
            line.update({field: record[column] for field, column in (("ReturnAction", "return_action"),
                         ("ReturnReason", "return_reason")) if record[column] is not None})
        if entity in REVERSALS and record["return_cost"] is not None:
            line["ReturnCost"] = _as_number(record["return_cost"])
        lines.append(line)

    header = {
        "DocEntry": entry, "DocNum": entry, "CardCode": row["card_code"], "DocDate": row["doc_date"],
        "DocumentStatus": "bost_Close" if cancelled or row["manually_closed"] or (tracks_open and not has_open_line) else "bost_Open",
        "UpdateDate": row["update_date"], "UpdateTime": row["update_time"], "DocumentLines": lines,
    }
    if entity != "PurchaseReturns":
        cancel_status = "csCancellation" if reversed_entry is not None else "csYes" if cancelled else "csNo"
        header.update(Cancelled="tYES" if cancelled else "tNO", CancelStatus=cancel_status, Comments=row["comments"])
    represented_document(db, company, entity, header)
    return header
