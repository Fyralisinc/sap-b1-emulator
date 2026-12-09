"""Production orders and the progress recorded by inventory movements."""

from datetime import date

from .state import (
    StateError,
    _MAX_ENTRY,
    _MAX_QUANTITY,
    _UNITS,
    _as_number,
    _fields,
    _invalid,
    _missing,
    _modification_time,
    _quantity,
    _required_text,
    _validate_key,
)
from .uom import Conversion, LINE_UOM_FIELDS, inventory_unit
from .allocations import _signed_adjustment


_PLANNED = "boposPlanned"
_RELEASED = "boposReleased"
_CLOSED = "boposClosed"
_SPECIAL = "bopotSpecial"
_STANDARD = "bopotStandard"
DISASSEMBLY = "bopotDisassembly"
COMPLETE = "botrntComplete"
REJECT = "botrntReject"
_PRODUCTION_TREE = "iProductionTree"
_MANUAL = "im_Manual"
_BACKFLUSH = "im_Backflush"
_MAX_QUANTITY_UNITS = int(_MAX_QUANTITY * _UNITS)

_ORDER_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS production_orders (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    item_code TEXT NOT NULL,
    warehouse_code TEXT NOT NULL,
    due_date TEXT NOT NULL,
    posting_date TEXT NOT NULL,
    start_date TEXT,
    planned_quantity INTEGER NOT NULL CHECK (planned_quantity > 0),
    completed_quantity INTEGER NOT NULL DEFAULT 0 CHECK (completed_quantity BETWEEN 0 AND planned_quantity),
    rejected_quantity INTEGER NOT NULL DEFAULT 0 CHECK (rejected_quantity BETWEEN 0 AND planned_quantity - completed_quantity),
    status TEXT NOT NULL CHECK (status IN ('boposPlanned', 'boposReleased', 'boposClosed')),
    update_date TEXT NOT NULL,
    update_time TEXT NOT NULL,
    order_type TEXT NOT NULL DEFAULT '{_SPECIAL}' CHECK (order_type IN ('{_SPECIAL}', '{_STANDARD}', '{DISASSEMBLY}')),
    uom_entry INTEGER,
    uom_code TEXT,
    PRIMARY KEY (company, entry),
    FOREIGN KEY (company, item_code) REFERENCES items (company, code),
    FOREIGN KEY (company, warehouse_code) REFERENCES warehouses (company, code)
)
"""

SCHEMA = _ORDER_SCHEMA + """;
CREATE TABLE IF NOT EXISTS product_trees (
    company TEXT NOT NULL,
    code TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (company, code),
    FOREIGN KEY (company, code) REFERENCES items (company, code)
);

CREATE TABLE IF NOT EXISTS product_tree_lines (
    company TEXT NOT NULL,
    code TEXT NOT NULL,
    line_number INTEGER NOT NULL,
    item_code TEXT NOT NULL,
    warehouse TEXT,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    issue_method TEXT NOT NULL CHECK (issue_method IN ('im_Manual', 'im_Backflush')),
    PRIMARY KEY (company, code, line_number),
    FOREIGN KEY (company, code) REFERENCES product_trees (company, code),
    FOREIGN KEY (company, item_code) REFERENCES items (company, code),
    FOREIGN KEY (company, warehouse) REFERENCES warehouses (company, code)
);

