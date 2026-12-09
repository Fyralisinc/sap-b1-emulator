"""Gross-profit base configuration and sales line snapshots."""

from .number_valuation import number_basis, share
from .state import _MAX_ENTRY, _UNITS, _as_number, _invalid, _quantity
from .valuation import _checked_amount, inventory_unit_cost, receipt_value, rounded_ratio

ITEM_COST = -5
LAST_PURCHASE = -1
LAST_EVALUATED = -2
MANUAL = -10
FIELDS = ("GrossBase", "GrossBuyPrice", "GrossProfitTotalBasePrice")
SCHEMA = """
CREATE TABLE IF NOT EXISTS gross_profit_settings (
    company TEXT PRIMARY KEY,
    base INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS gross_profit_prices (
    company TEXT NOT NULL,
    base INTEGER NOT NULL,
    item TEXT NOT NULL,
    price INTEGER NOT NULL,
    PRIMARY KEY (company, base, item),
    FOREIGN KEY (company, item) REFERENCES items (company, code)
);
CREATE TABLE IF NOT EXISTS sales_gross_profit_bases (
    company TEXT NOT NULL,
    entity TEXT NOT NULL,
    document INTEGER NOT NULL,
    line_number INTEGER NOT NULL,
    base INTEGER NOT NULL,
    amount TEXT,
    unit_price TEXT,
    PRIMARY KEY (company, entity, document, line_number)
);
"""


def validate_base(value):
    if type(value) is not int or (value not in (ITEM_COST, LAST_PURCHASE, LAST_EVALUATED, MANUAL)
                                  and not 0 < value <= _MAX_ENTRY):
        raise _invalid("GrossBase must be -5 for item cost, -1 for last purchase price, -2 for last evaluated price, "
                       "-10 for manual, or a positive price list number.")
    return value


def configure(db, company, base):
    validate_base(base)
    if base == MANUAL:
        raise _invalid("Select the manual gross-profit base on individual sales lines.")
    db.execute("""INSERT INTO gross_profit_settings VALUES (?, ?)
                  ON CONFLICT (company) DO UPDATE SET base = excluded.base""", (company, base))


def set_reference(store, db, company, base, item, price):
    validate_base(base)
    if base != LAST_EVALUATED and base <= 0:
        raise _invalid("Set reference prices for a positive price list number or -2 for last evaluated price.")
    store._require_master(db, company, "Items", item)
    units = _quantity(price, allow_zero=True)
    db.execute("""INSERT INTO gross_profit_prices VALUES (?, ?, ?, ?)
                  ON CONFLICT (company, base, item) DO UPDATE SET price = excluded.price""",
               (company, base, item, units))


def line_basis(db, company, entity, document, line):
    return db.execute("""SELECT base, amount, unit_price FROM sales_gross_profit_bases WHERE company = ? AND entity = ?
                         AND document = ? AND line_number = ?""", (company, entity, document, line)).fetchone()


def _purchase_price(db, company, item, date, quantity, inventory):
    candidates = []
    for entity, table in (("PurchaseDeliveryNotes", "purchase_delivery_notes"), ("PurchaseInvoices", "purchase_invoices")):
        row = db.execute(f"""SELECT header.doc_date, header.entry, line.line_num, line.quantity AS commercial,
                             COALESCE(line.inventory_quantity, line.quantity) AS inventory, p.price
                             FROM {table} header JOIN {table}_lines line USING (company, entry)
                             JOIN document_unit_prices p ON p.company = line.company AND p.entity = ?
                             AND p.document = line.entry AND p.line_number = line.line_num
                             WHERE line.company = ? AND line.item_code = ? AND header.doc_date <= ?
                             AND NOT header.cancelled AND header.reversed_entry IS NULL
                             ORDER BY header.doc_date DESC, header.entry DESC, line.line_num DESC LIMIT 1""",
                         (entity, company, item, date)).fetchone()
        if row is not None:
            candidates.append((row["doc_date"], entity == "PurchaseInvoices", row))
    if not candidates:
        return 0, 0
    _, _, row = max(candidates, key=lambda candidate: candidate[:2])
    numerator = row["price"] * row["commercial"] * inventory
    return (rounded_ratio(numerator, row["inventory"] * _UNITS),
            rounded_ratio(numerator, row["inventory"] * quantity))


