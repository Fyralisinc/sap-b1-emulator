"""Item units of measure and document-to-inventory conversions."""

from dataclasses import dataclass

from .state import (
    _MAX_ENTRY,
    _MAX_QUANTITY,
    _UNITS,
    StateError,
    _as_number,
    _fields,
    _invalid,
    _missing,
    _quantity,
    _required_text,
)


_MAX_QUANTITY_UNITS = int(_MAX_QUANTITY * _UNITS)
TABLES = {
    "UnitOfMeasurements": "units_of_measurement",
    "UnitOfMeasurementGroups": "unit_of_measurement_groups",
}
ITEM_FIELDS = {
    "UoMGroupEntry": "group_entry",
    "InventoryUoMEntry": "inventory_entry",
    "DefaultPurchasingUoMEntry": "purchasing_entry",
    "DefaultSalesUoMEntry": "sales_entry",
}
LINE_UOM_FIELDS = ("UoMEntry", "UoMCode", "UseBaseUnits")
LINE_COLUMNS = {
    "inventory_quantity": "INTEGER CHECK (inventory_quantity > 0)",
    "uom_entry": "INTEGER",
    "uom_code": "TEXT",
    "use_base_units": "TEXT CHECK (use_base_units IN ('tYES', 'tNO'))",
    "units_of_measurement": "INTEGER CHECK (units_of_measurement > 0)",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS units_of_measurement (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    international_symbol TEXT,
    PRIMARY KEY (company, entry),
    UNIQUE (company, code)
);

CREATE TABLE IF NOT EXISTS unit_of_measurement_groups (
    company TEXT NOT NULL,
    entry INTEGER NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    base_uom INTEGER NOT NULL,
    PRIMARY KEY (company, entry),
    UNIQUE (company, code),
    FOREIGN KEY (company, base_uom) REFERENCES units_of_measurement (company, entry)
);

CREATE TABLE IF NOT EXISTS uom_group_definitions (
    company TEXT NOT NULL,
    group_entry INTEGER NOT NULL,
    unit_entry INTEGER NOT NULL,
    alternate_quantity INTEGER NOT NULL CHECK (alternate_quantity > 0),
    base_quantity INTEGER NOT NULL CHECK (base_quantity > 0),
    PRIMARY KEY (company, group_entry, unit_entry),
    FOREIGN KEY (company, group_entry) REFERENCES unit_of_measurement_groups (company, entry),
    FOREIGN KEY (company, unit_entry) REFERENCES units_of_measurement (company, entry)
);

CREATE TABLE IF NOT EXISTS item_uom (
    company TEXT NOT NULL,
    item_code TEXT NOT NULL,
    group_entry INTEGER NOT NULL,
    inventory_entry INTEGER NOT NULL,
    purchasing_entry INTEGER NOT NULL,
    sales_entry INTEGER NOT NULL,
    PRIMARY KEY (company, item_code),
    FOREIGN KEY (company, item_code) REFERENCES items (company, code),
    FOREIGN KEY (company, group_entry, inventory_entry) REFERENCES uom_group_definitions (company, group_entry, unit_entry),
    FOREIGN KEY (company, group_entry, purchasing_entry) REFERENCES uom_group_definitions (company, group_entry, unit_entry),
    FOREIGN KEY (company, group_entry, sales_entry) REFERENCES uom_group_definitions (company, group_entry, unit_entry)
);
"""


def _key(value, field, *, allow_manual=False):
    if type(value) is int and (0 < value <= _MAX_ENTRY or allow_manual and value == -1):
        return value
    raise _invalid(f"{field} must be a positive signed 32-bit integer" + (" or -1." if allow_manual else "."))


def _fixed_quantity(value, field):
    try:
        return _quantity(value)
    except StateError as error:
        raise _invalid(f"{field}{error.message.removeprefix('Quantity')}") from None


def create_uom(store, db, company, entity, data):
    table = TABLES[entity]
    unit = entity == "UnitOfMeasurements"
    if unit:
        _fields(data, ("Code", "Name"), ("AbsEntry", "InternationalSymbol"))
    else:
        _fields(data, ("Code", "Name", "BaseUoM"), ("AbsEntry", "UoMGroupDefinitionCollection"))
    code = _required_text(data, "Code")
    name = _required_text(data, "Name")
    entry = _key(data["AbsEntry"], "AbsEntry") if "AbsEntry" in data else store._next_entry(db, company, table)
    for column, key in (("entry", entry), ("code", code)):
        if store._find(db, company, table, column, key) is not None:
            raise StateError(409, "DUPLICATE_KEY", f"{entity} key {key!r} already exists.")
    if unit:
        symbol = data.get("InternationalSymbol")
        if symbol is not None:
            symbol = _required_text(data, "InternationalSymbol")
        db.execute(
            "INSERT INTO units_of_measurement (company, entry, code, name, international_symbol) VALUES (?, ?, ?, ?, ?)",
            (company, entry, code, name, symbol),
        )
    else:
        base = _key(data["BaseUoM"], "BaseUoM")
        store._require_master(db, company, "UnitOfMeasurements", base)
        definitions = _definitions(store, db, company, base, data.get("UoMGroupDefinitionCollection", []))
        db.execute(
            "INSERT INTO unit_of_measurement_groups (company, entry, code, name, base_uom) VALUES (?, ?, ?, ?, ?)",
            (company, entry, code, name, base),
        )
        db.executemany(
            """INSERT INTO uom_group_definitions (company, group_entry, unit_entry, alternate_quantity, base_quantity)
               VALUES (?, ?, ?, ?, ?)""",
            [(company, entry, key, *quantities) for key, quantities in definitions.items()],
        )
    return entry


def _definitions(store, db, company, base, collection):
    if not isinstance(collection, list):
        raise _invalid("UoMGroupDefinitionCollection must be a list.")
    definitions = {}
    for rule in collection:
        _fields(rule, ("AlternateUoM", "AlternateQuantity", "BaseQuantity"), ("UdfFactor", "WeightFactor"))
        key = _key(rule["AlternateUoM"], "AlternateUoM")
        if key in definitions:
            raise _invalid(f"AlternateUoM {key} occurs more than once in the group.")
        store._require_master(db, company, "UnitOfMeasurements", key)
        alternate_quantity = _fixed_quantity(rule["AlternateQuantity"], "AlternateQuantity")
        base_quantity = _fixed_quantity(rule["BaseQuantity"], "BaseQuantity")
        if key == base and alternate_quantity != base_quantity:
            raise _invalid("The base UoM must have a 1:1 conversion.")
        udf_factor = rule.get("UdfFactor", -1)
        if type(udf_factor) is not int or udf_factor != -1:
            raise _invalid("Only the default UdfFactor of -1 is supported.")
        weight_factor = rule.get("WeightFactor", 0)
        if type(weight_factor) is not int or weight_factor != 0:
            raise _invalid("Only the default WeightFactor of 0 is supported.")
        definitions[key] = (alternate_quantity, base_quantity)
    return {base: definitions.get(base, (_UNITS, _UNITS)), **definitions}


def represent_uom(db, company, entity, row):
    result = {"AbsEntry": row["entry"], "Code": row["code"], "Name": row["name"]}
    if entity == "UnitOfMeasurements":
        result["InternationalSymbol"] = row["international_symbol"]
    else:
        result["BaseUoM"] = row["base_uom"]
        rules = db.execute(
            """SELECT * FROM uom_group_definitions
               WHERE company = ? AND group_entry = ?
               ORDER BY unit_entry <> ?, unit_entry""",
            (company, row["entry"], row["base_uom"]),
        )
        result["UoMGroupDefinitionCollection"] = [
            {
                "AlternateUoM": rule["unit_entry"],
                "AlternateQuantity": _as_number(rule["alternate_quantity"]),
                "BaseQuantity": _as_number(rule["base_quantity"]),
                "UdfFactor": -1,
                "WeightFactor": 0,
            }
            for rule in rules
        ]
    return result


def _item_assignment(db, company, item):
    return db.execute(
        "SELECT * FROM item_uom WHERE company = ? AND item_code = ?", (company, item)
    ).fetchone()


def item_fields(db, company, item):
    assignment = _item_assignment(db, company, item)
    return {field: assignment[column] for field, column in ITEM_FIELDS.items()} if assignment else {}


def inventory_unit(db, company, item):
    unit = db.execute(
        """SELECT unit.entry, unit.code FROM item_uom AS assignment
           JOIN units_of_measurement AS unit
             ON unit.company = assignment.company AND unit.entry = assignment.inventory_entry
           WHERE assignment.company = ? AND assignment.item_code = ?""",
        (company, item),
    ).fetchone()
    return (unit["entry"], unit["code"]) if unit else (None, None)


def patch_item_uom(store, db, company, item, data):
    _fields(data, (), ITEM_FIELDS)
    if not data:
        raise _invalid("Specify at least one item UoM field.")
    if store._find(db, company, "items", "code", item) is None:
        raise _missing("Items", item)
    assign_item_uom(store, db, company, item, data)


def assign_item_uom(store, db, company, item, data, *, new_item=False):
    current = {} if new_item else item_fields(db, company, item)
    group = _key(data.get("UoMGroupEntry", current.get("UoMGroupEntry", -1)), "UoMGroupEntry", allow_manual=True)
    if group == -1:
        if any(field in data for field in ITEM_FIELDS if field != "UoMGroupEntry"):
            raise _invalid("Assign a UoM group before selecting item units.")
        if current:
            _check_inventory_unit(db, company, item)
            db.execute("DELETE FROM item_uom WHERE company = ? AND item_code = ?", (company, item))
        return
    base = store._require_master(db, company, "UnitOfMeasurementGroups", group)["base_uom"]
    same_group = group == current.get("UoMGroupEntry")
    entries = {}
    for field in ITEM_FIELDS:
        if field == "UoMGroupEntry":
            continue
        default = current[field] if same_group else base
        entry = _key(data.get(field, default), field)
        if _rule(db, company, group, entry) is None:
            raise _invalid(f"{field} must reference a unit in the item's UoM group.")
        entries[field] = entry
    if not new_item and (not same_group or entries["InventoryUoMEntry"] != current["InventoryUoMEntry"]):
        _check_inventory_unit(db, company, item)
    db.execute(
        """INSERT INTO item_uom (company, item_code, group_entry, inventory_entry, purchasing_entry, sales_entry)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT (company, item_code) DO UPDATE SET group_entry = excluded.group_entry,
               inventory_entry = excluded.inventory_entry, purchasing_entry = excluded.purchasing_entry,
               sales_entry = excluded.sales_entry""",
        (company, item, group, *entries.values()),
    )


def _check_inventory_unit(db, company, item):
    references = (
        ("inventory", "item_code"),
        ("purchase_orders_lines", "item_code"),
        ("sales_orders_lines", "item_code"),
        ("inventory_counting_lines", "item_code"),
        ("production_orders", "item_code"),
        ("production_order_lines", "item_code"),
        ("product_trees", "code"),
        ("product_tree_lines", "item_code"),
    )
    for table, column in references:
        if db.execute(f"SELECT 1 FROM {table} WHERE company = ? AND {column} = ? LIMIT 1", (company, item)).fetchone():
            raise _invalid("The inventory UoM or group cannot change after stock or a quantity record exists for this item.")


def _rule(db, company, group, unit):
    return db.execute(
        """SELECT rule.*, unit.code FROM uom_group_definitions AS rule
           JOIN units_of_measurement AS unit ON unit.company = rule.company AND unit.entry = rule.unit_entry
           WHERE rule.company = ? AND rule.group_entry = ? AND rule.unit_entry = ?""",
        (company, group, unit),
    ).fetchone()


def _round_ratio(numerator, denominator):
    whole, remainder = divmod(numerator, denominator)
    return whole + int(2 * remainder >= denominator)


@dataclass(frozen=True)
class Conversion:
    inventory_quantity: int
    uom_entry: int
    uom_code: str | None
    use_base_units: str
    units_of_measurement: int

    def columns(self):
        return self.inventory_quantity, self.uom_entry, self.uom_code, self.use_base_units, self.units_of_measurement


def resolve_line(db, company, item_code, line, quantity, *, default_unit="inventory_entry", allow_zero=False):
    assignment = _item_assignment(db, company, item_code)
    use_base_units = line.get("UseBaseUnits", "tNO")
    if use_base_units not in ("tNO", "tYES"):
        raise _invalid("UseBaseUnits must be tNO or tYES.")
    entry = _key(line["UoMEntry"], "UoMEntry", allow_manual=True) if "UoMEntry" in line else None
    code = _required_text(line, "UoMCode") if "UoMCode" in line else None
    if assignment is None:
        if entry not in (None, -1) or code is not None:
            raise _invalid("UoMEntry or UoMCode requires an item with the corresponding UoM group.")
        if any(field in line for field in LINE_UOM_FIELDS):
            return Conversion(quantity, -1, None, use_base_units, _UNITS)
        return None
    if code is not None:
        unit = db.execute(
            "SELECT entry FROM units_of_measurement WHERE company = ? AND code = ?", (company, code)
        ).fetchone()
        if unit is None:
            raise _invalid(f"UoMCode {code!r} does not exist in this company.")
        if entry is not None and entry != unit["entry"]:
            raise _invalid("UoMEntry and UoMCode refer to different units.")
        entry = unit["entry"]
    inventory_entry = assignment["inventory_entry"]
    if use_base_units == "tYES" and entry not in (None, inventory_entry):
        raise _invalid("UseBaseUnits=tYES requires the item's inventory unit.")
    if entry is None:
        entry = inventory_entry if use_base_units == "tYES" else assignment[default_unit]
    group = assignment["group_entry"]
    selected = _rule(db, company, group, entry)
    if selected is None:
        raise _invalid("The specified unit must belong to the item's UoM group.")
    inventory = selected if entry == inventory_entry else _rule(db, company, group, inventory_entry)
    numerator = selected["base_quantity"] * inventory["alternate_quantity"]
    denominator = selected["alternate_quantity"] * inventory["base_quantity"]
    # Post from the exact group ratio so rounding the displayed factor cannot alter stock.
    factor = _round_ratio(numerator * _UNITS, denominator)
    converted = _round_ratio(quantity * numerator, denominator)
    minimum = 0 if allow_zero and quantity == 0 else 1
    if not minimum <= converted <= _MAX_QUANTITY_UNITS:
        raise _invalid(f"InventoryQuantity must be positive and at most {_MAX_QUANTITY} after UoM conversion.")
    if not 0 < factor <= _MAX_QUANTITY_UNITS:
        raise _invalid(f"UnitsOfMeasurment must be positive and at most {_MAX_QUANTITY} after UoM conversion.")
    return Conversion(converted, entry, selected["code"], use_base_units, factor)


def copy_conversion(source, line, quantity, remaining, remaining_inventory):
    if source["inventory_quantity"] is None:
        if any(field in line for field in LINE_UOM_FIELDS):
            raise _invalid("Unit selectors require a source line with a stored unit conversion.")
        return None
    for public, stored in (("UoMEntry", "uom_entry"), ("UoMCode", "uom_code"), ("UseBaseUnits", "use_base_units")):
        if public in line and (type(line[public]) is not type(source[stored]) or line[public] != source[stored]):
            raise _invalid(f"{public} must match the source document line.")
    # Allocate against the balance still available, including after out-of-order reversals.
    converted = _round_ratio(quantity * remaining_inventory, remaining)
    return Conversion(converted, source["uom_entry"], source["uom_code"],
                      source["use_base_units"], source["units_of_measurement"])


def represented_line(row):
    if row["inventory_quantity"] is None:
        return {}
    return {
        "InventoryQuantity": _as_number(row["inventory_quantity"]),
        "UoMEntry": row["uom_entry"],
        "UoMCode": row["uom_code"],
        "UseBaseUnits": row["use_base_units"],
        "UnitsOfMeasurment": _as_number(row["units_of_measurement"]),
    }