CREATE TABLE IF NOT EXISTS production_order_lines (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    line_number INTEGER NOT NULL CHECK (line_number >= 0),
    item_code TEXT NOT NULL,
    warehouse_code TEXT NOT NULL,
    base_quantity INTEGER NOT NULL CHECK (base_quantity > 0),
    planned_quantity INTEGER NOT NULL CHECK (planned_quantity > 0),
    issued_quantity INTEGER NOT NULL DEFAULT 0 CHECK (issued_quantity BETWEEN 0 AND planned_quantity),
    PRIMARY KEY (company, entry, line_number),
    FOREIGN KEY (company, entry) REFERENCES production_orders (company, entry),
    FOREIGN KEY (company, item_code) REFERENCES items (company, code),
    FOREIGN KEY (company, warehouse_code) REFERENCES warehouses (company, code)
);
"""


def migrate_orders(db):
    header = db.execute("SELECT sql FROM sqlite_master WHERE name = 'production_orders'").fetchone()[0]
    if DISASSEMBLY in header:
        return
    lines = db.execute("SELECT sql FROM sqlite_master WHERE name = 'production_order_lines'").fetchone()[0]
    columns = ", ".join(row["name"] for row in db.execute("PRAGMA table_info(production_orders)"))
    db.execute("ALTER TABLE production_order_lines RENAME TO legacy_production_order_lines")
    db.execute("ALTER TABLE production_orders RENAME TO legacy_production_orders")
    db.execute(_ORDER_SCHEMA)
    db.execute(lines)
    db.execute(f"INSERT INTO production_orders ({columns}) SELECT {columns} FROM legacy_production_orders")
    db.execute("INSERT INTO production_order_lines SELECT * FROM legacy_production_order_lines")
    db.execute("DROP TABLE legacy_production_order_lines")
    db.execute("DROP TABLE legacy_production_orders")


def _order_date(value, field):
    if isinstance(value, str):
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
    raise _invalid(f"{field} must be an ISO calendar date in YYYY-MM-DD format.")


def _item_and_warehouse(store, db, company, data):
    item = _required_text(data, "ItemNo")
    warehouse = _required_text(data, "Warehouse")
    store._require_master(db, company, "Items", item)
    store._require_master(db, company, "Warehouses", warehouse)
    return item, warehouse


def _issue_method(method):
    if method not in (_MANUAL, _BACKFLUSH):
        raise _invalid(f"Issue method must be {_MANUAL} or {_BACKFLUSH}.")
    return method


def _check_component_method(item, method):
    if item["management"] and method == _BACKFLUSH:
        raise _invalid("Batch- and serial-managed production components require manual issue.")


def _tree_lines(db, company, code):
    return db.execute(
        "SELECT * FROM product_tree_lines WHERE company = ? AND code = ? ORDER BY line_number", (company, code),
    ).fetchall()


def _additional_quantity(line):
    return _quantity(line["AdditionalQuantity"], allow_zero=True) if "AdditionalQuantity" in line else None


def create_tree(store, db, company, payload):
    _fields(payload, ("TreeCode", "TreeType", "ProductTreeLines"), ("Quantity",))
    code = _required_text(payload, "TreeCode")
    if payload["TreeType"] != _PRODUCTION_TREE:
        raise _invalid(f"TreeType must be {_PRODUCTION_TREE}.")
    store._require_master(db, company, "Items", code)
    if store._find(db, company, "product_trees", "code", code) is not None:
        raise StateError(409, "DUPLICATE_KEY", f"ProductTrees key {code!r} already exists.")
    lines = payload["ProductTreeLines"]
    if not isinstance(lines, list) or not lines:
        raise _invalid("ProductTreeLines must contain at least one component.")
    db.execute("INSERT INTO product_trees VALUES (?, ?, ?)", (company, code, _quantity(payload.get("Quantity", 1))))
    for number, line in enumerate(lines):
        _fields(line, ("ItemCode", "Quantity"), ("Warehouse", "IssueMethod", "AdditionalQuantity"))
        item = _required_text(line, "ItemCode")
        master = store._require_master(db, company, "Items", item)
        method = _issue_method(line.get("IssueMethod", _MANUAL))
        _check_component_method(master, method)
        warehouse = None
        if "Warehouse" in line:
            warehouse = _required_text(line, "Warehouse")
            store._require_master(db, company, "Warehouses", warehouse)
        signed = _signed_adjustment(line["Quantity"])
        byproduct = signed < 0
        additional = _additional_quantity(line)
        if byproduct and additional:
            raise _invalid("By-products require zero AdditionalQuantity.")
        cycle = db.execute(
            """WITH RECURSIVE components(code) AS (
                   SELECT ? UNION SELECT l.item_code FROM product_tree_lines l
                   JOIN components c ON c.code = l.code WHERE l.company = ?
               ) SELECT 1 FROM components WHERE code = ?""",
            (item, company, code),
        ).fetchone()
        if cycle:
            raise _invalid("A bill of materials cannot contain itself, directly or through another bill.")
        _, unit = inventory_unit(db, company, item)
        db.execute("""INSERT INTO product_tree_lines (company, code, line_number, item_code, warehouse,
                                                      quantity, issue_method, additional_quantity, uom_code, byproduct)
                      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                   (company, code, number, item, warehouse, abs(signed), method, additional, unit, byproduct))
    return code