def _order_cost(db, company, item, warehouse, quantity):
    price = inventory_unit_cost(db, company, item, warehouse)
    if price is not None:
        return receipt_value(price, quantity)
    stocks = db.execute("""SELECT s.tracking, s.quantity FROM allocated_stock s JOIN number_costs n USING (company, tracking)
                           WHERE s.company = ? AND s.item = ? AND s.warehouse = ? AND s.quantity <> '0'""",
                        (company, item, warehouse))
    value = stock = 0
    for row in stocks:
        units = int(row["quantity"])
        purchased, basis = number_basis(db, company, row["tracking"])
        stock += units
        value += share(basis, units, purchased)
    return share(value, quantity, stock) if stock else None


def capture_basis(db, company, posting, item, warehouse, line, quantity, inventory, source):
    entity, document, number = posting.entity, posting.document, posting.line
    inherited = None
    if source is not None and not any(field in line for field in FIELDS):
        source_entity, source_line = source
        inherited = line_basis(db, company, source_entity, source_line["entry"], source_line["line_num"])
    setting = db.execute("SELECT base FROM gross_profit_settings WHERE company = ?", (company,)).fetchone()
    base = ITEM_COST
    if inherited is not None:
        base = inherited["base"]
    elif source is None and setting is not None:
        base = setting["base"]
    if "GrossBase" in line:
        base = validate_base(line["GrossBase"])
    has_price = any(field in line for field in FIELDS[1:])
    if has_price and base != MANUAL:
        raise _invalid("GrossBuyPrice and GrossProfitTotalBasePrice require manual GrossBase -10.")
    amount = unit_price = None
    if inherited is not None and base != ITEM_COST:
        unit_price = int(inherited["unit_price"])
        amount = share(int(inherited["amount"]), quantity, source_line["quantity"])
    elif base == MANUAL:
        if not has_price:
            raise _invalid("Manual gross profit requires GrossBuyPrice or GrossProfitTotalBasePrice.")
        if "GrossBuyPrice" in line:
            unit_price = _quantity(line["GrossBuyPrice"], allow_zero=True)
            amount = receipt_value(unit_price, quantity)
        if "GrossProfitTotalBasePrice" in line:
            total = _quantity(line["GrossProfitTotalBasePrice"], allow_zero=True)
            if amount is not None and amount != total:
                raise _invalid("The manual gross-profit unit and total prices disagree.")
            amount = total
    elif base == LAST_PURCHASE:
        amount, unit_price = _purchase_price(db, company, item, posting.date, quantity, inventory)
    elif base != ITEM_COST:
        price = db.execute("SELECT price FROM gross_profit_prices WHERE company = ? AND base = ? AND item = ?",
                           (company, base, item)).fetchone()
        reference = price["price"] if price else 0
        amount, unit_price = receipt_value(reference, inventory), share(reference, inventory, quantity)
    elif entity == "Orders":
        amount = _order_cost(db, company, item, warehouse, inventory)
    if amount is not None and unit_price is None:
        unit_price = share(amount, _UNITS, quantity)
    stored_amount = str(_checked_amount(amount)) if amount is not None else None
    stored_price = str(_checked_amount(unit_price)) if unit_price is not None else None
    db.execute("INSERT INTO sales_gross_profit_bases VALUES (?, ?, ?, ?, ?, ?, ?)",
               (company, entity, document, number, base, stored_amount, stored_price))


def represented_basis(base, amount, price, quantity, unit_price=None, *, reverse=False):
    result = {"GrossBase": base}
    if amount is not None:
        if unit_price is None:
            unit_price = share(amount, _UNITS, quantity)
        result.update(GrossBuyPrice=_as_number(unit_price),
                      GrossProfitTotalBasePrice=_as_number(amount))
        if price is not None:
            difference = receipt_value(price, quantity) - amount
            result.update(GrossProfit=_as_number(-difference if reverse else difference))
    return result
