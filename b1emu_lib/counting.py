"""Physical counts and inventory postings for the local stores profile."""

from .allocations import (
    COUNT_NUMBER_FIELDS, POST_NUMBER_FIELDS, bin_quantity, change_allocated_side, count_bin, count_differences,
    count_observations, posting_adjustments, represented_allocations, save_allocations, stock_modes,
)
from .state import (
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
from .uom import resolve_line
from .valuation import Posting, get_price, line_price, receipt_value


_COUNT_OBJECT_TYPE = 1470000065
_COUNT_UOMS = "InventoryCountingLineUoMs"
_POSTING_UOMS = "InventoryPostingLineUoMs"
_UOM_FIELDS = ("UoMCode", "UoMCountedQuantity")

_SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS inventory_countings (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    count_date TEXT NOT NULL,
    count_time TEXT NOT NULL,
    PRIMARY KEY (company, entry)
)
""",
    """
CREATE TABLE IF NOT EXISTS inventory_counting_lines (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    line_number INTEGER NOT NULL CHECK (line_number > 0),
    item_code TEXT NOT NULL,
    warehouse_code TEXT NOT NULL,
    bin_entry INTEGER NOT NULL DEFAULT 0,
    book_quantity TEXT NOT NULL,
    counted_quantity INTEGER CHECK (counted_quantity >= 0),
    stock_revision INTEGER NOT NULL,
    closed INTEGER NOT NULL DEFAULT 0 CHECK (closed IN (0, 1)),
    PRIMARY KEY (company, entry, line_number),
    UNIQUE (company, entry, item_code, warehouse_code, bin_entry),
    FOREIGN KEY (company, entry) REFERENCES inventory_countings (company, entry),
    FOREIGN KEY (company, item_code) REFERENCES items (company, code),
    FOREIGN KEY (company, warehouse_code) REFERENCES warehouses (company, code)
)
""",
    """
CREATE TABLE IF NOT EXISTS inventory_postings (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    posting_date TEXT NOT NULL,
    PRIMARY KEY (company, entry)
)
""",
    """
CREATE TABLE IF NOT EXISTS inventory_posting_lines (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    line_number INTEGER NOT NULL CHECK (line_number > 0),
    base_entry INTEGER NOT NULL,
    base_line INTEGER NOT NULL,
    PRIMARY KEY (company, entry, line_number),
    UNIQUE (company, base_entry, base_line),
    FOREIGN KEY (company, entry) REFERENCES inventory_postings (company, entry),
    FOREIGN KEY (company, base_entry, base_line) REFERENCES inventory_counting_lines (company, entry, line_number)
)
""",
    """
CREATE TABLE IF NOT EXISTS inventory_count_uoms (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    line_number INTEGER NOT NULL,
    child_number INTEGER NOT NULL,
    uom_code TEXT NOT NULL,
    uom_quantity INTEGER NOT NULL CHECK (uom_quantity >= 0),
    inventory_quantity INTEGER NOT NULL CHECK (inventory_quantity >= 0),
    items_per_unit INTEGER NOT NULL CHECK (items_per_unit > 0),
    PRIMARY KEY (company, entry, line_number, child_number),
    UNIQUE (company, entry, line_number, uom_code),
    FOREIGN KEY (company, entry, line_number) REFERENCES inventory_counting_lines (company, entry, line_number)
)
""",
)


def migrate_counts(db):
    legacy = any(row["name"] == "item_code" for row in db.execute("PRAGMA table_info(inventory_countings)"))
    tables = ["inventory_postings", "inventory_countings"]
    line_columns = {row["name"] for row in db.execute("PRAGMA table_info(inventory_counting_lines)")}
    needs_bins = bool(line_columns) and "bin_entry" not in line_columns
    if legacy:
        if db.execute("PRAGMA table_info(inventory_count_uoms)").fetchone():
            tables.insert(0, "inventory_count_uoms")
        for table in tables:
            db.execute(f"ALTER TABLE {table} RENAME TO legacy_{table}")
    if needs_bins:
        line_tables = ("inventory_count_uoms", "inventory_posting_lines", "inventory_counting_lines")
        for table in line_tables:
            db.execute(f"ALTER TABLE {table} RENAME TO legacy_{table}")
    for statement in _SCHEMA:
        db.execute(statement)
    if needs_bins:
        columns = ("company", "entry", "line_number", "item_code", "warehouse_code",
                   "book_quantity", "counted_quantity", "stock_revision", "closed")
        names = ", ".join(columns)
        db.execute(f"INSERT INTO inventory_counting_lines ({names}) SELECT {names} FROM legacy_inventory_counting_lines")
        for table in line_tables[:2]:
            db.execute(f"INSERT INTO {table} SELECT * FROM legacy_{table}")
        for table in line_tables:
            db.execute(f"DROP TABLE legacy_{table}")
    if not legacy:
        return
    db.execute("""INSERT INTO inventory_countings
                  SELECT company, entry, count_date, count_time FROM legacy_inventory_countings""")
    db.execute("""INSERT INTO inventory_counting_lines
                    (company, entry, line_number, item_code, warehouse_code, book_quantity, counted_quantity, stock_revision, closed)
                  SELECT company, entry, 1, item_code, warehouse_code, book_quantity, counted_quantity, stock_revision, closed
                  FROM legacy_inventory_countings""")
    db.execute("""INSERT INTO inventory_postings
                  SELECT posting.company, posting.entry, counting.count_date FROM legacy_inventory_postings posting
                  JOIN legacy_inventory_countings counting ON counting.company = posting.company
                      AND counting.entry = posting.base_entry""")
    db.execute("""INSERT INTO inventory_posting_lines
                  SELECT company, entry, 1, base_entry, 1 FROM legacy_inventory_postings""")
    if "inventory_count_uoms" in tables:
        db.execute("""INSERT INTO inventory_count_uoms
                      SELECT company, entry, 1, child_number, uom_code, uom_quantity, inventory_quantity, items_per_unit
                      FROM legacy_inventory_count_uoms""")
    for table in tables:
        db.execute(f"DROP TABLE legacy_{table}")


def _lines(payload, collection):
    _fields(payload, (collection,))
    lines = payload[collection]
    if not isinstance(lines, list) or not lines:
        raise _invalid(f"{collection} must contain at least one line.")
    return lines


def _count_quantities(db, company, item, line):
    counted = line.get("Counted", "tNO")
    has_single = any(field in line for field in _UOM_FIELDS)
    has_collection = _COUNT_UOMS in line
    if counted == "tNO" and not (has_single or has_collection or "CountedQuantity" in line):
        return None, []
    if counted != "tYES":
        raise _invalid("Counted must be tYES or tNO, and an uncounted line cannot supply a quantity or unit.")
    if not (has_single or has_collection):
        if "CountedQuantity" not in line:
            raise _invalid("A counted line requires CountedQuantity or a UoM count.")
        return _quantity(line["CountedQuantity"], allow_zero=True), []
    if has_single and has_collection:
        raise _invalid("Specify a single UoM or a collection of units for the count.")
    inputs = line[_COUNT_UOMS] if has_collection else [{field: line[field] for field in _UOM_FIELDS if field in line}]
    if not isinstance(inputs, list) or not inputs:
        raise _invalid(f"{_COUNT_UOMS} must contain at least one unit.")
    units = []
    seen = set()
    for detail in inputs:
        _fields(detail, _UOM_FIELDS)
        code = _required_text(detail, "UoMCode")
        if code in seen:
            raise _invalid("A UoM code can appear only once on an inventory counting line.")
        seen.add(code)
        quantity = _quantity(detail["UoMCountedQuantity"], allow_zero=True)
        conversion = resolve_line(db, company, item, {"UoMCode": code}, quantity, allow_zero=True)
        units.append((code, quantity, conversion.inventory_quantity, conversion.units_of_measurement))
    total = sum(unit[2] for unit in units)
    if total > _MAX_QUANTITY * _UNITS:
        raise _invalid(f"CountedQuantity must be at most {_MAX_QUANTITY} after UoM conversion.")
    if "CountedQuantity" in line and _quantity(line["CountedQuantity"], allow_zero=True) != total:
        raise _invalid("CountedQuantity must equal the combined count in the inventory UoM.")
    return total, units


def create_count(store, db, company, payload):
    lines = _lines(payload, "InventoryCountingLines")
    count_date, count_time = _modification_time()
    entry = store._next_entry(db, company, "inventory_countings")
    db.execute("INSERT INTO inventory_countings (company, entry, count_date, count_time) VALUES (?, ?, ?, ?)",
               (company, entry, count_date, count_time))
    positions = set()
    for number, line in enumerate(lines, start=1):
        _fields(line, ("ItemCode", "WarehouseCode"),
                ("Counted", "CountedQuantity", "BinEntry", *_UOM_FIELDS, _COUNT_UOMS, *COUNT_NUMBER_FIELDS))
        item, warehouse = _required_text(line, "ItemCode"), _required_text(line, "WarehouseCode")
        store._require_master(db, company, "Items", item)
        store._require_master(db, company, "Warehouses", warehouse)
        kind, bin_enabled = stock_modes(db, company, item, warehouse)
        bin_entry = count_bin(db, company, warehouse, bin_enabled, line)
        position = item, warehouse, bin_entry
        if position in positions:
            raise _invalid("An inventory count can include an item, warehouse, and bin combination only once.")
        positions.add(position)
        quantity, units = _count_quantities(db, company, item, line)
        if kind == "serial" and quantity is not None and quantity % _UNITS:
            raise _invalid("A serial-managed item must be counted in whole inventory units.")
        observations = count_observations(kind, line, quantity)
        book, revision = store._stock_position(db, company, item, warehouse)
        if bin_entry:
            book = bin_quantity(db, company, item, warehouse, bin_entry)
        db.execute(
            """INSERT INTO inventory_counting_lines
               (company, entry, line_number, item_code, warehouse_code, bin_entry, book_quantity, counted_quantity, stock_revision)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (company, entry, number, item, warehouse, bin_entry, str(book), quantity, revision),
        )
        db.executemany(
            """INSERT INTO inventory_count_uoms (company, entry, line_number, child_number, uom_code,
                                                 uom_quantity, inventory_quantity, items_per_unit)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [(company, entry, number, child, *unit) for child, unit in enumerate(units)],
        )
        save_allocations(db, company, ("InventoryCountings", entry, number), observations)
    return entry


def _posting_source(store, db, company, line):
    _fields(line, ("BaseType", "BaseEntry", "BaseLine"),
            ("ItemCode", "WarehouseCode", "BinEntry", "CountedQuantity", "Price", *POST_NUMBER_FIELDS))
    if type(line["BaseType"]) is not int or line["BaseType"] != _COUNT_OBJECT_TYPE:
        raise _invalid(f"BaseType must be {_COUNT_OBJECT_TYPE} for an inventory count.")
    base, number = line["BaseEntry"], line["BaseLine"]
    if type(base) is not int or not 0 < base <= _MAX_ENTRY:
        raise _invalid("BaseEntry must be a positive inventory counting key.")
    if type(number) is not int or not 0 < number <= _MAX_ENTRY:
        raise _invalid("BaseLine must be a positive, one-based inventory counting line number.")
    count = db.execute(
        """SELECT line.*, header.count_date FROM inventory_counting_lines line
           JOIN inventory_countings header USING (company, entry)
           WHERE line.company = ? AND line.entry = ? AND line.line_number = ?""",
        (company, base, number),
    ).fetchone()
    if count is None or count["closed"] or count["counted_quantity"] is None:
        raise _invalid("Inventory posting requires an open counted line in this company.")
    item, warehouse = count["item_code"], count["warehouse_code"]
    for field, expected in (("ItemCode", item), ("WarehouseCode", warehouse), ("BinEntry", count["bin_entry"])):
        if field in line and line[field] != expected:
            raise _invalid(f"{field} must match the inventory counting line.")
    if "CountedQuantity" in line and _quantity(line["CountedQuantity"], allow_zero=True) != count["counted_quantity"]:
        raise _invalid("CountedQuantity must match the inventory counting line.")
    _, revision = store._stock_position(db, company, item, warehouse)
    if revision != count["stock_revision"]:
        raise _invalid("Stock moved after the count. Close this count and capture a new one.")
    return count


def create_posting(store, db, company, payload):
    sources = []
    positions = set()
    for line in _lines(payload, "InventoryPostingLines"):
        count = _posting_source(store, db, company, line)
        position = count["item_code"], count["warehouse_code"], count["bin_entry"]
        if position in positions:
            raise _invalid("An inventory posting can include an item, warehouse, and bin combination only once.")
        positions.add(position)
        item, warehouse, bin_entry = position
        kind, _ = stock_modes(db, company, item, warehouse)
        variance = count["counted_quantity"] - int(count["book_quantity"])
        observed = represented_allocations(db, company, "InventoryCountings", count["entry"], count["line_number"])
        inferred = count_differences(db, company, item, warehouse, bin_entry, kind, observed)
        supplied = any(field in line for field in POST_NUMBER_FIELDS)
        adjustments, details = posting_adjustments(store, db, company, item, kind, bin_entry, variance,
                                                   line if supplied else {**line, **inferred})
        if supplied and inferred:
            expected, _ = posting_adjustments(store, db, company, item, kind, bin_entry, variance, inferred)
            if sorted(adjustments) != sorted(expected):
                raise _invalid("Posting allocations must match the observed batches or serial numbers.")
        price = _quantity(line["Price"], allow_zero=True) if "Price" in line else None
        if price is not None and variance <= 0 and not any(amount > 0 for _, _, amount in adjustments):
            raise _invalid("Price applies to positive inventory count adjustments.")
        sources.append((count, kind, variance, adjustments, details, price))

    entry = store._next_entry(db, company, "inventory_postings")
    multiple_counts = len({count["entry"] for count, *_ in sources}) > 1
    posting_date = _modification_time()[0] if multiple_counts else sources[0][0]["count_date"]
    from .finance_setup import check_period

    check_period(db, company, "InventoryPostings", posting_date)
    db.execute("INSERT INTO inventory_postings (company, entry, posting_date) VALUES (?, ?, ?)",
               (company, entry, posting_date))
    withdrawal_costs = {}
    for sign in (-1, 1):
        for number, (count, kind, variance, adjustments, _, price) in enumerate(sources, start=1):
            changes = [position for position in adjustments if position[2] * sign > 0]
            quantity = sum(position[2] for position in changes)
            if not adjustments and variance * sign > 0:
                quantity = variance
            if quantity:
                posting = Posting("InventoryPostings", entry, number, posting_date)
                inbound = receipt_value(price, quantity) if sign > 0 else None
                carried = withdrawal_costs.get((number, quantity)) if inbound is None and sign > 0 else None
                movement = change_allocated_side(store, db, company, posting, count["item_code"], count["warehouse_code"],
                                                 kind, quantity, changes, inbound_value=-carried.value if carried else inbound,
                                                 carried_layers=carried.layers if carried else ())
                if sign < 0 and movement is not None:
                    withdrawal_costs[number, -quantity] = movement
    for number, (count, _, _, _, details, price) in enumerate(sources, start=1):
        base, base_line = count["entry"], count["line_number"]
        db.execute(
            """INSERT INTO inventory_posting_lines (company, entry, line_number, base_entry, base_line)
               VALUES (?, ?, ?, ?, ?)""",
            (company, entry, number, base, base_line),
        )
        save_allocations(db, company, ("InventoryPostings", entry, number), details)
        line_price(db, company, "InventoryPostings", entry, number, {}, price)
        db.execute("UPDATE inventory_counting_lines SET closed = 1 WHERE company = ? AND entry = ? AND line_number = ?",
                   (company, base, base_line))
    return entry


def close_count(store, db, company, key):
    _validate_key("InventoryCountings", "entry", key)
    closed = db.execute(
        "UPDATE inventory_counting_lines SET closed = 1 WHERE company = ? AND entry = ? AND closed = 0",
        (company, key),
    )
    if closed.rowcount == 0:
        if store._find(db, company, "inventory_countings", "entry", key) is None:
            raise _missing("InventoryCountings", key)
        raise _invalid("Inventory count is already closed.")


def _represented_units(db, company, entry, number):
    units = db.execute(
        """SELECT * FROM inventory_count_uoms WHERE company = ? AND entry = ? AND line_number = ?
           ORDER BY child_number""",
        (company, entry, number),
    )
    return [{"ChildNumber": unit["child_number"], "UoMCode": unit["uom_code"],
             "UoMCountedQuantity": _as_number(unit["uom_quantity"]),
             "CountedQuantity": _as_number(unit["inventory_quantity"]),
             "ItemsPerUnit": _as_number(unit["items_per_unit"])} for unit in units]


def _represented_line(db, company, count, number, *, posting):
    book = int(count["book_quantity"])
    counted = count["counted_quantity"]
    line = {
        "LineNumber": number,
        "ItemCode": count["item_code"],
        "WarehouseCode": count["warehouse_code"],
        "InWarehouseQuantity": _as_number(book),
        "CountedQuantity": None if counted is None else _as_number(counted),
        "Variance": None if counted is None else _as_number(counted - book),
    }
    units = _represented_units(db, company, count["entry"], count["line_number"])
    if units:
        line[_POSTING_UOMS if posting else _COUNT_UOMS] = units
        if len(units) == 1:
            line.update({field: units[0][field] for field in (*_UOM_FIELDS, "ItemsPerUnit")})
    if count["bin_entry"]:
        line["BinEntry"] = count["bin_entry"]
    if posting:
        line.update(BaseType=_COUNT_OBJECT_TYPE, BaseEntry=count["entry"], BaseLine=count["line_number"])
    else:
        line.update(Counted="tNO" if counted is None else "tYES", LineStatus="clsClosed" if count["closed"] else "clsOpen")
        line.update(represented_allocations(db, company, "InventoryCountings", count["entry"], count["line_number"]))
    return line


def _represent_posting(db, company, row):
    sources = db.execute(
        """SELECT source.*, document.count_date, document.count_time, posted.line_number AS posting_line
           FROM inventory_posting_lines posted
           JOIN inventory_counting_lines source ON source.company = posted.company AND source.entry = posted.base_entry
               AND source.line_number = posted.base_line
           JOIN inventory_countings document ON document.company = source.company AND document.entry = source.entry
           WHERE posted.company = ? AND posted.entry = ? ORDER BY posted.line_number""",
        (company, row["entry"]),
    ).fetchall()
    multiple_counts = len({source["entry"] for source in sources}) > 1
    lines = []
    for source in sources:
        line = _represented_line(db, company, source, source["posting_line"], posting=True)
        price = get_price(db, company, "InventoryPostings", row["entry"], source["posting_line"])
        if price is not None:
            line["Price"] = _as_number(price)
        line.update(represented_allocations(db, company, "InventoryPostings", row["entry"], source["posting_line"]))
        if multiple_counts:
            line.update(CountDate=source["count_date"], CountTime=source["count_time"])
        lines.append(line)
    return {
        "DocumentEntry": row["entry"], "DocumentNumber": row["entry"],
        "CountDate": None if multiple_counts else sources[0]["count_date"],
        "CountTime": None if multiple_counts else sources[0]["count_time"],
        "PostingDate": row["posting_date"], "InventoryPostingLines": lines,
    }


def represent_count(db, company, entity, row):
    if entity == "InventoryPostings":
        return _represent_posting(db, company, row)
    lines = db.execute(
        "SELECT * FROM inventory_counting_lines WHERE company = ? AND entry = ? ORDER BY line_number",
        (company, row["entry"]),
    ).fetchall()
    return {
        "DocumentEntry": row["entry"], "DocumentNumber": row["entry"],
        "CountDate": row["count_date"], "CountTime": row["count_time"],
        "DocumentStatus": "cdsClosed" if all(line["closed"] for line in lines) else "cdsOpen",
        "InventoryCountingLines": [_represented_line(db, company, line, line["line_number"], posting=False) for line in lines],
    }