def patch_tree(db, company, code, payload):
    _validate_key("ProductTrees", "code", code)
    _fields(payload, ("Quantity",))
    result = db.execute("UPDATE product_trees SET quantity = ? WHERE company = ? AND code = ?",
                        (_quantity(payload["Quantity"]), company, code))
    if not result.rowcount:
        raise _missing("ProductTrees", code)


def _component_extras(line, uom_field):
    result = {}
    if line["uom_code"] is not None:
        result[uom_field] = line["uom_code"]
    if line["additional_quantity"] is not None:
        result["AdditionalQuantity"] = _as_number(line["additional_quantity"])
    return result


def _component_number(line, field):
    return _as_number(-line[field] if line["byproduct"] else line[field])


def represent_tree(db, company, row):
    return {
        "TreeCode": row["code"], "TreeType": _PRODUCTION_TREE, "Quantity": _as_number(row["quantity"]),
        "ProductTreeLines": [
            {"ItemCode": line["item_code"], "Quantity": _component_number(line, "quantity"),
             "Warehouse": line["warehouse"], "IssueMethod": line["issue_method"],
             **_component_extras(line, "InventoryUOM")}
            for line in _tree_lines(db, company, row["code"])
        ],
    }


def _order_components(db, company, item, warehouse, lines, order_type):
    if order_type != _SPECIAL:
        tree = db.execute("SELECT quantity FROM product_trees WHERE company = ? AND code = ?", (company, item)).fetchone()
        if tree is None:
            raise _invalid("A standard or disassembly production order requires a production bill of materials for ItemNo.")
        if lines is not None and lines != []:
            raise _invalid("Standard and disassembly order components are copied from the bill of materials.")
        for component in _tree_lines(db, company, item):
            if order_type == DISASSEMBLY and component["byproduct"]:
                continue
            base = (component["quantity"] * _UNITS + tree["quantity"] // 2) // tree["quantity"]
            if not 0 < base <= _MAX_QUANTITY_UNITS:
                raise _invalid("A BOM component quantity per parent unit is outside the supported range.")
            yield (component["item_code"], component["warehouse"] or warehouse, base, component["issue_method"],
                   component["quantity"], tree["quantity"], component["additional_quantity"], component["byproduct"])
        return
    if not isinstance(lines, list) or not lines:
        raise _invalid("ProductionOrderLines must contain at least one component line.")
    for line in lines:
        _fields(line, ("ItemNo", "Warehouse", "BaseQuantity", "ProductionOrderIssueType"), ("AdditionalQuantity",))
        base = _signed_adjustment(line["BaseQuantity"])
        additional = _additional_quantity(line)
        if base < 0 and additional:
            raise _invalid("By-products require zero AdditionalQuantity.")
        yield (_required_text(line, "ItemNo"), _required_text(line, "Warehouse"), abs(base),
               _issue_method(line["ProductionOrderIssueType"]), None, None, additional, base < 0)


def create_order(store, db, company, payload):
    _fields(
        payload,
        ("ItemNo", "Warehouse", "DueDate", "PlannedQuantity"),
        ("PostingDate", "StartDate", "ProductionOrderType", "ProductionOrderLines"),
    )
    order_type = payload.get("ProductionOrderType", _STANDARD)
    if order_type not in (_SPECIAL, _STANDARD, DISASSEMBLY):
        raise _invalid(f"ProductionOrderType must be {_SPECIAL}, {_STANDARD}, or {DISASSEMBLY}.")

    update_date, update_time = _modification_time()
    due_date = _order_date(payload["DueDate"], "DueDate")
    posting_date = _order_date(payload.get("PostingDate", update_date), "PostingDate")
    from .finance_setup import check_period

    check_period(db, company, "ProductionOrders", posting_date, due=due_date)
    start_date = _order_date(payload["StartDate"], "StartDate") if "StartDate" in payload else None
    if start_date is not None and start_date > due_date:
        raise _invalid("StartDate must be on or before DueDate.")
    planned = _quantity(payload["PlannedQuantity"])
    item, warehouse = _item_and_warehouse(store, db, company, payload)
    uom_entry, uom_code = inventory_unit(db, company, item)
    entry = store._next_entry(db, company, "production_orders")
    db.execute(
        """INSERT INTO production_orders
           (company, entry, item_code, warehouse_code, due_date, posting_date, start_date, planned_quantity,
            status, update_date, update_time, order_type, uom_entry, uom_code)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (company, entry, item, warehouse, due_date, posting_date, start_date, planned, _PLANNED, update_date, update_time,
         order_type, uom_entry, uom_code),
    )
    components = list(_order_components(db, company, item, warehouse, payload.get("ProductionOrderLines"), order_type))
    if not components:
        raise _invalid("A disassembly order needs at least one component to recover.")
    for line_number, (item, warehouse, base, method, component_qty, parent_qty, additional, byproduct) in enumerate(components):
        _check_component_method(store._require_master(db, company, "Items", item), method)
        store._require_master(db, company, "Warehouses", warehouse)
        if order_type != _SPECIAL:
            component_planned = (component_qty * planned + parent_qty // 2) // parent_qty
        else:
            component_planned, remainder = divmod(base * planned, _UNITS)
            if remainder:
                raise _invalid("A special order's component planned quantity must be exact at six decimal places.")
        component_planned += additional or 0
        if not 0 < component_planned <= _MAX_QUANTITY_UNITS:
            raise _invalid(f"Component planned quantity must be positive and at most {_MAX_QUANTITY}.")
        uom_entry, uom_code = inventory_unit(db, company, item)
        db.execute(
            """INSERT INTO production_order_lines
               (company, entry, line_number, item_code, warehouse_code, base_quantity, planned_quantity,
                issue_method, bom_component_quantity, bom_parent_quantity, additional_quantity, uom_entry, uom_code, byproduct)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (company, entry, line_number, item, warehouse, base, component_planned, method, component_qty, parent_qty,
             additional, uom_entry, uom_code, byproduct),
        )
    return entry


def represent_order(store, db, company, row):
    entry = row["entry"]
    lines = db.execute(
        """SELECT * FROM production_order_lines
           WHERE company = ? AND entry = ? ORDER BY line_number""",
        (company, entry),
    )
    result = {
        "AbsoluteEntry": entry,
        "DocumentNumber": entry,
        "ItemNo": row["item_code"],
        "Warehouse": row["warehouse_code"],
        "DueDate": row["due_date"],
        "PostingDate": row["posting_date"],
        "PlannedQuantity": _as_number(row["planned_quantity"]),
        "ProductionOrderType": row["order_type"],
        "ProductionOrderStatus": row["status"],
        "CompletedQuantity": _as_number(row["completed_quantity"]),
        "RejectedQuantity": _as_number(row["rejected_quantity"]),
        "UpdateDate": row["update_date"],
        "UpdateTime": row["update_time"],
        "ProductionOrderLines": [
            {
                "LineNumber": line["line_number"],
                "ItemNo": line["item_code"],
                "Warehouse": line["warehouse_code"],
                "BaseQuantity": _component_number(line, "base_quantity"),
                "PlannedQuantity": _component_number(line, "planned_quantity"),
                "ProductionOrderIssueType": line["issue_method"],
                "IssuedQuantity": _component_number(line, "issued_quantity"),
                **_component_extras(line, "UoMCode"),
                **({"UoMEntry": line["uom_entry"]} if line["uom_entry"] is not None else {}),
            }
            for line in lines
        ],
    }
    if row["uom_entry"] is not None:
        result.update(UoMEntry=row["uom_entry"], InventoryUOM=row["uom_code"])
    if row["start_date"] is not None:
        result["StartDate"] = row["start_date"]
    closure = db.execute("""SELECT c.closing_date, j.entry FROM production_closures c
                            LEFT JOIN journal_entries j ON j.company = c.company AND j.entity = 'ProductionOrders'
                            AND j.document = c.production_order WHERE c.company = ? AND c.production_order = ?""",
                         (company, entry)).fetchone()
    if closure is not None:
        result.update(ClosingDate=closure["closing_date"], TransactionNumber=closure["entry"])
    return result


def patch_order(store, db, company, key, payload):
    _validate_key("ProductionOrders", "entry", key)
    _fields(payload, ("ProductionOrderStatus",), ("ClosingDate",))
    target = payload["ProductionOrderStatus"]
    if target == "R":
        target = _RELEASED
    order = store._find(db, company, "production_orders", "entry", key)
    if order is None:
        raise _missing("ProductionOrders", key)
    if (order["status"], target) not in ((_PLANNED, _RELEASED), (_RELEASED, _CLOSED)):
        raise _invalid("ProductionOrderStatus can release a planned order or close a released order.")

    update_date, update_time = _modification_time()
    if target == _CLOSED:
        from .production_settlement import close_production

        date = _order_date(payload.get("ClosingDate", update_date), "ClosingDate")
        close_production(store, db, company, order, date)
    elif "ClosingDate" in payload:
        raise _invalid("ClosingDate is only accepted when closing a production order.")
    db.execute(
        """UPDATE production_orders SET status = ?, update_date = ?, update_time = ?
           WHERE company = ? AND entry = ?""",
        (target, update_date, update_time, company, key),
    )


def _movement_unit(source, quantity, selectors):
    entry, code = source["uom_entry"], source["uom_code"]
    if selectors.get("UseBaseUnits", "tYES") != "tYES":
        raise _invalid("A production movement uses the production order line's inventory unit.")
    if "UoMEntry" in selectors and (type(selectors["UoMEntry"]) is not int or selectors["UoMEntry"] != (entry or -1)):
        raise _invalid("UoMEntry must match the production order line's inventory unit.")
    if "UoMCode" in selectors and _required_text(selectors, "UoMCode") != code:
        raise _invalid("UoMCode must match the production order line's inventory unit.")
    if entry is not None or any(field in selectors for field in LINE_UOM_FIELDS):
        return Conversion(quantity, entry or -1, code, "tYES", _UNITS)
    return None


def production_line(store, db, company, entity, line):
    issue = entity == "InventoryGenExits"
    required = ("BaseType", "BaseEntry", "Quantity")
    from .allocations import DOCUMENT_FIELDS
    from .valuation import PRICE_FIELDS

    optional = ("ItemCode", "WarehouseCode", "BaseLine", *LINE_UOM_FIELDS, *DOCUMENT_FIELDS)
    if not issue:
        optional += ("TransactionType", *PRICE_FIELDS)
    _fields(line, required, optional)
    if type(line["BaseType"]) is not int or line["BaseType"] != 202:
        raise _invalid("BaseType must be 202 for a production order.")
    entry = line["BaseEntry"]
    if type(entry) is not int or not 0 < entry <= _MAX_ENTRY:
        raise _invalid("BaseEntry must be a positive 32-bit document key.")
    quantity = _quantity(line["Quantity"])
    order = store._find(db, company, "production_orders", "entry", entry)
    if order is None or order["status"] != _RELEASED:
        raise _invalid("BaseEntry must identify a released production order in this company.")
    disassembly = order["order_type"] == DISASSEMBLY
    line_number = line.get("BaseLine")
    component = issue != disassembly or not issue and type(line_number) is int and line_number >= 0
    if component and (type(line_number) is not int or not 0 <= line_number <= _MAX_ENTRY):
        raise _invalid("BaseLine must identify a zero-based production order component line.")
    if not component and "BaseLine" in line and (type(line_number) is not int or line_number != -1):
        raise _invalid("BaseLine must be omitted or -1 for a production order's parent item.")
    transaction = line.get("TransactionType", COMPLETE)
    if transaction not in (COMPLETE, REJECT):
        raise _invalid(f"TransactionType must be {COMPLETE} or {REJECT}.")
    if transaction == REJECT and disassembly:
        raise _invalid("A disassembly component receipt must use a complete transaction.")
    base = order
    if component:
        base = db.execute(
            """SELECT * FROM production_order_lines
               WHERE company = ? AND entry = ? AND line_number = ?""",
            (company, entry, line_number),
        ).fetchone()
        if base is None:
            raise _invalid("BaseLine must identify an existing component on the production order.")
        if not disassembly and issue == bool(base["byproduct"]):
            raise _invalid("By-products must be received and production inputs must be issued.")
        if base["issue_method"] == _BACKFLUSH:
            raise _invalid("Backflush components are posted automatically with the parent movement.")

    item, warehouse = base["item_code"], base["warehouse_code"]
    for field, expected in (("ItemCode", item), ("WarehouseCode", warehouse)):
        if field in line and line[field] != expected:
            raise _invalid(f"{field} must match the base production order line.")
    if component:
        planned = _component_target(base, order["completed_quantity"]) if disassembly else base["planned_quantity"]
        remaining = planned - base["issued_quantity"]
    else:
        remaining = base["planned_quantity"] - base["completed_quantity"] - base["rejected_quantity"]
    if quantity > remaining:
        raise _invalid("Quantity exceeds the remaining planned production quantity.")
    conversion = _movement_unit(base, quantity, line)

    update_date, update_time = _modification_time()
    if component:
        db.execute(
            """UPDATE production_order_lines SET issued_quantity = issued_quantity + ?
               WHERE company = ? AND entry = ? AND line_number = ?""",
            (quantity, company, entry, line_number),
        )
    completed_delta = quantity if not component and transaction == COMPLETE else 0
    rejected_delta = quantity if not component and transaction == REJECT else 0
    db.execute(
        """UPDATE production_orders SET completed_quantity = completed_quantity + ?,
           rejected_quantity = rejected_quantity + ?, update_date = ?, update_time = ?
           WHERE company = ? AND entry = ?""",
        (completed_delta, rejected_delta, update_date, update_time, company, entry),
    )
    return (item, warehouse, quantity, entry, line_number), conversion, not component, disassembly or (
        component and bool(base["byproduct"])
    )


def _component_target(component, parent_completed):
    if not parent_completed:
        return 0
    component_qty = component["bom_component_quantity"] or component["base_quantity"]
    parent_qty = component["bom_parent_quantity"] or _UNITS
    return ((component_qty * parent_completed + parent_qty // 2) // parent_qty
            + (component["additional_quantity"] or 0))


def backflush_components(store, db, company, entry, *, byproduct=False):
    """Post the difference between rounded cumulative and already posted component quantities."""
    order = store._find(db, company, "production_orders", "entry", entry)
    components = db.execute(
        """SELECT * FROM production_order_lines WHERE company = ? AND entry = ? AND issue_method = ? AND byproduct = ?
           ORDER BY line_number""",
        (company, entry, _BACKFLUSH, byproduct),
    ).fetchall()
    issued = []
    for component in components:
        target = _component_target(component, order["completed_quantity"] + order["rejected_quantity"])
        quantity = target - component["issued_quantity"]
        if not quantity:
            continue
        item, warehouse, line = component["item_code"], component["warehouse_code"], component["line_number"]
        db.execute(
            """UPDATE production_order_lines SET issued_quantity = ?
               WHERE company = ? AND entry = ? AND line_number = ?""",
            (target, company, entry, line),
        )
        issued.append(((item, warehouse, quantity, entry, line), _movement_unit(component, quantity, {})))
    return issued
